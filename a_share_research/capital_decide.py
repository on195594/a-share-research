"""Serve one after-close proposal to the worker's structured submission runner."""
import logging
import time
import uuid
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, time as clock_time
from functools import cache, partial

from jsonschema import Draft202012Validator
from mcp import types
from pydantic import Field, ValidationError

from a_share_research import (
    api_keys, capital_material, capital_recommendations, capital_scoring, capital_snapshot, db, fast_mcp, gate, market, model_profile,
    portfolio_evidence, report, research_queries, reviewing, runner_process,
)
from a_share_research.core.json_schema import strict_tool_schema, validation_message
from a_share_research.errors import RequestError
from a_share_research.policy import account_view, registry as policies, service as policy_service
from a_share_research.prompts import load_texts, render_prompt, schema_for, tool_wording
from a_share_research.runner_mcp import RECORD_CALL_META_FIELDS, receipt, tool

log = logging.getLogger(__name__)
STAGE = 'capital_decide'
INSTRUCTION_TEMPLATE = 'capital/system.j2'
AUDIT = tool('record_call', 'runner-only：记录一次实际模型请求；仅供 runner 使用。', {
    'step': {'enum': [STAGE]},
    'messages': {'type': 'array'}, 'tools': {'type': 'array'},
    'response': {'type': ['object', 'string', 'null']},
    **RECORD_CALL_META_FIELDS,
})
AUDIT_SCHEMA = Draft202012Validator(AUDIT.input_schema)


ProposalInput = capital_recommendations.Proposal[capital_recommendations.PricedLeg, capital_recommendations.RequestedLeg]
_PROPOSAL_WORDING = tool_wording("capital/tools/proposal.fields.json", {
    "proposal": (ProposalInput, ("review_responses", "keep_reason")),
    "holding": (capital_recommendations.HoldingDecision, ("reason",)),
    "change": (capital_recommendations.Change[capital_recommendations.PricedLeg], (
        "funding_source", "destination", "reason_vs_keep", "invalidating_evidence", "valid_until")),
    "order": (capital_recommendations.Order, ("limit_price", "worst_price", "review_price", "basis")),
    "alternative": (capital_recommendations.Alternative[capital_recommendations.RequestedLeg], ("verdict",)),
})
PROPOSAL_SCHEMA = schema_for(*_PROPOSAL_WORDING.values())


class TrialLeg(capital_recommendations.RequestedLeg):
    order: capital_recommendations.Order | None = None


class EvaluateLegsInput(capital_recommendations.Fields):
    legs: list[TrialLeg] = Field(min_length=1)


class ResearchReportInput(capital_recommendations.Fields):
    code: capital_recommendations.Code
    report_id: int | None = Field(default=None, gt=0)


_DESCRIPTIONS = load_texts("capital/tools/descriptions.json", "research_report", "evaluate_legs", "submit_proposal")
REPORT_FIELDS = ('verdict', 'summary', 'memo', 'answer', 'business', 'financial', 'risks', 'valuation', 'valuation_calc',
                 'stance', 'stance_calc', 'judgment', 'checkpoints', 'open_questions', 'gaps', 'market_date', 'review_audit')
RESEARCH_REPORT = types.Tool(name='research_report', description=_DESCRIPTIONS['research_report'],
                             input_schema=strict_tool_schema(ResearchReportInput, omit_optional_nulls=True))
EVALUATE_LEGS_SCHEMA = strict_tool_schema(EvaluateLegsInput, omit_optional_nulls=True, schema_generator=PROPOSAL_SCHEMA)
EVALUATE_LEGS = types.Tool(
    name='evaluate_legs',
    description=_DESCRIPTIONS['evaluate_legs'],
    input_schema=EVALUATE_LEGS_SCHEMA,
)


def render_capital_system_prompt() -> str:
    return render_prompt(INSTRUCTION_TEMPLATE)


