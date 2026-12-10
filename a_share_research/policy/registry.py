"""Immutable policy identities, local activation and saved evaluation receipts."""
import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from a_share_research import api_keys, db, gate
from a_share_research.policy import account_input, identity


class PolicyError(ValueError):
    def __init__(self, message, status=409, *, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def _authorize(conn, principal):
    if not api_keys.is_active(conn, principal.key_id):
        raise PolicyError('此凭据不能读取政策与账户评估', 403)


def _text(value, name, limit=128):
    if not isinstance(value,str) or not value.strip() or len(value)>limit or not value.isprintable():
        raise PolicyError(f'{name} 须为非空文本且不超过 {limit} 字符',422)
    return value


def _version(conn, selected):
    row = conn.execute('SELECT manifest FROM policy_versions WHERE identity=?',(selected,)).fetchone()
    if row is None:
        raise PolicyError('政策身份未登记；不能将旧投影 profile 当作完整政策',404)
    try:
        manifest = json.loads(row[0])
        if (not isinstance(manifest, dict) or type(manifest.get('schema_version')) is not int
                or not isinstance(manifest.get('policy'), str)
                or not isinstance(manifest.get('parameters'), dict) or not manifest['parameters']
                or manifest.get('identity') != selected):
            raise identity.IdentityError('policy manifest malformed or differs from key')
        if manifest['schema_version'] not in (1, 2):
            identity.verify(manifest)
    except (ValueError,KeyError,TypeError) as exc:
        raise PolicyError(f'政策身份记录损坏：{exc}') from None
    return manifest


def _register_in_tx(conn, parameters: dict):
    from a_share_research.policy.evaluation import validate_parameters
    validate_parameters(parameters)
    manifest = identity.build(parameters)
    conn.execute('INSERT OR IGNORE INTO policy_versions VALUES (?,?,?,?,?)',
                 (manifest['identity'], manifest['policy'], db.now(), 0, gate.canonical(manifest)))
    if _version(conn, manifest['identity']) != manifest:
        raise PolicyError('政策身份已存在但内容不同')
    return manifest


def register(conn, parameters: dict):
    """Prepare the installed policy locally without switching the active pointer."""
    with db.transaction(conn):
        return _register_in_tx(conn, parameters)


def _current(conn):
    cursor = conn.execute('SELECT * FROM policy_activations ORDER BY id DESC LIMIT 1')
    row = cursor.fetchone()
    return dict(zip([c[0] for c in cursor.description],row)) if row else None


def _read_state(conn):
    """Read in an already authorized caller's transaction; never infer a legacy fallback."""
    activation = _current(conn)
    if activation is None:
        return dict(activation=None,manifest=None,installed=False)
    manifest = _version(conn,activation['identity'])
    return dict(activation=activation,manifest=manifest,installed=identity.installed(manifest))


def _active_policy(conn):
    state = _read_state(conn)
    if state['activation'] is None:
        raise PolicyError('生效政策尚未启用，请先读取当前指针')
    if not state['installed']:
        raise PolicyError('当前生效政策的身份版本与运行版本不一致，须重新登记并启用')
    return state['activation'], state['manifest']


def _state(conn, principal):
    """No implicit v0 fallback: a missing or legacy pointer stays visible as a gap."""
    with db.transaction(conn,immediate=False):
        _authorize(conn,principal)
        return _read_state(conn)


def _current_summary(state):
    if state['manifest']:
        state['manifest'] = {k:v for k,v in state['manifest'].items() if k not in ('files','guides')}
    return state


def current(conn, principal):
    return _current_summary(_state(conn,principal))


def _saved_activation(conn, activated_by: str, request_id: str):
    cursor = conn.execute('SELECT * FROM policy_activations WHERE activated_by=? AND request_id=?', (activated_by, request_id))
    row = cursor.fetchone()
    return dict(zip([c[0] for c in cursor.description], row)) if row else None


def _activate_in_tx(conn, selected, *, expected_id, request_id, reason, activated_by, stamp=None):
    manifest = _version(conn, selected)
    if not identity.installed(manifest):
        raise PolicyError('政策身份版本与当前运行版本不一致，须先登记当前版本的政策身份')
    from a_share_research.policy.evaluation import validate_parameters
    parameters = manifest['parameters']
    validate_parameters(parameters)
    if parameters['source'] == 'not_applied_account_scope_required':
        raise PolicyError('尚未确认账户作用域的参数只能作历史重放，不能启用')
    stamp = db.now() if stamp is None else stamp
    if account_input.policy_window_status(parameters, datetime.fromisoformat(stamp)) is not None:
        raise PolicyError('政策参数在切换时尚未生效、未确认或已经到期')
    old = _current(conn)
    if (old['id'] if old else 0) != expected_id:
        raise PolicyError('生效指针已变化，请重新读取后决定')
    conn.execute('INSERT INTO policy_activations (policy,activated_at,activated_by,identity,request_id,expected_id,reason)'
                 ' VALUES (?,?,?,?,?,?,?)',
                 (manifest['policy'], stamp, activated_by, selected, request_id, expected_id, reason))
    return _current(conn)


def activate(conn, selected, *, expected_id, request_id, reason, activated_by='local:deploy'):
    """Append a compare-and-swap pointer locally; this function has no HTTP tool."""
    request_id = _text(request_id, 'request_id')
    reason = _text(reason, 'reason', 1000)
    if type(expected_id) is not int or expected_id < 0:
        raise PolicyError('expected_id 须为当前指针编号，首次为 0', 422)
    with db.transaction(conn):
        saved = _saved_activation(conn, activated_by, request_id)
        if saved is not None:
            if (saved['identity'], saved['expected_id'], saved['reason']) != (selected, expected_id, reason):
                raise PolicyError('request_id 已用于不同政策切换')
            return saved
        return _activate_in_tx(conn, selected, expected_id=expected_id, request_id=request_id,
                               reason=reason, activated_by=activated_by)


ADJUSTABLE = {
    'max_position_risk_pct': '单一持仓参考风险预算（%）', 'max_portfolio_risk_pct': '组合参考风险预算（%）',
    'drawdown_halt_amount': '高点回落停止新增风险（元）', 'slippage_bps': '滑点（bp/边）',
    'untradable_boards': '不可交易板块', 'off_account_strategy_cash': '账户外策略现金（元）',
}


def _apply_adjust(base: dict, changes: dict) -> tuple[dict, list[str]]:
    from a_share_research.core import boards
    from a_share_research.policy.v0 import risk_policy
    parameters = dict(base)
    sources = dict(parameters['field_sources'])
    diff = []
    for field in ADJUSTABLE:
        if field not in changes:
            continue
        value = changes[field]
        old = parameters.get(field)
        if field == 'untradable_boards':
            if value is not None:
                try:
                    value = risk_policy.untradable_boards(value)
                except ValueError as exc:
                    raise PolicyError(f'参数无效：{exc}', 422) from None
                value = [b for b in boards.RESTRICTABLE if b in value]
            if set(value or ()) == set(old or ()):
                continue
        elif value == old:
            continue
        diff.append(f"{ADJUSTABLE[field]} {'未设' if old is None else old}→{'未设' if value is None else value}")
        if value is None:
            parameters.pop(field, None)
            sources.pop(field, None)
        else:
            parameters[field] = value
            sources[field] = 'policy_file'
    parameters['field_sources'] = sources
    return parameters, diff


def adjust(conn, changes: dict, *, expected_id, request_id, activated_by='web:owner'):
    """Register the active parameters with owner edits applied and activate them; None in changes drops an optional field."""
    from a_share_research.policy.v0 import risk_policy
    request_id = _text(request_id, 'request_id')
    if type(expected_id) is not int or expected_id < 0:
        raise PolicyError('expected_id 须为当前指针编号，首次为 0', 422)
    unknown = changes.keys() - ADJUSTABLE.keys()
    if unknown:
        raise PolicyError(f'不可在此调整：{sorted(unknown)}', 422)
    required = {'max_position_risk_pct', 'max_portfolio_risk_pct'} | risk_policy.DECISION_FIELDS
    for field, value in changes.items():
        if field in required and value is None:
            raise PolicyError(f'{ADJUSTABLE[field]}须填写', 422)
    with db.transaction(conn):
        # The form carries one request_id per render: a resubmission returns the activation it already made.
        if (saved := _saved_activation(conn, activated_by, request_id)) is not None:
            return saved, []
        activation, manifest = _active_policy(conn)
        if activation['id'] != expected_id:
            raise PolicyError('生效指针已变化，请重新读取后决定')
        parameters, diff = _apply_adjust(manifest['parameters'], changes)
        if not diff:
            return activation, []
        stamp = db.now()
        parameters |= dict(confirmed_at=stamp, confirmation_ref=f'{activated_by} {request_id}')
        try:
            target = _register_in_tx(conn, parameters)
        except ValueError as exc:
            raise PolicyError(f'参数无效：{exc}', 422) from None
        reason = '所有者在 Web 调整：' + '；'.join(diff)
        return _activate_in_tx(conn, target['identity'], expected_id=expected_id, request_id=request_id,
                               reason=reason, activated_by=activated_by, stamp=stamp), diff

def load_guides(directory: Path | None = None) -> dict[str, str]:
    """Load policy guides directly from disk while rejecting symlinks and path traversal."""
    base = identity.ROOT / identity.GUIDE if directory is None else directory
    if not base.exists() or base.is_symlink() or not base.is_dir():
        raise PolicyError('无法读取政策指南目录', 503)
    resolved_base = base.resolve()
    guides: dict[str, str] = {}

    def unreadable(error):
        raise error

    try:
        for current_dir, dirs, names in base.walk(on_error=unreadable):
            dirs[:] = [d for d in dirs if d != '__pycache__' and not d.startswith('.')]
            for d in dirs:
                if (current_dir / d).is_symlink():
                    raise PolicyError('政策指南不能包含符号链接', 503)
            for item in names:
                if item.startswith('.') or item.endswith(('.pyc', '.pyo')):
                    continue
                path = current_dir / item
                if path.is_symlink():
                    raise PolicyError('政策指南不能包含符号链接', 503)
                if path.suffix not in ('.md', '.json'):
                    continue
                for component in (path, *path.parents):
                    if component.is_symlink():
                        raise PolicyError('政策指南不能包含符号链接', 503)
                    if component == base:
                        break
                if not path.resolve().is_relative_to(resolved_base):
                    raise PolicyError('政策指南路径越界', 503)
                relative = identity._path(path.relative_to(base).as_posix())
                guides[relative] = path.read_text(encoding='utf-8')
    except PolicyError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise PolicyError('无法读取政策指南', 503) from exc
    if not guides:
        raise PolicyError('政策指南缺失', 503)
    return guides


def guide(conn, principal, name):
    """Load policy guides from the container guide directory for the active policy."""
    state = _state(conn,principal)
    if state['manifest'] is None:
        raise PolicyError('尚未启用政策；不能读取政策指南',404)
    manifest = state['manifest']
    guides = load_guides()
    commit = os.environ.get('GIT_COMMIT') or None
    if name is None:
        return dict(identity=manifest['identity'], code_commit=commit, paths=sorted(guides))
    try:
        identity._path(name)
    except identity.IdentityError:
        raise PolicyError('该政策没有此指南，请先发现可用路径',404) from None
    if name not in guides:
        raise PolicyError('该政策没有此指南，请先发现可用路径',404)
    return dict(identity=manifest['identity'], code_commit=commit, path=name, content=guides[name])


def _capture_mode(context, activation_id, bundle):
    if not isinstance(context, dict) or type(context.get('schema_version')) is not int:
        raise PolicyError('未知采集来源版本')
    version = context['schema_version']
    request = dict(action='policy.monitor', expected_activation_id=activation_id)
    mode = 'service_monitor_capture'
    if version == 3:
        from a_share_research.policy.stop_alert import validate_state
        previous = validate_state(bundle.get('previous_state'))
        request = dict(action='policy.stop_alert', expected_activation_id=activation_id, previous_state=previous)
        mode = 'service_stop_alert_capture'
    elif version == 4:
        request = dict(action='policy.daily_brief', expected_activation_id=activation_id)
        mode = 'service_daily_brief_capture'
    elif version == 5:
        from a_share_research.policy.benchmark import _end
        request = dict(action='policy.benchmark', expected_activation_id=activation_id, end=_end(bundle.get('end')))
        mode = 'service_benchmark_capture'
    elif version == 8:
        request = dict(action='policy.holdings_check', expected_activation_id=activation_id)
        mode = 'service_holdings_check_capture'
    elif version in (6, 7):
        from a_share_research.policy.derived import Reference, validate_position_proposal, validate_scenario_proposal
        if version == 6:
            validate_proposal = validate_position_proposal
            action, mode = 'policy.position_size', 'derived_position_size'
        else:
            validate_proposal = validate_scenario_proposal
            action, mode = 'policy.portfolio_scenario', 'derived_portfolio_scenario'
        ref = Reference.model_validate(bundle.get('monitor_evaluation'))
        request = dict(action=action, expected_activation_id=activation_id,
                       monitor_evaluation_id=ref.id, proposal=validate_proposal(bundle.get('proposal')))
        if set(context) - {'code_commit'} != {'schema_version', 'request', 'source', 'derived_at'}:
            raise PolicyError('派生评估来源字段不一致')
        stamp = datetime.fromisoformat(context['derived_at'])
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise PolicyError('派生评估时间须带时区')
    elif version not in (1, 2):
        raise PolicyError('未知采集来源版本')
    if 'code_commit' in context and context['code_commit'] is not None:
        _text(context['code_commit'], 'code_commit')
    if context.get('request') != request:
        raise PolicyError('采集来源或生效指针不一致')
    source = context.get('source', {})
    if not isinstance(source, dict):
        raise PolicyError('采集来源须为对象')
    if version == 1 or version in (3, 4, 5, 6, 7, 8) and source.get('mode') == 'mirror':
        if source.get('mode') != 'mirror':
            raise PolicyError('旧采集来源须为镜像')
    else:
        from a_share_research.policy.account_input import validate_source
        validate_source(source)
    return mode


def _evaluation_columns(conn, alias: str = 'e') -> str:
    cols = {r[1] for r in conn.execute('PRAGMA table_info(policy_evaluations)')}
    prefix = f'{alias}.' if alias else ''
    capture = f'{prefix}capture_context' if 'capture_context' in cols else 'NULL AS capture_context'
    return (f'{prefix}id, {prefix}identity, {prefix}activation_id, {prefix}created_at, '
            f'{prefix}created_by, {prefix}request_id, {prefix}input, {prefix}result, {capture}')


def _capture_fields(raw, activation_id, bundle):
    try:
        context = json.loads(raw)
        mode = _capture_mode(context, activation_id, bundle)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise PolicyError('政策采集来源或请求记录损坏') from None
    return dict(mode=mode, capture_context=context)


def _evaluation(row):
    if not isinstance(row, dict):
        if hasattr(row, 'keys'):
            row = {k: row[k] for k in row.keys()}
        else:
            id_, ident, act_id, created_at, created_by, req_id, inp, res, *rest = row
            row = dict(id=id_, identity=ident, activation_id=act_id, created_at=created_at,
                       created_by=created_by, request_id=req_id, input=inp, result=res,
                       capture_context=rest[0] if rest else None)
    result = dict(id=row['id'], identity=row['identity'], activation_id=row['activation_id'],
                  created_at=row['created_at'], created_by=row['created_by'],
                  request_id=row['request_id'], mode='supplied_input_replay',
                  input=json.loads(row['input']), result=json.loads(row['result']))
    if row.get('capture_context') is not None:
        result.update(_capture_fields(row['capture_context'], row['activation_id'], result['input']))
    return result


def evaluation(conn, principal, evaluation_id):
    _authorize(conn,principal)
    cols = _evaluation_columns(conn, alias='')
    row = conn.execute(f'SELECT {cols} FROM policy_evaluations WHERE id=?',(evaluation_id,)).fetchone()
    if row is None:
        raise PolicyError('评估记录不存在',404)
    saved = _evaluation(row)
    if saved['mode'] in ('derived_position_size', 'derived_portfolio_scenario'):
        from a_share_research.policy.derived import verify_parent
        try:
            verify_parent(conn, saved)
        except PolicyError:
            raise
        except (ValueError, KeyError, TypeError):
            raise PolicyError('派生评估关联记录损坏') from None
    return saved


def inspect(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='policy_versions'").fetchone():
        return []
    problems = []
    activation = _current(conn)
    # Pre-v19 raw pointers have no registered manifest.
    if activation and activation['request_id'] is not None:
        try:
            manifest = _version(conn, activation['identity'])
            if manifest['schema_version'] not in (1, 2):
                identity.verify(manifest)
            previous = conn.execute('SELECT MAX(id) FROM policy_activations WHERE id<?',
                                    (activation['id'],)).fetchone()[0] or 0
            if manifest['policy'] != activation['policy'] or previous != activation['expected_id']:
                raise PolicyError('政策切换身份或前序不一致')
        except (PolicyError, ValueError) as exc:
            problems.append(f"政策切换 {activation['id']}：{exc}")
    eval_cols = _evaluation_columns(conn, alias='e')
    for *row, manifest_json in conn.execute(f'SELECT {eval_cols}, v.manifest FROM policy_evaluations e '
                                            'LEFT JOIN policy_versions v ON v.identity=e.identity'):
        eval_id, eval_identity, act_id, _, _, _, input_raw, result_raw, capture_raw = row
        try:
            bundle = json.loads(input_raw)
            json.loads(result_raw)
            if capture_raw is not None:
                context = json.loads(capture_raw)
                _capture_mode(context, act_id, bundle)
                if context.get('schema_version') in (6, 7):
                    from a_share_research.policy.derived import verify_parent
                    verify_parent(conn, _evaluation(row))
            if manifest_json is None or bundle.get('risk_policy') != json.loads(manifest_json)['parameters']:
                raise PolicyError('评估参数与政策身份不同')
            if act_id is not None:
                act_row = conn.execute('SELECT identity FROM policy_activations WHERE id=?',(act_id,)).fetchone()
                if not act_row or act_row[0] != eval_identity:
                    raise PolicyError('评估关联的生效身份不同')
        except (ValueError,TypeError,KeyError) as exc:
            problems.append(f'政策评估 {eval_id}：{exc}')
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action',required=True)
    actions.add_parser('current')
    prepare = actions.add_parser('register')
    prepare.add_argument('--parameters',type=Path,required=True,help='有效 risk_policy JSON（已解析的实际参数），私有文件')
    switch = actions.add_parser('activate')
    switch.add_argument('identity')
    switch.add_argument('--expected-id',type=int,required=True)
    switch.add_argument('--request-id',required=True)
    switch.add_argument('--reason',required=True)
    args = parser.parse_args()
    path = Path(os.environ.get('DATA_DIR',str(db.DATA))).absolute()/'app.db'
    try:
        with closing(db.open(path, read_only=(args.action == 'current'))) as conn:
            if args.action == 'register':
                from a_share_research.policy.v0 import paths, risk_policy
                parameters = risk_policy.loads_json(paths.read_private_config(args.parameters,label='policy parameters'))
                manifest = register(conn, parameters)
                result = {k:manifest[k] for k in ('identity', 'policy')}
            elif args.action == 'activate':
                result = activate(conn, args.identity, expected_id=args.expected_id, request_id=args.request_id, reason=args.reason)
            else:
                with db.transaction(conn, immediate=False):
                    result = _current_summary(_read_state(conn))
        sys.stdout.write(gate.canonical(result) + '\n')
    except (ValueError,sqlite3.Error,OSError,RuntimeError) as exc:
        parser.exit(1,f'{type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    main()
