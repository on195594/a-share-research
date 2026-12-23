"""A bound-book report shared by the home page and the public account tool."""
import json
import logging
import time
from contextlib import nullcontext
from datetime import datetime
from functools import partial
from pathlib import Path

from jsonschema import Draft202012Validator
from pydantic import ValidationError

from a_share_research import (
    api_keys, db, fast_admission, fast_mcp, gate, market, model_profile, portfolio_evidence, portfolio_facts, runner_process,
)
from a_share_research.account import ledger
from a_share_research.prompts import load_texts
from a_share_research.runner_mcp import receipt, record_call_tool, tool

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
STAGE = 'portfolio'
INSTRUCTION_TEMPLATE = 'portfolio/system.md'
INSTRUCTION_SOURCE = f'a_share_research/prompts/{INSTRUCTION_TEMPLATE}'
FIELD_SOURCE = 'portfolio/facts.fields.json'
MAX_EVIDENCE_READS = 12
MAX_QUESTION = 1000
AUDIT = record_call_tool([STAGE])
AUDIT_SCHEMA = Draft202012Validator(AUDIT.input_schema)
FINISH = tool('finish_text', 'runner-only：交付本轮完整正文', {'text': {'type': 'string', 'minLength': 1}})


class InstructionError(ValueError):
    """A missing or corrupt shipped instruction must not silently change the task."""


def _load_instruction() -> str:
    path = ROOT / INSTRUCTION_SOURCE
    try:
        if not path.is_file() or path.resolve() != path:
            raise InstructionError('持仓分析指令文件缺失或路径无效')
        raw = path.read_bytes()
        text = raw.decode('utf-8')
    except (OSError, UnicodeError) as exc:
        raise InstructionError('持仓分析指令文件不可读或编码损坏') from exc
    if '\x00' in text or not text.strip():
        raise InstructionError('持仓分析指令为空或损坏')
    return text


def _path(task_id: int) -> str:
    return f'/?analysis={task_id}#analysis'


def _view(row, account, version):
    if row is None or row['account_id'] != account:
        raise ledger.LedgerError('没有找到该账户的持仓分析', 404)
    facts = model = None
    if row['status'] == 'done':
        try:
            facts = portfolio_facts.Facts.model_validate_json(row['facts']).report()
        except ValidationError:
            raise ledger.LedgerError('持仓分析事实表无法核验，请重新分析') from None
        # Only the final call can identify the published answer; never infer it from today's settings.
        match json.loads(row['calls']):
            case [*_, {'identity': {'actual': {'model': str(name)}}}]:
                model = name
    return dict(task_id=row['id'], status=row['status'], model=model, path=_path(row['id']),
                question=row['question'], created_at=row['created_at'], completed_at=row['completed_at'],
                stale=row['ledger_version'] != version,
                error=row['error'], facts=facts, body=row['body'] if facts else None)


def _bound(conn, key_id):
    if not api_keys.is_active(conn, key_id):
        raise ledger.LedgerError('凭据无效或已撤销', 403)
    row = conn.execute('SELECT account_id,version FROM account_books WHERE is_bound=1').fetchone()
    if row is None:
        raise ledger.LedgerError('需要已核对的绑定账户账本')
    return tuple(row)


def request(conn, principal, *, request_id=None, task_id=None, question=None):
    if (request_id is None) == (task_id is None):
        raise ledger.LedgerError('请只提供 request_id 或 task_id 其中一个', 422)
    question = (question or '').strip() or None
    tx = (nullcontext() if (conn.in_transaction and request_id is None)
          else db.transaction(conn, immediate=request_id is not None))
    with tx:
        account, version = _bound(conn, principal.key_id)
        if task_id is not None:
            row = conn.execute('SELECT * FROM portfolio_analysis_tasks WHERE id=?', (task_id,)).fetchone()
        else:
            row = conn.execute('SELECT * FROM portfolio_analysis_tasks WHERE created_by=? AND request_id=?',
                               (principal.key_id, request_id)).fetchone()
            if row is None:
                fast_admission.require(conn, 'portfolio')
                row = conn.execute("""INSERT INTO portfolio_analysis_tasks
                    (account_id,ledger_version,created_by,request_id,question,created_at,status)
                    VALUES(?,?,?,?,?,?,'queued') RETURNING *""",
                    (account, version, principal.key_id, request_id, question, db.now())).fetchone()
            elif row['question'] != question:
                raise ledger.LedgerError('请求编号已用于不同问题，请换一个编号', 409)
        return _view(row, account, version)