def proposal_schema(held: Iterable[str], review_ids: Iterable[str] = ()) -> dict:
    """Close the proposal maps to the frozen holdings and review items.

    Strict tool schemas reject open-keyed maps; fixed keys also keep the decoder from dropping a holding or adding
    one the account does not hold. validate_proposal still checks the same rule for any other caller.
    Optional fields are declared without their null branch: strict decoding fills every optional field, and pi
    drops a null only where the schema does not allow it, so frozen proposals keep omitting unused fields.
    """
    schema = strict_tool_schema(ProposalInput, omit_optional_nulls=True, schema_generator=PROPOSAL_SCHEMA)
    holdings = schema['properties']['holdings']
    decision, = holdings.pop('patternProperties').values()
    codes = sorted(held)
    holdings |= {'properties': dict.fromkeys(codes, decision), 'required': codes, 'additionalProperties': False}
    if ids := list(review_ids):
        responses = schema['properties']['review_responses']
        value = responses['additionalProperties']
        responses |= {'properties': dict.fromkeys(ids, value), 'required': ids, 'additionalProperties': False}
        schema['required'].append('review_responses')
    else:
        del schema['properties']['review_responses']
    return schema


class FrozenMaterial:
    """One frozen account and its research: the only path from a proposal to a ruling, whoever wrote the proposal."""

    def __init__(self, snapshot, parameters, material, cards: dict[str, dict | None]):
        self.snapshot, self.parameters, self.cards = snapshot, parameters, cards
        self.frameworks = {c['code']: c['framework'] for c in material['companies']}
        self.companies = set(self.frameworks)
        self.candidate_codes = self.companies | snapshot.candidate_closes.keys()
        # Only main orders need a validity window. Revisions must see the same dates for each security.
        self._calendar = cache(capital_snapshot.order_calendar)

    def _bind_leg(self, leg: dict) -> dict:
        # A rejected earlier buy does not open a position. Bind every opening attempt independently.
        if leg['side'] == 'buy' and leg['code'] not in self.snapshot.holdings:
            return leg | {'framework': self.frameworks.get(leg['code'])}
        return leg

    def _rule(self, legs):
        priced = sum(leg.order is not None for leg in legs)
        if priced and priced != len(legs):
            raise capital_recommendations.ProposalError('试算须每笔都给 order，或全部省略按收盘价试算')
        ruling = capital_material.rule(self.snapshot, self.parameters, capital_material.scenario_legs(legs),
                                       cards=self.cards)
        if priced:
            ruling['worst_case'] = capital_material.worst_case(self.snapshot, self.parameters, legs, ruling, self.cards)
        return ruling

    def _parse(self, proposal):
        proposal = ProposalInput.model_validate(proposal).model_dump(exclude_unset=True)
        for group in proposal['changes'] + proposal.get('alternatives', []):
            group['legs'] = [self._bind_leg(leg) for leg in group['legs']]
        requested = {leg['code'] for change in proposal['changes'] for leg in change['legs']}
        quoted = self.snapshot.holdings.keys() | self.snapshot.candidate_closes.keys()
        calendars = {code: self._calendar(code, close_day=self.snapshot.close_day, as_of=self.snapshot.as_of.date())
                     for code in sorted(requested & quoted)}
        snapshot = replace(self.snapshot, order_calendars=calendars)
        parsed = capital_recommendations.validate_proposal(proposal, snapshot, self.candidate_codes, frameworks=self.frameworks)
        self.snapshot = snapshot
        return proposal, parsed

    def _adjudicate(self, parsed) -> dict:
        legs = [leg for change in parsed.changes for leg in change.legs]
        ruling = self._rule(legs)
        if parsed.alternatives:
            # Only host-computed legs and comparisons are published for each alternative.
            alternatives = (self._rule(alternative.legs) for alternative in parsed.alternatives)
            ruling['alternatives'] = [{k: v for k, v in value.items() if k in ('legs', 'comparison')}
                                      for value in alternatives]
        return ruling

    def _recheck(self, conn) -> None:
        """Inside the publishing transaction: nothing the ruling rests on may have moved."""
        if account_view.account_watermarks(conn) != self.snapshot.watermarks:
            raise ValueError('冻结后绑定账户、账本或持仓资料已变化，已中止提交')
        account_view.effective_policy(conn, expected_id=self.snapshot.activation_id)


