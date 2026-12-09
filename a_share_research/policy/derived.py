"""Pure evaluations and immutable receipts derived from verified saved monitor snapshots."""
from copy import deepcopy
from datetime import datetime
import json
import os
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from a_share_research import db, gate
from a_share_research.policy import evaluation, monitor, registry
from a_share_research.policy.v0 import monitor_contract, portfolio_scenario, position_size

Code = Annotated[str, Field(pattern=r'^[0-9]{6}$')]
Quantity = Annotated[int, Field(strict=True, gt=0)]


class PositionProposal(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    code: str = Field(pattern=r'^[0-9]{6}$')
    price: float = Field(gt=0)
    framework: Literal['A', 'B', 'C', 'D', 'E', 'F']
    cash: float | None = Field(default=None, ge=0)


class ScenarioProposal(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    sales: dict[Code, Quantity] = Field(min_length=1)
    fees: float = Field(ge=0)
    cash: float | None = Field(default=None, ge=0)


class Reference(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    id: int = Field(gt=0)
    input_hash: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    result_hash: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class PositionBundle(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    risk_policy: dict
    snapshot: dict
    monitor_evaluation: Reference
    proposal: PositionProposal


class ScenarioBundle(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)
    risk_policy: dict
    snapshot: dict
    monitor_evaluation: Reference
    proposal: ScenarioProposal


def validate_position_proposal(value: dict) -> dict:
    return PositionProposal.model_validate(value).model_dump(mode='json')


def validate_scenario_proposal(value: dict) -> dict:
    return ScenarioProposal.model_validate(value).model_dump(mode='json')


def _validate_derived_bundle(bundle: dict, parameters: dict, model: type[BaseModel]) -> tuple[BaseModel, dict]:
    evaluation._json(bundle)
    evaluation.validate_parameters(parameters)
    parsed = model.model_validate(bundle)
    if gate.canonical(parsed.risk_policy) != gate.canonical(parameters):
        raise evaluation.EvaluationError('bundle.risk_policy does not match registered parameters')
    snapshot = deepcopy(parsed.snapshot)
    monitor_contract.validate_monitor_snapshot(snapshot)
    if gate.canonical(snapshot['account']['risk_policy']) != gate.canonical(parameters):
        raise evaluation.EvaluationError('snapshot risk policy does not match registered parameters')
    if (parsed.monitor_evaluation.result_hash is not None
            and gate.digest(snapshot) != parsed.monitor_evaluation.result_hash):
        raise evaluation.EvaluationError('snapshot does not match saved monitor result hash')
    return parsed, snapshot


def evaluate_position(bundle: dict, parameters: dict) -> dict:
    """Reject invalid provenance; retain legacy sizing failures as unavailable results."""
    parsed, snapshot = _validate_derived_bundle(bundle, parameters, PositionBundle)
    proposal = parsed.proposal
    try:
        sizing = position_size.size(snapshot, proposal.code, proposal.price, proposal.framework, cash=proposal.cash)
        stdout = json.dumps(sizing, ensure_ascii=False, allow_nan=False) + '\n'
    except (ValueError, OverflowError) as exc:
        return dict(status='unavailable', exit_code=1, stdout='', stderr=f'定仓不可计算：{exc}\n', sizing=None)
    return dict(status='ready', exit_code=0, stdout=stdout, stderr='', sizing=sizing)


def evaluate_scenario(bundle: dict, parameters: dict) -> dict:
    """Reject invalid provenance; retain legacy scenario failures as unavailable results."""
    parsed, snapshot = _validate_derived_bundle(bundle, parameters, ScenarioBundle)
    proposal = parsed.proposal
    try:
        scenario = portfolio_scenario.compare(snapshot, proposal.sales, fees=proposal.fees, cash=proposal.cash)
        stdout = json.dumps(scenario, ensure_ascii=False, allow_nan=False) + '\n'
    except (ValueError, OverflowError) as exc:
        return dict(status='unavailable', exit_code=1, stdout='', stderr=f'情景不可计算：{exc}\n', scenario=None)
    return dict(status='ready', exit_code=0, stdout=stdout, stderr='', scenario=scenario)


def verify_parent(conn, receipt):
    """Check the stored derivation against its immutable parent, without consulting current state."""
    ref = Reference.model_validate(receipt['input']['monitor_evaluation'])
    cols = registry._evaluation_columns(conn, alias='')
    row = conn.execute(f'SELECT {cols} FROM policy_evaluations WHERE id=?', (ref.id,)).fetchone()
    if row is None:
        raise registry.PolicyError('派生评估关联的监控评估不存在')
    parent = registry._evaluation(row)
    if (parent['mode'] != 'service_monitor_capture' or parent['id'] >= receipt['id']
            or parent['identity'] != receipt['identity'] or parent['activation_id'] != receipt['activation_id']
            or (ref.input_hash is not None and ref.input_hash != gate.digest(parent['input']))
            or (ref.result_hash is not None and ref.result_hash != gate.digest(parent['result']))
            or receipt['input']['snapshot'] != parent['result']
            or not isinstance(parent['input'], dict) or receipt['input'].get('risk_policy') != parent['input'].get('risk_policy')
            or receipt['capture_context']['source'] != parent['capture_context']['source']):
        raise registry.PolicyError('派生评估输入与关联监控评估不一致')


def run(conn, principal, database, request_id, expected_activation_id, monitor_evaluation_id, proposal,
        *, action, context_version, evaluate):
    """Append a caller-selected pure evaluation while policy and account source still match the parent."""
    from a_share_research.policy import capture
    request_id = registry._text(request_id, 'request_id')
    if type(monitor_evaluation_id) is not int or monitor_evaluation_id < 1:
        raise registry.PolicyError('monitor_evaluation_id 须为监控评估编号', 422)
    request = monitor._request(expected_activation_id) | dict(
        action=action, monitor_evaluation_id=monitor_evaluation_id, proposal=proposal)
    # Calculation has no network I/O. Keep parent/source checks and the append in one transaction.
    with db.transaction(conn):
        registry._authorize(conn, principal)
        saved = monitor._existing(conn, principal, request_id, request)
        if saved is not None:
            return registry.evaluation(conn, principal, saved['id'])
        activation, manifest = registry._active_policy(conn)
        if activation['id'] != expected_activation_id:
            raise registry.PolicyError('生效政策已变化或尚未启用，请先读取当前指针')
        try:
            capture._current_policy(manifest['parameters'], datetime.fromisoformat(db.now()))
        except ValueError:
            raise registry.PolicyError('当前参数与生效政策不一致，须先核对政策') from None
        parent = registry.evaluation(conn, principal, monitor_evaluation_id)
        if (parent['mode'] != 'service_monitor_capture' or parent['activation_id'] != activation['id']
                or parent['identity'] != manifest['identity'] or not isinstance(parent['input'], dict) or parent['input'].get('risk_policy') != manifest['parameters']):
            raise registry.PolicyError('须引用当前生效政策的服务端监控回执；请先重新监控')
        from a_share_research.policy import account_input
        parent_source = parent['capture_context']['source']
        expected_wm = account_input.source_watermarks(parent_source)
        if 'source_sha256' in parent_source or account_input.watermarks(conn) != expected_wm:
            raise registry.PolicyError('账户来源已不同于监控快照，请先重新监控')
        if manifest['parameters'].get('account_scope') != parent_source['watermark']['account_scope']:
            raise registry.PolicyError('生效政策的账户范围与账本绑定不一致')
        bundle = json.loads(gate.canonical(dict(risk_policy=manifest['parameters'], snapshot=parent['result'],
            monitor_evaluation=dict(id=parent['id']),
            proposal=proposal)))
        try:
            result = evaluate(bundle, manifest['parameters'])
            capture._current_policy(manifest['parameters'], datetime.fromisoformat(db.now()))
        except ValueError as exc:
            raise registry.PolicyError(f'派生评估输入或政策校验失败：{monitor._validation_detail(exc)}', 422) from None
        if account_input.watermarks(conn) != expected_wm:
            raise registry.PolicyError('计算期间账户来源改变，未保存派生结果')
        stamp = db.now()
        context = dict(schema_version=context_version, request=request, source=parent_source, derived_at=stamp,
                       code_commit=os.environ.get('GIT_COMMIT') or None)
        cursor = conn.execute('INSERT INTO policy_evaluations '
            '(identity,activation_id,created_at,created_by,request_id,input,result,capture_context) '
            'VALUES (?,?,?,?,?,?,?,?)',
            (manifest['identity'], activation['id'], stamp, principal.key_id, request_id,
             gate.canonical(bundle), gate.canonical(result), gate.canonical(context)))
        return registry.evaluation(conn, principal, cursor.lastrowid)


def run_position_size(conn, principal, database, request_id, expected_activation_id, monitor_evaluation_id, proposal):
    try:
        proposal = validate_position_proposal(proposal)
    except ValueError:
        raise registry.PolicyError('拟买入代码、价格、框架或可用资金不符合定仓参数要求', 422) from None
    return run(conn, principal, database, request_id, expected_activation_id, monitor_evaluation_id, proposal,
               action='policy.position_size', context_version=6, evaluate=evaluate_position)


def run_portfolio_scenario(conn, principal, database, request_id, expected_activation_id, monitor_evaluation_id, proposal):
    try:
        proposal = validate_scenario_proposal(proposal)
    except ValueError:
        raise registry.PolicyError('须明确提供拟卖出代码、正整数股数和非负费用；可选现金须为非负数', 422) from None
    return run(conn, principal, database, request_id, expected_activation_id, monitor_evaluation_id, proposal,
               action='policy.portfolio_scenario', context_version=7, evaluate=evaluate_scenario)
