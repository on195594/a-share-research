"""Serve one after-close proposal to the worker's structured submission runner."""
import logging
import time
from collections.abc import Iterable
from dataclasses import replace

import anyio
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from pydantic import Field, ValidationError

from a_share_research import (
    capital_material, capital_recommendations, capital_scoring, db, gate, market, model_profile,
    research_queries, runner_process,
)
from a_share_research.core.json_schema import strict_tool_schema, validation_message
from a_share_research.report import CapitalFollowupRun
from a_share_research.policy.portfolio_scenario import Leg
from a_share_research.prompts import render_capital_system_prompt, render_prompt
from a_share_research.research_mcp import _receipt, record_call_tool

log = logging.getLogger(__name__)
STAGE = 'capital_decide'
CONTEXT_URI = 'capital://task/context'
MAX_EVALUATIONS = 12
AUDIT = record_call_tool([STAGE])
AUDIT_SCHEMA = Draft202012Validator(AUDIT.input_schema)


class EvaluateLegsInput(capital_recommendations.Fields):
    legs: list[capital_recommendations.ProposedLeg] = Field(min_length=1)


EVALUATE_LEGS_SCHEMA = strict_tool_schema(EvaluateLegsInput)
EVALUATE_LEGS = types.Tool(
    name='evaluate_legs',
    description='只读试算一组交易腿在冻结账户与政策约束下的可执行性、止损风险及扣费后方案比较（存在 previous_change 时附带同期限 vs_previous 对照）；不冻结建议，但每次模型往返计入总调用轮数。',
    input_schema=EVALUATE_LEGS_SCHEMA,
)


def proposal_schema(held: Iterable[str], research_limit: int) -> dict:
    """The Proposal schema with holdings closed to the frozen held codes, each required.

    Strict tool schemas reject open-keyed maps; fixed keys also keep the decoder from dropping a holding or adding
    one the account does not hold. validate_proposal still checks the same rule for any other caller.
    Optional fields are declared without their null branch: strict decoding fills every optional field, and pi
    drops a null only where the schema does not allow it, so frozen proposals keep omitting unused fields.
    """
    schema = strict_tool_schema(capital_recommendations.Proposal, omit_optional_nulls=True)
    schema['properties']['research']['maxItems'] = research_limit
    holdings = schema['properties']['holdings']
    decision, = holdings.pop('patternProperties').values()
    codes = sorted(held)
    holdings |= {'properties': dict.fromkeys(codes, decision), 'required': codes, 'additionalProperties': False}
    return schema