class CapitalSession(FrozenMaterial):
    stage: model_profile.Stage = STAGE

    def __init__(self, conn, task, snapshot, parameters, material, *,
                 cards: dict[str, dict | None], active_profile: model_profile.ActiveProfile):
        self.conn, self.task_id = conn, task['id']
        self.request_id, self.created_by = task['request_id'], task['created_by']
        self.close_day, self.ledger_version = task['close_day'], task['ledger_version']
        super().__init__(snapshot, parameters, material, cards)
        self.evidence = portfolio_evidence.Evidence(self.companies | snapshot.holdings.keys(), snapshot.as_of)
        self.active_profile = active_profile
        self.system_prompt = render_capital_system_prompt()
        self.audit = active_profile.instruction_audit(INSTRUCTION_TEMPLATE, self.system_prompt)
        limits = active_profile.profile.limits
        self.limit = limits.capital_decision_attempts
        self.material = material | {'model_calls_limit': self.limit}
        self.deadline = time.monotonic() + limits.run_seconds
        self.attempt = 0
        self.finished = False
        self.problem = '未收到有效资金建议'
        self.failure: Exception | None = None
        self.last_error_kind: str | None = None

    def _authorize(self) -> None:
        """The grant may be revoked while the task waits or the model thinks."""
        if not api_keys.is_active(self.conn, self.created_by):
            raise ValueError('发起资金决定的凭据已撤销，任务已中止')

    def _context(self):
        self._authorize()
        return fast_mcp.context(self, budget='capital_decision_attempts', max_attempts=self.limit, submit='submit_proposal',
                                prompt=render_prompt('capital/task.j2', material=gate.canonical(self.material)))

    def _record(self, call):
        AUDIT_SCHEMA.validate(call)
        if self.finished or self.attempt >= self.limit:
            raise ValueError('资金决定调用已达上限或已冻结')
        recorded = call | {'identity': call['identity'] | self.audit}
        # Each request resends the whole conversation, so only the newest call keeps it.
        self.conn.execute("""UPDATE capital_decision_tasks SET calls=json_insert(
                             json_remove(calls,'$[#-1].messages','$[#-1].tools'),'$[#]',json(?)) WHERE id=?""",
                          (gate.canonical(recorded), self.task_id))
        self.attempt += 1
        self.last_error_kind = call['error_kind']
        return receipt({'attempt': self.attempt})

    def _research_report(self, arguments):
        """The report this session froze, not one published since."""
        try:
            request = ResearchReportInput.model_validate(arguments)
            code = request.code
        except ValidationError as exc:
            return receipt({'error': validation_message(exc.errors(include_input=False))}, error=True)
        card = self.cards.get(code)
        if card is None:
            return receipt({'error': f'{code} 在本次材料中没有研究报告'}, error=True)
        report_id = request.report_id or card['report_id']
        if report_id not in capital_material.frozen_report_ids(card):
            return receipt({'error': f'{code} 的本次材料未包含该报告'}, error=True)
        stored, period, created = self.conn.execute(
            f"SELECT {research_queries.report_fields_sql(REPORT_FIELDS)}, coalesce(r.coverage, r.period), r.created_at"
            " FROM reports r WHERE r.id=? AND r.company_key=?", (report_id, code)).fetchone()
        body = report.load_report_body(stored, fields=REPORT_FIELDS)['stored']
        review = reviewing.final_opinion(body.pop('review_audit', None))
        return receipt(dict(code=code, report_id=report_id, covers_period=period, created_at=created, review=review)
                       | {key: body[key] for key in REPORT_FIELDS if body.get(key) is not None})

    def _evaluate_legs(self, arguments):
        if self.finished or not self.attempt:
            raise ValueError('交易腿试算须对应本任务尚未冻结的模型调用')
        if self.attempt >= self.limit:
            return receipt({'error': '这是最后一次模型调用，结果已来不及使用，未试算'}, error=True)
        try:
            requested = EvaluateLegsInput.model_validate(arguments)
            legs = [capital_recommendations.ProposedLeg(**self._bind_leg(leg.model_dump())) for leg in requested.legs]
            capital_recommendations.validate_legs(
                legs, snapshot=self.snapshot,
                candidate_codes=self.candidate_codes, frameworks=self.frameworks, path_prefix='legs',
            )
            # The host retains the complete ruling for publication and simulation.
            result = self._rule(legs)
            del result['total_assets_after']
            for leg in result['legs']:
                del leg['total_assets_after']
            if 'comparison' in result:
                del result['comparison']['keep']['total_assets_yuan']
            return receipt(result)
        except ValidationError as exc:
            return receipt({'error': validation_message(exc.errors(include_input=False))}, error=True)
        except capital_recommendations.ProposalError as exc:
            return receipt({'error': str(exc)}, error=True)

    def _submit(self, proposal):
        if self.finished or not self.attempt:
            raise ValueError('资金提议须对应本任务尚未冻结的模型调用')
        try:
            self._authorize()
            return self._freeze(*self._parse(proposal))
        except ValidationError as exc:
            self.problem = validation_message(exc.errors(include_input=False))
            return receipt({'error': self.problem}, error=True)
        except capital_recommendations.ProposalError as exc:
            self.problem = str(exc)
            return receipt({'error': self.problem}, error=True)

    def _freeze(self, proposal, parsed):
        ruling = self._adjudicate(parsed)
        problems = [{k: leg[k] for k in ('index', 'code', 'reason_code', 'detail')}
                    for leg in ruling['legs'] if leg['status'] != 'executable']
        snapshot = self.snapshot
        with db.transaction(self.conn):
            if not self.conn.execute("SELECT 1 FROM capital_decision_tasks WHERE id=? AND status='running'",
                                     (self.task_id,)).fetchone():
                raise ValueError('资金决定任务已不在执行中，已中止提交')
            self._authorize()
            self._recheck(self.conn)
            if problems:
                self.problem = '；'.join(p['detail'] for p in problems)
                return receipt({'legs': problems}, error=True)
            if parsed.changes and (unsafe := ruling['worst_case']['problems']):
                self.problem = '；'.join(p['detail'] for p in unsafe)
                return receipt({'worst_case': unsafe}, error=True)
            record = capital_recommendations.save(self.conn, request_id=self.request_id, created_by=self.created_by,
                                                  snapshot=snapshot, proposal=proposal, ruling=ruling,
                                                  candidate_codes=self.candidate_codes, close_day=self.close_day,
                                                  ledger_version=self.ledger_version, parsed=parsed)
            self.conn.execute("UPDATE capital_decision_tasks SET status='done',recommendation_id=? WHERE id=?",
                              (record['id'], self.task_id))
        self.finished = True
        return receipt({'status': 'frozen', 'recommendation_id': record['id']})

    async def serve(self, read_stream, write_stream):
        schema = proposal_schema(self.snapshot.holdings, self.snapshot.review_ids)
        submit = types.Tool(name='submit_proposal', input_schema=schema, description=_DESCRIPTIONS['submit_proposal'])
        await fast_mcp.serve(self, read_stream, write_stream,
                             visible=[(RESEARCH_REPORT, self._research_report),
                                      *((t, partial(self.evidence.read, t.name))
                                        for t in (portfolio_evidence.PUBLIC, portfolio_evidence.PAGE)),
                                      (EVALUATE_LEGS, self._evaluate_legs), (submit, self._submit)],
                             internal=[(AUDIT, self._record)])


