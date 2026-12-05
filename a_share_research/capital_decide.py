"""Serve one after-close proposal to the worker's structured submission runner."""
import logging
import time
from collections.abc import Iterable

import anyio
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from pydantic import Field, ValidationError

from a_share_research import capital_material, capital_recommendations, capital_scoring, db, gate, market, model_profile, runner_process, service
from a_share_research.policy.v0.portfolio_scenario import Leg
from a_share_research.prompts import render_prompt
from a_share_research.research_mcp import _receipt, record_call_tool
from a_share_research.tools import validation_message

log = logging.getLogger(__name__)
STAGE = 'capital_decide'
CONTEXT_URI = 'capital://task/context'
MAX_EVALUATIONS = 12
AUDIT = record_call_tool([STAGE])
AUDIT_SCHEMA = Draft202012Validator(AUDIT.input_schema)


class EvaluateLegsInput(capital_recommendations.Fields):
    legs: list[capital_recommendations.ProposedLeg] = Field(min_length=1)


def _inline_json_schema_defs(schema: dict) -> dict:
    """Inline the local Pydantic definitions that pi's strict tool schemas cannot reference."""
    definitions = schema.get('$defs', {})

    def expand(node):
        if isinstance(node, list):
            return [expand(item) for item in node]
        if isinstance(node, dict):
            if '$ref' in node and node['$ref'].startswith('#/$defs/'):
                target = definitions[node['$ref'].removeprefix('#/$defs/')]
                return expand(target) | {key: expand(value) for key, value in node.items() if key != '$ref'}
            return {key: expand(value) for key, value in node.items()}
        return node

    return expand({key: value for key, value in schema.items() if key != '$defs'})


EVALUATE_LEGS_SCHEMA = _inline_json_schema_defs(EvaluateLegsInput.model_json_schema())
EVALUATE_LEGS = types.Tool(
    name='evaluate_legs',
    description='只读试算交易腿的可执行性、止损风险及扣费后比较；单独买入个股可试算基准仓筹资，提交建议仍须列出全部交易腿。',
    input_schema=EVALUATE_LEGS_SCHEMA,
)


def proposal_schema(held: Iterable[str]) -> dict:
    """The Proposal schema with holdings closed to the frozen held codes, each required.

    Strict tool schemas reject open-keyed maps; fixed keys also keep the decoder from dropping a holding or adding
    one the account does not hold. validate_proposal still checks the same rule for any other caller.
    Optional fields are declared without their null branch: strict decoding fills every optional field, and pi
    drops a null only where the schema does not allow it, so frozen proposals keep omitting unused fields.
    """
    def omit_null(node):
        if isinstance(node, list):
            return [omit_null(item) for item in node]
        if not isinstance(node, dict):
            return node
        if node.get('default', ...) is None and {'type': 'null'} in node.get('anyOf', ()):
            value, = (branch for branch in node['anyOf'] if branch != {'type': 'null'})
            node = value | {k: v for k, v in node.items() if k not in ('anyOf', 'default')}
        return {key: omit_null(value) for key, value in node.items()}

    schema = omit_null(_inline_json_schema_defs(capital_recommendations.Proposal.model_json_schema()))
    holdings = schema['properties']['holdings']
    decision, = holdings.pop('patternProperties').values()
    codes = sorted(held)
    holdings |= {'properties': dict.fromkeys(codes, decision), 'required': codes, 'additionalProperties': False}
    return schema


