"""Serve one after-close proposal to the worker's structured submission runner."""
import logging
import time

import anyio
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from pydantic import Field, ValidationError

from a_share_research import capital_material, capital_recommendations, capital_scoring, db, gate, market, model_profile, runner_process, service
from a_share_research.policy.v0 import domain
from a_share_research.policy.v0.portfolio_scenario import Leg
from a_share_research.prompts import render_prompt
from a_share_research.research_mcp import _receipt, record_call_tool
from a_share_research.tools import validation_message

log = logging.getLogger(__name__)
STAGE = 'capital_decide'
MAX_EVALUATIONS = 12
AUDIT = record_call_tool([STAGE])
AUDIT_SCHEMA = Draft202012Validator(AUDIT.input_schema)


class EvaluateLegsInput(capital_recommendations._Fields):
    legs: list[capital_recommendations.ProposedLeg] = Field(min_length=1)


TOOLS = [
    types.Tool(name='next_comparison', input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False}),
    types.Tool(
        name='evaluate_legs',
        description='只读试算一组交易腿在冻结账户与政策约束下的可执行性、止损风险及扣费后方案比较，不冻结建议也不计入轮数。',
        input_schema=EvaluateLegsInput.model_json_schema(),
    ),
    types.Tool(name='submit_proposal', input_schema=capital_recommendations.Proposal.model_json_schema()),
    AUDIT,
]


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
        self.issued = False
        self.finished = False
        self.problem = '未收到有效资金建议'
        self.failure: Exception | None = None
        self.last_error_kind: str | None = None

    def _next(self):
        if self.issued:
            return _receipt({'status': 'done'})
        self.issued = True
        return _receipt(dict(status='task', task_id=self.task_id, task=STAGE, tool='submit_proposal',
                             max_attempts=self.limit, profile_sha256=self.active_profile.sha256,
                             remaining_ms=int((self.deadline - time.monotonic()) * 1000),
                             system_prompt=render_prompt('capital_decide_system.j2'),
                             prompt=render_prompt('capital_decide.j2', material=gate.canonical(self.material))))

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
        if self.evaluations >= MAX_EVALUATIONS:
            return _receipt({'error': f'本次资金决定试算次数已达上限（{MAX_EVALUATIONS} 次），请直接用 submit_proposal 提交最终建议'}, error=True)
        self.evaluations += 1
        try:
            parsed = EvaluateLegsInput.model_validate(arguments)
            held = set(self.snapshot.holdings)
            opened = set(held)
            for i, leg in enumerate(parsed.legs):
                if leg.code not in held and leg.code not in self.candidate_names:
                    raise capital_recommendations.ProposalError(f'legs[{i}].code 须为本次材料中的候选或持仓代码')
                if leg.framework is not None and leg.framework not in domain.FRAMEWORK_ALIASES:
                    raise capital_recommendations.ProposalError(f'legs[{i}].framework 须为有效框架（A/B/C/D/E/F 或全称）')
                if leg.side == 'buy' and leg.code not in opened:
                    path = f'legs[{i}].framework'
                    if leg.code in self.frameworks:
                        expected = self.frameworks[leg.code]
                        if expected is None:
                            raise capital_recommendations.ProposalError(
                                f'legs[{i}].code {leg.code} 的行业未确认，材料 opening 未给出框架，暂不新开仓')
                        if leg.framework is None:
                            raise capital_recommendations.ProposalError(f'{path} 是新开仓必填字段，须为 {expected}')
                        if domain.FRAMEWORK_ALIASES.get(leg.framework) != expected:
                            raise capital_recommendations.ProposalError(
                                f'{path} 须为 {expected}，即材料中该候选 opening 按行业给出的框架')
                    elif leg.framework is None:
                        raise capital_recommendations.ProposalError(f'{path} 是新开仓必填字段')
                    opened.add(leg.code)
            legs = [Leg(**leg.model_dump()) for leg in parsed.legs]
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
        problems = [{k: leg[k] for k in ('index', 'code', 'reason_code', 'detail')}
                    for leg in ruling['legs'] if leg['status'] != 'executable']
        if problems and self.attempt < self.limit:
            self.problem = '；'.join(p['detail'] for p in problems)
            return _receipt({'legs': problems}, error=True)
        with db.transaction(self.conn):
            record = capital_recommendations.save(self.conn, request_id=self.request_id, created_by=self.created_by,
                                                  snapshot=self.snapshot, proposal=proposal, ruling=ruling,
                                                  candidate_codes=self.candidate_names, gaps=self.gaps)
            names = self.material['holding_names'] | self.candidate_names
            for ask in parsed.research:
                service.submit(self.conn, ask.code, f"{record['id']}:{ask.code}", requester='capital-decision',
                               name=names[ask.code], question=ask.question)
            self.conn.execute("UPDATE capital_decision_tasks SET status='done',recommendation_id=? WHERE id=?",
                              (record['id'], self.task_id))
        self.finished = True
        return _receipt({'status': 'frozen', 'recommendation_id': record['id']})

    async def serve(self, read_stream, write_stream):
        async def list_tools(ctx, params):
            return types.ListToolsResult(tools=TOOLS)

        async def call_tool(ctx, params):
            try:
                if params.name == 'next_comparison':
                    return self._next()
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

        server = Server('a-share-capital', on_list_tools=list_tools, on_call_tool=call_tool)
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
        if task['request_id'] != service.capital_request_id(snapshot.account_scope, resolved_close_day):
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