def prepare(conn, principal, **options):
    """Freeze the account beside a full evaluation taken after the latest close, making one when it is missing or stale.

    Without it the author would never see the reminders it must answer, so a failed evaluation stops the decision.
    """
    saved = account_view.current_monitor(conn)
    opened, database = conn.execute("""SELECT opened_at, (SELECT file FROM pragma_database_list WHERE name='main')
                                       FROM account_books WHERE account_id=?""", (account_view.bound_account_id(conn),)).fetchone()
    close = max(capital_snapshot.trading_days(opened, datetime.fromisoformat(db.now()), market.CloseHistory()))
    # The queue may have outlasted a blind review. A direct request or owner correction has no scheduler at all.
    if (saved is None or datetime.fromisoformat(saved.monitoring['as_of']) < datetime.combine(close, clock_time(15), db.SHANGHAI)
            or saved.blind_report_ids != research_queries.blind_report_ids(conn)):
        activation, _ = account_view.effective_policy(conn)
        saved = policy_service.evaluate_monitor(conn, principal, database, f'capital-evaluation:{uuid.uuid4().hex}', activation['id'])
    return capital_material.prepare_session(conn, monitor=saved, **options)


def correct(conn, principal, recommendation_id: int, reason: str, proposal: dict) -> dict:
    """Append the owner's replacement for the newest decision of the latest close; the original stays and keeps scoring.

    Freezing already refuses a trading day before its close, so a correction can never be written with the next
    session's prices in view.
    """
    policies.authorize(conn, principal)
    request_id = 'capital-correction:' + gate.digest(dict(
        corrects=recommendation_id, reason=reason, proposal=proposal))
    if saved := conn.execute('SELECT id FROM capital_recommendations WHERE request_id=?', (request_id,)).fetchone():
        return dict(recommendation_id=saved['id'], corrects_id=recommendation_id)
    original = capital_recommendations.get(conn, recommendation_id)
    scope = conn.execute('SELECT account_scope FROM account_books WHERE is_bound=1').fetchone()
    if original is None or scope is None or original['account_scope'] != scope[0]:
        raise RequestError('没有找到这份资金建议', 404)

    def require_newest() -> None:
        newest, = conn.execute('SELECT max(id) FROM capital_recommendations WHERE account_scope=?', (scope[0],)).fetchone()
        if newest != recommendation_id:
            raise RequestError(f'只能更正最新的资金决定 #{newest}', 409)
        if conn.execute("SELECT 1 FROM capital_decision_tasks WHERE scope=? AND status IN ('queued','running')",
                        (scope[0],)).fetchone():
            raise RequestError('资金决定正在生成，完成后再更正', 409)

    require_newest()
    snapshot, parameters, material, cards = prepare(conn, principal, order_prices=False)
    if material['close_day'] != original['close_day']:
        raise RequestError(f"只能更正最近收盘日 {material['close_day']} 的资金决定", 409)
    if snapshot.posted_batch_id != original['snapshot'].get('posted_batch_id'):
        raise RequestError('账本已有新入账，请重新发起资金决定，不用更正', 409)
    frozen = FrozenMaterial(snapshot, parameters, material, cards)
    try:
        proposal, parsed = frozen._parse(proposal)
    except ValidationError as exc:
        raise RequestError(validation_message(exc.errors(include_input=False))) from exc
    except capital_recommendations.ProposalError as exc:
        raise RequestError(str(exc)) from exc
    ruling = frozen._adjudicate(parsed)
    problems = ([leg['detail'] for leg in ruling['legs'] if leg['status'] != 'executable']
                or [p['detail'] for p in ruling.get('worst_case', {}).get('problems', ())])
    if problems:
        raise RequestError('；'.join(problems))
    with db.transaction(conn):
        policies.authorize(conn, principal)
        require_newest()
        frozen._recheck(conn)
        record = capital_recommendations.save(
            conn, request_id=request_id, created_by=principal.key_id, snapshot=frozen.snapshot, proposal=proposal, ruling=ruling,
            candidate_codes=frozen.candidate_codes, close_day=original['close_day'], parsed=parsed)
        capital_recommendations.record_correction(conn, record['id'], recommendation_id, reason, created_by=principal.key_id)
        # The close day's newest task answers repeat requests, so it must name the correction. No model was called.
        conn.execute("""INSERT INTO capital_decision_tasks
            (request_id,scope,close_day,created_by,created_at,status,recommendation_id,calls)
            VALUES(?,?,?,?,?,'done',?,'[]')""",
            (request_id, scope[0], original['close_day'], principal.key_id, db.now(), record['id']))
    return dict(recommendation_id=record['id'], corrects_id=recommendation_id)