def latest(conn, principal):
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        account, version = _bound(conn, principal.key_id)
        row = conn.execute('SELECT * FROM portfolio_analysis_tasks WHERE account_id=? ORDER BY id DESC LIMIT 1',
                           (account,)).fetchone()
        return _view(row, account, version) if row else None


def history(conn, principal) -> list[dict]:
    """Every analysis of the bound account, newest first, without report bodies."""
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        account, version = _bound(conn, principal.key_id)
        return [dict(row) | dict(path=_path(row['id']), stale=row['ledger_version'] != version) for row in conn.execute(
            """SELECT id,status,question,created_at,ledger_version FROM portfolio_analysis_tasks
               WHERE account_id=? ORDER BY id DESC""", (account,))]


def latest_required(conn, principal):
    view = latest(conn, principal)
    if view is None:
        raise ledger.LedgerError('没有找到该账户的持仓分析', 404)
    return view


def _check(conn, task):
    if (_bound(conn, task['created_by']) != (task['account_id'], task['ledger_version'])
            or not conn.execute("SELECT 1 FROM portfolio_analysis_tasks WHERE id=? AND status='running'",
                                (task['id'],)).fetchone()):
        raise ledger.LedgerError('绑定账本版本或任务状态已变化，请核对后重新分析')


class AnalysisSession:
    def __init__(self, conn, task, facts, active):
        self.conn, self.task, self.task_id = conn, task, task['id']
        self.active_profile = active
        self.role = active.profile.role_for[STAGE]
        self.system_prompt = _load_instruction()
        self.audit = active.instruction_audit(INSTRUCTION_TEMPLATE, self.system_prompt)
        fields = load_texts(FIELD_SOURCE, *portfolio_facts.MODEL_FIELDS)
        question = {'question': task['question']} if task['question'] else {}
        self.prompt = gate.canonical(facts.model_input() | question | {
            'fields': fields, 'evidence_reads_limit': MAX_EVIDENCE_READS,
        })
        self.evidence = portfolio_evidence.Evidence(
            {line.code for line in facts.lines if line.shares}, datetime.fromisoformat(facts.captured_at))
        self.reads = 0
        self.deadline = time.monotonic() + active.profile.limits.portfolio_run_seconds
        self.limit = active.profile.limits.portfolio_analysis_calls
        self.attempt = 0
        self.failure = self.last_error_kind = self.stop_reason = self.text = None

    def _context(self):
        _check(self.conn, self.task)
        return dict(task_id=self.task_id, role=self.role, step=STAGE,
                    budget='portfolio_analysis_calls', submit=None,
                    profile_sha256=self.active_profile.sha256, max_attempts=self.limit,
                    remaining_ms=max(0, int((self.deadline - time.monotonic()) * 1000)),
                    system_prompt=self.system_prompt, prompt=self.prompt)

    def _record(self, call):
        AUDIT_SCHEMA.validate(call)
        if self.text is not None or self.attempt >= self.limit:
            raise ValueError('持仓分析调用已结束')
        # Runner metadata is extensible. Only the host knows which instruction was loaded.
        recorded = call | {'identity': call['identity'] | self.audit}
        # Preserve the usage of a request already made even if access was revoked during it.
        self.conn.execute("UPDATE portfolio_analysis_tasks SET calls=json_insert(calls,'$[#]',json(?)) "
                          "WHERE id=? AND status='running'", (gate.canonical(recorded), self.task_id))
        self.attempt += 1
        self.last_error_kind, self.stop_reason = call['error_kind'], call['stop_reason']
        _check(self.conn, self.task)
        return receipt({'attempt': self.attempt})

    def _read(self, name, args):
        if self.stop_reason not in ('toolUse', 'length') or self.text is not None or self.last_error_kind:
            raise ValueError('未在有效模型调用内')
        if self.reads >= MAX_EVIDENCE_READS:
            return receipt({'error': '本轮取证次数已达上限'}, error=True)
        _check(self.conn, self.task)
        self.reads += 1
        result = self.evidence.read(name, args)
        _check(self.conn, self.task)
        return result

    def _finish(self, args):
        if self.stop_reason != 'stop' or self.last_error_kind or self.text is not None or not args['text'].strip():
            raise ValueError('缺少完整分析正文')
        self.text = args['text'].strip()
        return receipt({'received': True})

    async def serve(self, read_stream, write_stream):
        visible = [(t, partial(self._read, t.name)) for t in (portfolio_evidence.PUBLIC, portfolio_evidence.PAGE)]
        await fast_mcp.serve(self, read_stream, write_stream, visible=visible,
                             internal=[(AUDIT, self._record), (FINISH, self._finish)])


