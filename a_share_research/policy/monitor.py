"""Acquire and retain a v0 evaluation from an explicitly bound ledger."""
import logging
import os
from pathlib import Path
import sqlite3
import threading

from pydantic import ValidationError

from a_share_research import db, gate
from a_share_research.policy import registry

log = logging.getLogger(__name__)


def _validation_detail(exc: ValueError) -> str:
    if isinstance(exc, ValidationError):
        fields = sorted({str(e['loc'][0]) for e in exc.errors(include_input=False)
                         if e.get('loc') and e.get('type') != 'extra_forbidden'})
        return f"字段 {', '.join(fields)} 类型或结构不合契约" if fields else '输入包结构不合契约'
    return '输入或生效政策参数不符合评估契约'


def _source(conn: sqlite3.Connection, directory: Path, *, verify_evidence: bool = True,
            require_v0_projection: bool = True, gap_code: str | None = None):
    """Return the verified ledger source; with require_v0_projection=False return (source, policy_gaps)."""
    row=conn.execute('SELECT mode,updated_at,watermark FROM account_source WHERE id=1').fetchone()
    if row is None or row[0] != 'ledger':
        raise registry.PolicyError('此采集入口需要已核对的绑定账户账本；不能读取未登记来源或切换前镜像', 409)
    from a_share_research.policy import account_input
    from a_share_research.policy.v0 import account_store
    try:
        return account_input.read(conn,directory,row,verify_evidence=verify_evidence,
                                  require_v0_projection=require_v0_projection,gap_code=gap_code)
    except (account_store.PolicyProjectionGap,account_input.AnalysisBaselineGap) as exc:
        raise registry.PolicyError(str(exc),409) from None
    except (ValueError,OSError,sqlite3.Error):
        raise registry.PolicyError('账户账本绑定、投影或证据无法核对；不能保存评估，请检查账户来源',409) from None


def _request(expected_activation_id):
    if type(expected_activation_id) is not int or expected_activation_id < 1:
        raise registry.PolicyError('expected_activation_id 须为当前生效指针编号',422)
    return dict(action='policy.monitor',expected_activation_id=expected_activation_id)


def _existing(conn, principal, request_id, request):
    cols = registry._evaluation_columns(conn, alias='')
    row = conn.execute(f'SELECT {cols} FROM policy_evaluations WHERE created_by=? AND request_id=?',
                       (principal.key_id,request_id)).fetchone()
    if row is None:
        return None
    saved = registry._evaluation(row)
    if saved.get('capture_context',{}).get('request') != request:
        raise registry.PolicyError('request_id 已用于不同评估请求或输入')
    return saved


CAPTURE_TIMEOUT = 25  # seconds; callers retry a 504 with the same request_id


def capture(database: Path, parameters: dict, *, source: dict | None = None, verify_evidence: bool = True) -> dict:
    from a_share_research.policy import capture as collector
    return bounded_capture('policy', collector.collect, database, parameters,
                           source=source, verify_evidence=verify_evidence)


def bounded_capture(label: str, collect, *args, **kwargs) -> dict:
    """Run one in-process collector under the capture deadline and check its bundle.

    A thread cannot be cancelled: an overrunning collector finishes in the background on its own
    read-only connection and network timeouts, and its result is discarded. Failures are logged by
    type only because messages can carry account inputs.
    """
    outcome = {}
    def target():
        try:
            outcome['bundle'] = collect(*args, **kwargs)
        except BaseException as exc:  # handed to the caller below
            outcome['error'] = exc
    worker = threading.Thread(target=target, name=f'policy-capture-{label}', daemon=True)
    worker.start()
    worker.join(CAPTURE_TIMEOUT)
    if worker.is_alive():
        log.warning('%s capture exceeded %ss', label, CAPTURE_TIMEOUT)
        raise registry.PolicyError('行情与政策输入采集超时；未保存成功回执，可查询原请求后重试',504)
    error = outcome.get('error')
    if isinstance(error, (ValueError, TypeError, KeyError, RuntimeError, OSError, sqlite3.Error, RecursionError)):
        log.warning('%s capture failed (%s); check policy and source readiness', label, type(error).__name__)
        raise registry.PolicyError('政策输入采集失败；请核对资产快照、参数范围与行情来源，未保存成功回执',503) from None
    if error is not None:
        raise error
    bundle = outcome['bundle']
    from a_share_research.policy.evaluation import _json
    try:
        if not isinstance(bundle, dict): raise ValueError('object required')
        _json(bundle)
        size = len(gate.canonical(bundle).encode())
    except (ValueError, RecursionError):
        raise registry.PolicyError('采集器返回无效输入包，未保存评估',503) from None
    if size > 8*1024*1024:
        raise registry.PolicyError('政策输入包过大，未保存评估',503)
    return bundle