class CapitalSession:
    def __init__(self, conn, task, snapshot, parameters, material, *,
                 active_profile: model_profile.ActiveProfile,
                 previous_plan: capital_material.PriorPlanContext | None = None):
        self.conn, self.task_id = conn, task['id']
        self.request_id, self.created_by = task['request_id'], task['created_by']
        self.close_day, self.ledger_version = task['close_day'], task['ledger_version']
        self.frameworks = {c['code']: c['opening']['framework'] for c in material['candidates'] if 'opening' in c}
        model_material = capital_material.for_model(material)
        self._candidate_evidence = capital_material.candidate_evidence(material, model_material)
        self._previous_plan = (
            previous_plan
            if previous_plan is not None
            else capital_material.prior_plan_context(snapshot, parameters, model_material.get('previous_change'))
        )
        self.snapshot, self.parameters, self.material = snapshot, parameters, model_material
        self.candidate_names = {c['code']: c['name'] for c in material['candidates']}
        self.cards = material.get('holding_cards', {}) | {c['code']: c.get('card') for c in material['candidates']}
        self.gaps = {code: card['gaps'] for code, card in self.cards.items() if card and card['gaps']}
        self.material['research_blocked'] = [code for code in material['research_blocked'] if code in self.gaps]
        self.active_profile = active_profile
        limits = active_profile.profile.limits
        self.limit = limits.capital_decision_attempts
        self.research_limit = limits.capital_research_requests
        self.deadline = time.monotonic() + limits.run_seconds
        self.attempt = 0
        self.evaluations = 0
        self.finished = False
        self.problem = '未收到有效资金建议'
        self.failure: Exception | None = None
        self.last_error_kind: str | None = None

    def _context(self):
        return dict(task_id=self.task_id, max_attempts=self.limit, profile_sha256=self.active_profile.sha256,
                    remaining_ms=max(0, int((self.deadline - time.monotonic()) * 1000)),
                    system_prompt=render_capital_system_prompt(self.active_profile),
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

    def _rule(self, proposals, *, include_vs_previous: bool = False):
        legs = [Leg(**leg.model_dump()) for leg in proposals]
        return capital_material.rule(
            self.snapshot,
            self.parameters,
            legs,
            cards=self.cards,
            previous=self._previous_plan if include_vs_previous else None,
            include_vs_previous=include_vs_previous,
        )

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
                candidate_codes=self.candidate_names, ready_codes=self.snapshot.ready_codes,
                addable_codes=self.snapshot.addable_codes, frameworks=self.frameworks,
                path_prefix='legs',
            )
            return _receipt(self._rule(parsed.legs, include_vs_previous=True))
        except ValidationError as exc:
            return _receipt({'error': validation_message(exc.errors(include_input=False))}, error=True)
        except capital_recommendations.ProposalError as exc:
            return _receipt({'error': str(exc)}, error=True)

    def _submit(self, proposal):
        if self.finished or not self.attempt:
            raise ValueError('资金提议须对应本任务尚未冻结的模型调用')
        try:
            parsed = capital_recommendations.validate_proposal(proposal, self.snapshot, self.candidate_names,
                                                               self.material['research_blocked'], self.frameworks,
                                                               self.gaps, limit=self.research_limit)
            return self._freeze(proposal, parsed)
        except ValidationError as exc:
            self.problem = validation_message(exc.errors(include_input=False))
            return _receipt({'error': self.problem}, error=True)
        except capital_recommendations.ProposalError as exc:
            self.problem = str(exc)
            return _receipt({'error': self.problem}, error=True)

    def _freeze(self, proposal, parsed):
        ruling = self._rule(
            (leg for change in parsed.changes for leg in change.legs),
            include_vs_previous=True,
        )
        if parsed.alternatives:
            # Only host-computed legs and comparisons are published for each alternative.
            alternatives = (
                self._rule(alternative.legs, include_vs_previous=True)
                for alternative in parsed.alternatives
            )
            ruling['alternatives'] = [{k: v for k, v in value.items() if k in ('legs', 'comparison')}
                                      for value in alternatives]
        problems = [{k: leg[k] for k in ('index', 'code', 'reason_code', 'detail')}
                    for leg in ruling['legs'] if leg['status'] != 'executable']
        if problems and self.attempt < self.limit:
            self.problem = '；'.join(p['detail'] for p in problems)
            return _receipt({'legs': problems}, error=True)
        snapshot = replace(self.snapshot, candidate_evidence=self._candidate_evidence)
        with db.transaction(self.conn):
            record = capital_recommendations.save(self.conn, request_id=self.request_id, created_by=self.created_by,
                                                  snapshot=snapshot, proposal=proposal, ruling=ruling,
                                                  candidate_codes=self.candidate_names, close_day=self.close_day,
                                                  ledger_version=self.ledger_version, parsed=parsed)
            names = self.material['holding_names'] | self.candidate_names
            for ask in parsed.research:
                code = ask.code
                question = self.gaps[code][ask.gap_index]
                research_queries.enqueue_blind_run(
                    self.conn, code=code, request_id=f"{record['id']}:{code}",
                    requester='capital-decision', name=names[code], run_request=CapitalFollowupRun(question=question),
                )
            self.conn.execute("UPDATE capital_decision_tasks SET status='done',recommendation_id=? WHERE id=?",
                              (record['id'], self.task_id))
        self.finished = True
        return _receipt({'status': 'frozen', 'recommendation_id': record['id']})

    async def serve(self, read_stream, write_stream):
        resource = types.Resource(uri=CONTEXT_URI, name='task_context', mime_type='application/json')
        schema = proposal_schema(self.snapshot.holdings, self.research_limit)
        tools = [EVALUATE_LEGS, types.Tool(name='submit_proposal', input_schema=schema), AUDIT]

        async def list_resources(ctx, params):
            return types.ListResourcesResult(resources=[resource])

        async def read_resource(ctx, params):
            if str(params.uri) != CONTEXT_URI:
                raise MCPError(types.INVALID_PARAMS, '当前任务的上下文位于 ' + CONTEXT_URI)
            return types.ReadResourceResult(contents=[types.TextResourceContents(
                uri=resource.uri, mime_type=resource.mime_type, text=gate.canonical(self._context()))])

        async def list_tools(ctx, params):
            return types.ListToolsResult(tools=tools)

        handlers = {'record_call': self._record, 'evaluate_legs': self._evaluate_legs, 'submit_proposal': self._submit}

        async def call_tool(ctx, params):
            try:
                handler = handlers.get(params.name)
                if handler is None:
                    raise MCPError(types.INVALID_PARAMS, '未知资金决定工具')
                return handler(params.arguments)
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


def recover(conn) -> None:
    conn.execute("UPDATE capital_decision_tasks SET status='failed',error='服务重启，资金决定中断' "
                 "WHERE status='running'")


def _score(conn, **params):
    try:
        capital_scoring.tick(conn, **params)
    except Exception:
        log.exception('Capital scoring tick failed')


def tick(conn) -> bool:
    task = conn.execute("""UPDATE capital_decision_tasks SET status='running' WHERE id=(
        SELECT id FROM capital_decision_tasks WHERE status='queued' ORDER BY id LIMIT 1)
        RETURNING id,request_id,scope,close_day,ledger_version,created_by""").fetchone()
    if task is None:
        _score(conn, force=False)
        return False
    scope, resolved_close_day = task['scope'], task['close_day']
    try:
        try:
            active_profile = model_profile.load_active()
        except (OSError, ValueError) as exc:
            raise ValueError(f'模型配置无效：{exc}') from exc
        snapshot, parameters, material, previous_plan = capital_material.prepare_session(conn)
        if snapshot.account_scope != scope or material['close_day'] != resolved_close_day:
            raise ValueError('账户范围或收盘日已变化，无法按原时点冻结建议')
        session = CapitalSession(conn, task, snapshot, parameters, material,
                                 active_profile=active_profile, previous_plan=previous_plan)
        runner_process.run_capital(session)
        if not session.finished:
            raise ValueError(session.problem)
    except Exception as exc:
        log.exception('Capital decision %s failed', task['id'])
        conn.execute("UPDATE capital_decision_tasks SET status='failed',error=? WHERE id=? AND status='running'",
                     (market.redact_error(exc), task['id']))
    _score(conn, close_day=resolved_close_day, force=True)
    return True
