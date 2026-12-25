"""Serve one after-close proposal to the worker's structured submission runner."""
import logging
import time
from collections.abc import Iterable
from functools import partial

from jsonschema import Draft202012Validator
from mcp import types
from pydantic import Field, ValidationError

from a_share_research import (
    capital_material, capital_recommendations, capital_scoring, db, fast_mcp, gate, market, model_profile,
    portfolio_evidence, report, research_queries, reviewing, runner_process,
)
from a_share_research.core.json_schema import strict_tool_schema, validation_message
from a_share_research.policy import account_view
from a_share_research.prompts import load_texts, render_prompt, schema_for, tool_wording
from a_share_research.runner_mcp import RECORD_CALL_META_FIELDS, receipt, tool

log = logging.getLogger(__name__)
STAGE = 'capital_decide'
INSTRUCTION_TEMPLATE = 'capital/system.j2'
MAX_EVALUATIONS = 12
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
_PROPOSAL_SCHEMA = schema_for(*_PROPOSAL_WORDING.values())


class EvaluateLegsInput(capital_recommendations.Fields):
    legs: list[capital_recommendations.RequestedLeg] = Field(min_length=1)


class ResearchReportInput(capital_recommendations.Fields):
    code: capital_recommendations.Code
    report_id: int | None = Field(default=None, gt=0)


_DESCRIPTIONS = load_texts("capital/tools/descriptions.json", "research_report", "evaluate_legs", "submit_proposal")
REPORT_FIELDS = ('verdict', 'summary', 'memo', 'answer', 'business', 'financial', 'risks', 'valuation', 'valuation_calc',
                 'stance', 'stance_calc', 'judgment', 'checkpoints', 'open_questions', 'gaps', 'market_date', 'review_audit')
RESEARCH_REPORT = types.Tool(name='research_report', description=_DESCRIPTIONS['research_report'],
                             input_schema=strict_tool_schema(ResearchReportInput, omit_optional_nulls=True))
EVALUATE_LEGS_SCHEMA = strict_tool_schema(EvaluateLegsInput)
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
    schema = strict_tool_schema(ProposalInput, omit_optional_nulls=True, schema_generator=_PROPOSAL_SCHEMA)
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


class CapitalSession:
    stage: model_profile.Stage = STAGE

    def __init__(self, conn, task, snapshot, parameters, material, *,
                 cards: dict[str, dict | None], active_profile: model_profile.ActiveProfile):
        self.conn, self.task_id = conn, task['id']
        self.request_id, self.created_by = task['request_id'], task['created_by']
        self.close_day, self.ledger_version = task['close_day'], task['ledger_version']
        self.frameworks = {c['code']: c['framework'] for c in material['companies']}
        self.snapshot, self.parameters, self.cards = snapshot, parameters, cards
        companies = {c['code'] for c in material['companies']}
        self.candidate_codes = companies | snapshot.candidate_closes.keys()
        self.evidence = portfolio_evidence.Evidence(companies | snapshot.holdings.keys(), snapshot.as_of)
        self.active_profile = active_profile
        self.system_prompt = render_capital_system_prompt()
        self.audit = active_profile.instruction_audit(INSTRUCTION_TEMPLATE, self.system_prompt)
        limits = active_profile.profile.limits
        self.limit = limits.capital_decision_attempts
        self.material = material | {'model_calls_limit': self.limit}
        self.deadline = time.monotonic() + limits.run_seconds
        self.attempt = 0
        self.evaluations = 0
        self.finished = False
        self.problem = '未收到有效资金建议'
        self.failure: Exception | None = None
        self.last_error_kind: str | None = None

    def _context(self):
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

    def _bind_leg(self, leg: dict) -> dict:
        # A rejected earlier buy does not open a position. Bind every opening attempt independently.
        if leg['side'] == 'buy' and leg['code'] not in self.snapshot.holdings:
            return leg | {'framework': self.frameworks.get(leg['code'])}
        return leg

    def _rule(self, proposals):
        return capital_material.rule(self.snapshot, self.parameters, capital_material.scenario_legs(proposals),
                                     cards=self.cards)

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
            return receipt({'error': '本次已是最后一次模型调用，不可再试算；仅接受 submit_proposal'}, error=True)
        if self.evaluations >= MAX_EVALUATIONS:
            return receipt({'error': f'本次资金决定试算次数已达上限（{MAX_EVALUATIONS} 次），仅接受 submit_proposal'}, error=True)
        self.evaluations += 1
        try:
            requested = EvaluateLegsInput.model_validate(arguments)
            legs = [capital_recommendations.ProposedLeg(**self._bind_leg(leg.model_dump())) for leg in requested.legs]
            capital_recommendations.validate_legs(
                legs, held=self.snapshot.holdings.keys(),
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
            proposal = ProposalInput.model_validate(proposal).model_dump(exclude_unset=True)
            for group in proposal['changes'] + proposal.get('alternatives', []):
                group['legs'] = [self._bind_leg(leg) for leg in group['legs']]
            parsed = capital_recommendations.validate_proposal(
                proposal, self.snapshot, self.candidate_codes, frameworks=self.frameworks,
            )
            return self._freeze(proposal, parsed)
        except ValidationError as exc:
            self.problem = validation_message(exc.errors(include_input=False))
            return receipt({'error': self.problem}, error=True)
        except capital_recommendations.ProposalError as exc:
            self.problem = str(exc)
            return receipt({'error': self.problem}, error=True)

    def _freeze(self, proposal, parsed):
        legs = [leg for change in parsed.changes for leg in change.legs]
        ruling = self._rule(legs)
        if legs:
            ruling['worst_case'] = capital_material.worst_case(self.snapshot, self.parameters, legs, ruling, self.cards)
        if parsed.alternatives:
            # Only host-computed legs and comparisons are published for each alternative.
            alternatives = (self._rule(alternative.legs) for alternative in parsed.alternatives)
            ruling['alternatives'] = [{k: v for k, v in value.items() if k in ('legs', 'comparison')}
                                      for value in alternatives]
        problems = [{k: leg[k] for k in ('index', 'code', 'reason_code', 'detail')}
                    for leg in ruling['legs'] if leg['status'] != 'executable']
        snapshot = self.snapshot
        with db.transaction(self.conn):
            if not self.conn.execute("SELECT 1 FROM capital_decision_tasks WHERE id=? AND status='running'",
                                     (self.task_id,)).fetchone():
                raise ValueError('资金决定任务已不在执行中，已中止提交')
            if account_view.account_watermarks(self.conn) != snapshot.watermarks:
                raise ValueError('冻结后绑定账户、账本或持仓资料已变化，已中止提交')
            account_view.effective_policy(self.conn, expected_id=snapshot.activation_id)
            if problems and self.attempt < self.limit:
                self.problem = '；'.join(p['detail'] for p in problems)
                return receipt({'legs': problems}, error=True)
            if legs and (unsafe := ruling['worst_case']['problems']) and self.attempt < self.limit:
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
        snapshot, parameters, material, cards = capital_material.prepare_session(conn)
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