class CapitalSession:
    def __init__(self, conn, task, snapshot, parameters, material, *,
                 active_profile: model_profile.ActiveProfile):
        self.conn, self.task_id = conn, task['id']
        self.request_id, self.created_by = task['request_id'], task['created_by']
        self.snapshot, self.parameters, self.material = snapshot, parameters, material
        self.candidate_names = {c['code']: c['name'] for c in material['candidates']}
        self.frameworks = {c['code']: c['opening']['framework'] for c in material['candidates'] if 'opening' in c}
        self.cards = material.get('holding_cards', {}) | {c['code']: c.get('card') for c in material['candidates']}
        self.gaps = {code: card['gaps'] for code, card in self.cards.items() if card is not None}
        self.active_profile = active_profile
        self.limit = self.active_profile.profile.limits.capital_decision_attempts
        self.deadline = time.monotonic() + self.active_profile.profile.limits.run_seconds
        self.attempt = 0
        self.evaluations = 0
        self.finished = False
        self.problem = '未收到有效资金建议'
        self.failure: Exception | None = None
        self.last_error_kind: str | None = None

    def _context(self):
        return dict(task_id=self.task_id, max_attempts=self.limit, profile_sha256=self.active_profile.sha256,
                    remaining_ms=max(0, int((self.deadline - time.monotonic()) * 1000)),
                    system_prompt=render_prompt('capital_decide_system.j2'),
                    prompt=render_prompt('capital_decide.j2', material=gate.canonical(self.material)))

    def _record(self, call):
        AUDIT_SCHEMA.validate(call)
        if self.finished or self.attempt >= self.limit:
            raise ValueError('资金决定调用已达上限或已冻结')
        self.conn.execute("UPDATE capital_decision_tasks SET calls=json_insert(calls,'$[#]',json(?)) WHERE id=?",
                          (gate.canonical(call), self.task_id))
        self.attempt += 1
        self.last_error_kind = call['error_kind']
        return _receipt({'attempt': self.attempt})

    def _evaluate_legs(self, arguments):
        if self.finished or not self.attempt:
            raise ValueError('交易腿试算须对应本任务尚未冻结的模型调用')
        if self.attempt >= self.limit:
            return _receipt({'error': '本次已是最后一次模型调用，不可再试算；请立即调用 submit_proposal 提交最终建议'}, error=True)
        if self.evaluations >= MAX_EVALUATIONS:
            return _receipt({'error': f'本次资金决定试算次数已达上限（{MAX_EVALUATIONS} 次），请直接用 submit_proposal 提交最终建议'}, error=True)
        self.evaluations += 1
        try:
            parsed = EvaluateLegsInput.model_validate(arguments)
            capital_recommendations.validate_legs(
                parsed.legs, held=self.snapshot.holdings.keys(),
                candidate_codes=self.candidate_names, ready_codes=self.snapshot.ready_codes, frameworks=self.frameworks,
                path_prefix='legs',
            )
            legs = [Leg(**leg.model_dump()) for leg in parsed.legs]
            if len(legs) == 1 and legs[0].side == 'buy':
                legs = capital_material.cash_buy_legs(self.snapshot, self.parameters, legs[0])
            return _receipt(capital_material.rule(self.snapshot, self.parameters, legs, cards=self.cards))
        except ValidationError as exc:
            return _receipt({'error': validation_message(exc.errors(include_input=False))}, error=True)
        except capital_recommendations.ProposalError as exc:
            return _receipt({'error': str(exc)}, error=True)

    def _submit(self, proposal):
        if self.finished or not self.attempt:
            raise ValueError('资金提议须对应本任务尚未冻结的模型调用')
        try:
            parsed = capital_recommendations.validate_proposal(proposal, self.snapshot, self.candidate_names,
                                                               self.material['active_research'], self.frameworks,
                                                               self.gaps)
            return self._freeze(capital_recommendations.resolved(proposal, parsed), parsed)
        except ValidationError as exc:
            self.problem = validation_message(exc.errors(include_input=False))
            return _receipt({'error': self.problem}, error=True)
        except capital_recommendations.ProposalError as exc:
            self.problem = str(exc)
            return _receipt({'error': self.problem}, error=True)

    def _freeze(self, proposal, parsed):
        legs = [Leg(**leg.model_dump()) for change in parsed.changes for leg in change.legs]
        ruling = capital_material.rule(self.snapshot, self.parameters, legs, cards=self.cards)
        if parsed.alternatives:
            # Owners read amounts the host computed, not the author's restatement of them.
            ruling['alternatives'] = [
                {k: v for k, v in capital_material.rule(
                    self.snapshot, self.parameters, [Leg(**leg.model_dump()) for leg in alternative.legs],
                    cards=self.cards).items() if k in ('legs', 'comparison')}
                for alternative in parsed.alternatives]
        problems = [{k: leg[k] for k in ('index', 'code', 'reason_code', 'detail')}
                    for leg in ruling['legs'] if leg['status'] != 'executable']
        if problems and self.attempt < self.limit:
            self.problem = '；'.join(p['detail'] for p in problems)
            return _receipt({'legs': problems}, error=True)
        with db.transaction(self.conn):
            record = capital_recommendations.save(self.conn, request_id=self.request_id, created_by=self.created_by,
                                                  snapshot=self.snapshot, proposal=proposal, ruling=ruling,
                                                  candidate_codes=self.candidate_names, parsed=parsed)
            names = self.material['holding_names'] | self.candidate_names
            for ask in parsed.research:
                service.submit(self.conn, ask.code, f"{record['id']}:{ask.code}", requester='capital-decision',
                               name=names[ask.code], question=ask.question)
            self.conn.execute("UPDATE capital_decision_tasks SET status='done',recommendation_id=? WHERE id=?",
                              (record['id'], self.task_id))
        self.finished = True
        return _receipt({'status': 'frozen', 'recommendation_id': record['id']})

    async def serve(self, read_stream, write_stream):
        resource = types.Resource(uri=CONTEXT_URI, name='task_context', mime_type='application/json')
        tools = [EVALUATE_LEGS, types.Tool(name='submit_proposal', input_schema=proposal_schema(self.snapshot.holdings)),
                 AUDIT]

        async def list_resources(ctx, params):
            return types.ListResourcesResult(resources=[resource])

        async def read_resource(ctx, params):
            if str(params.uri) != CONTEXT_URI:
                raise MCPError(types.INVALID_PARAMS, '当前任务的上下文位于 ' + CONTEXT_URI)
            return types.ReadResourceResult(contents=[types.TextResourceContents(
                uri=resource.uri, mime_type=resource.mime_type, text=gate.canonical(self._context()))])

        async def list_tools(ctx, params):
            return types.ListToolsResult(tools=tools)

        async def call_tool(ctx, params):
            try:
                if params.name == 'record_call':
                    return self._record(params.arguments)
                if params.name == 'evaluate_legs':
                    return self._evaluate_legs(params.arguments)
                if params.name == 'submit_proposal':
                    return self._submit(params.arguments)
                raise MCPError(types.INVALID_PARAMS, '未知资金决定工具')
            except Exception as exc:
                self.failure = exc
                scope.cancel()
                await anyio.sleep_forever()

        server = Server('a-share-capital', on_list_tools=list_tools, on_call_tool=call_tool,
                        on_list_resources=list_resources, on_read_resource=read_resource)
        with anyio.CancelScope() as scope:
            await server.run(read_stream, write_stream, server.create_initialization_options())
        if self.failure is not None:
            raise self.failure