def run(conn: sqlite3.Connection, principal, database: Path, request_id: str, expected_activation_id: int) -> dict:
    from a_share_research.policy.evaluation import evaluate
    def collect(database, parameters, source):
        return capture(database, parameters, source=source, verify_evidence=False)
    return _run(conn, principal, database, request_id, _request(expected_activation_id), collect, evaluate)


def _run(conn, principal, database, request_id, request, collect, evaluate, *, context_version=None):
    """Capture live quotes, recheck source/policy, then append one immutable evaluation receipt.

    No write lock spans network acquisition. Concurrent identical requests may both
    acquire quotes, but return the first committed receipt and cannot duplicate it.
    """
    request_id=registry._text(request_id,'request_id')
    with db.transaction(conn,immediate=False):
        registry._authorize(conn,principal)
        saved=_existing(conn,principal,request_id,request)
        if saved is not None: return saved
        activation, manifest = registry._active_policy(conn)
        source=_source(conn,database.resolve().parent,verify_evidence=True)
        if manifest['parameters'].get('account_scope')!=source['watermark']['account_scope']:
            raise registry.PolicyError('生效政策的账户范围与账本绑定不一致',409)
        if activation['id']!=request['expected_activation_id']:
            previous = conn.execute('SELECT id FROM policy_activations WHERE id=?',
                                    (request['expected_activation_id'],)).fetchone()
            changed = previous is not None and request['expected_activation_id'] < activation['id']
            raise registry.PolicyError('生效政策指针不匹配，未保存评估',
                                       code='policy_activation_changed' if changed else None)
    started=db.now()
    bundle=collect(database,manifest['parameters'],source)
    try:
        result=evaluate(bundle,manifest['parameters'])
    except ValueError as exc:
        raise registry.PolicyError(f'采集后的政策输入校验失败：{_validation_detail(exc)}',422) from None
    finished=db.now()
    from a_share_research.policy import account_input
    context=dict(schema_version=context_version or 2,request=request,source=source,
                 capture_started_at=started,capture_finished_at=finished,
                 code_commit=os.environ.get('GIT_COMMIT') or None)
    with db.transaction(conn):
        registry._authorize(conn,principal)
        saved=_existing(conn,principal,request_id,request)
        if saved is not None: return saved
        if account_input.watermarks(conn) != account_input.source_watermarks(source):
            raise registry.PolicyError('采集期间账户来源改变，未保存评估，请重新采集')
        latest, latest_manifest = registry._active_policy(conn)
        if latest != activation:
            if latest_manifest['parameters'].get('account_scope') != source['watermark']['account_scope']:
                raise registry.PolicyError('生效政策的账户范围与账本绑定不一致')
            raise registry.PolicyError('采集期间生效政策改变，未保存评估，请重新发现当前指针',
                                       code='policy_activation_changed')
        cursor=conn.execute('INSERT INTO policy_evaluations '
            '(identity,activation_id,created_at,created_by,request_id,input,result,capture_context) '
            'VALUES (?,?,?,?,?,?,?,?)',
            (manifest['identity'],activation['id'],finished,principal.key_id,request_id,
             gate.canonical(bundle),gate.canonical(result),gate.canonical(context)))
        cols = registry._evaluation_columns(conn, alias='')
        return registry._evaluation(conn.execute(f'SELECT {cols} FROM policy_evaluations WHERE id=?',(cursor.lastrowid,)).fetchone())