def recover(conn) -> None:
    conn.execute("UPDATE capital_decision_tasks SET status='failed',error='服务重启，资金决定中断' "
                 "WHERE status='running'")


def score(conn, **params):
    try:
        capital_scoring.tick(conn, **params)
    except Exception:
        log.exception('Capital scoring tick failed')


def run_one(conn) -> bool:
    task = conn.execute("""UPDATE capital_decision_tasks SET status='running' WHERE id=(
        SELECT id FROM capital_decision_tasks WHERE status='queued' ORDER BY id LIMIT 1)
        RETURNING id,request_id,scope,close_day,ledger_version,created_by""").fetchone()
    if task is None:
        return False
    scope, resolved_close_day = task['scope'], task['close_day']
    try:
        try:
            active_profile = model_profile.load_active()
        except (OSError, ValueError) as exc:
            raise ValueError(f'模型配置无效：{exc}') from exc
        principal = api_keys.active_principal(conn, task['created_by'])
        if principal is None:
            raise ValueError('发起资金决定的凭据已撤销，任务已中止')
        snapshot, parameters, material, cards = prepare(conn, principal)
        if snapshot.account_scope != scope or material['close_day'] != resolved_close_day:
            raise ValueError('账户范围或收盘日已变化，无法按原时点冻结建议')
        session = CapitalSession(conn, task, snapshot, parameters, material,
                                 cards=cards, active_profile=active_profile)
        runner_process.run_fast(session)
        if not session.finished:
            raise ValueError(session.problem)
    except Exception as exc:
        log.exception('Capital decision %s failed', task['id'])
        conn.execute("UPDATE capital_decision_tasks SET status='failed',error=? WHERE id=? AND status='running'",
                     (market.redact_error(exc), task['id']))
    score(conn, close_day=resolved_close_day, force=True)
    return True