def recover(conn):
    conn.execute("UPDATE portfolio_analysis_tasks SET status='failed',error='服务重启，持仓分析中断' "
                 "WHERE status='running'")


def run_one(conn) -> bool:
    task = conn.execute("""UPDATE portfolio_analysis_tasks SET status='running' WHERE id=(
        SELECT id FROM portfolio_analysis_tasks WHERE status='queued' ORDER BY id LIMIT 1) RETURNING *""").fetchone()
    if task is None:
        return False
    try:
        try:
            active = model_profile.load_active()
        except (OSError, ValueError) as exc:
            raise runner_process.RunnerError('model_error', '模型档无效', kind='model_config') from exc
        with db.transaction(conn, immediate=False):
            _check(conn, task)
            try:
                account = ledger.verified_bound_account(conn)
            except ledger.LedgerError:
                raise ledger.LedgerError('无法核对绑定账本、成本或凭证，请先核账') from None
            book = portfolio_facts.read_book(conn, account)
        facts = portfolio_facts.capture(book)
        held = [line for line in facts.lines if line.shares]
        if not held:
            body = '当前空仓，未调用模型。已清仓标的的当日贡献见事实表。'
        elif all(line.price is None for line in held):
            body = '持仓均缺少有效报价，未调用模型。请核对行情时段后重新分析。'
        else:
            with db.transaction(conn, immediate=False):
                _check(conn, task)
            session = AnalysisSession(conn, task, facts, active)
            runner_process.run_fast(session)
            if not session.text or time.monotonic() >= session.deadline or runner_process.shutdown_requested():
                raise ValueError('没有收到完整正文')
            body = session.text
        with db.transaction(conn):
            _check(conn, task)
            conn.execute("""UPDATE portfolio_analysis_tasks SET status='done',facts=?,body=?,completed_at=?
                            WHERE id=?""", (facts.model_dump_json(), body, db.now(), task['id']))
    except Exception as exc:
        if isinstance(exc, (ledger.LedgerError, InstructionError)):
            log.info('Portfolio analysis %s stopped: %s', task['id'], market.redact_error(exc))
            problem = str(exc)
        elif isinstance(exc, runner_process.RunnerError):
            log.warning('Portfolio analysis %s failed (%s/%s): %s', task['id'], exc.category, exc.kind,
                        market.redact_error(exc))
            if exc.kind == 'model_config':
                problem = '持仓分析模型设置无效，请核对模型类型和凭据后重试。'
            elif exc.category == 'model_error':
                problem = '持仓分析模型调用失败，请核对模型设置和凭据后重试。'
            else:
                problem = '未取得完整分析，请稍后重新发起'
        else:
            log.warning('Portfolio analysis %s failed (%s): %s', task['id'], type(exc).__name__,
                        market.redact_error(exc))
            problem = '未取得完整分析，请稍后重新发起'
        conn.execute("UPDATE portfolio_analysis_tasks SET status='failed',error=? WHERE id=? AND status='running'",
                     (problem, task['id']))
    return True