def tick(conn) -> bool:
    task = conn.execute("""UPDATE capital_decision_tasks SET status='running' WHERE id=(
        SELECT id FROM capital_decision_tasks WHERE status='queued' ORDER BY id LIMIT 1)
        RETURNING id,request_id,created_by""").fetchone()
    if task is None:
        try:
            capital_scoring.tick(conn, force=False)
        except Exception:
            log.exception('Capital scoring tick failed')
        return False
    resolved_close_day = task['request_id'][-10:]
    try:
        try:
            active_profile = model_profile.load_active()
        except (OSError, ValueError) as exc:
            raise ValueError(f'模型配置无效：{exc}') from exc
        snapshot, parameters, material = capital_material.prepare(conn)
        resolved_close_day = material['close_day']
        parsed = service.parse_capital_request_id(task['request_id'])
        if parsed is None or (snapshot.account_scope, resolved_close_day) != parsed[:2]:
            raise ValueError('账户范围或收盘日已变化，无法按原时点冻结建议')
        session = CapitalSession(conn, task, snapshot, parameters, material, active_profile=active_profile)
        runner_process.run_capital(session)
        if not session.finished:
            raise ValueError(session.problem)
    except Exception as exc:
        log.exception('Capital decision %s failed', task['id'])
        conn.execute("UPDATE capital_decision_tasks SET status='failed',error=? WHERE id=? AND status='running'",
                     (market.redact_error(exc), task['id']))
    try:
        capital_scoring.tick(conn, close_day=resolved_close_day, force=True)
    except Exception:
        log.exception('Capital scoring tick failed')
    return True
