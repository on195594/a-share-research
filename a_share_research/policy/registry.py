"""Immutable policy identities, local activation and saved evaluation receipts."""
import argparse
import hashlib
import os
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from a_share_research import api_keys, db, gate
from a_share_research.policy import identity, models, risk
from a_share_research.policy.state import PolicyError, active_policy, read_activation, read_state, read_version


ROOT = Path(__file__).resolve().parents[2]


def read_private_config(path: Path, *, label: str = "runtime config") -> str:
    """Read an owner-only regular configuration file without creating it."""
    if not path.is_file():
        raise RuntimeError(f"{label} is not a regular file: {path}")
    with path.open(encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"{label} is not a regular file: {path}")
        if info.st_uid != os.getuid() or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise RuntimeError(f"{label} must be user-owned and mode 0600: {path}")
        return stream.read()


def authorize(conn, principal):
    if not api_keys.is_active(conn, principal.key_id):
        raise PolicyError('此凭据不能读取政策与账户评估', 403)


def _text(value, name, limit=128):
    if not isinstance(value,str) or not value.strip() or len(value)>limit or not value.isprintable():
        raise PolicyError(f'{name} 须为非空文本且不超过 {limit} 字符',422)
    return value


def _register_in_tx(conn, parameters: dict):
    risk.validate_parameters(parameters)
    installed_document_hashes()
    manifest = identity.build(parameters)
    conn.execute('INSERT OR IGNORE INTO policy_versions VALUES (?,?,?,?,?)',
                 (manifest['identity'], manifest['policy'], db.now(), 0, gate.canonical(manifest)))
    if read_version(conn, manifest['identity']) != manifest:
        raise PolicyError('政策身份已存在但内容不同')
    return manifest


def register(conn, parameters: dict):
    """Prepare the installed policy locally without switching the active pointer."""
    with db.transaction(conn):
        return _register_in_tx(conn, parameters)


def _state(conn, principal):
    """No implicit v0 fallback: a missing or legacy pointer stays visible as a gap."""
    with db.transaction(conn,immediate=False):
        authorize(conn,principal)
        return read_state(conn)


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
    manifest = read_version(conn, selected)
    if not identity.installed(manifest):
        raise PolicyError('政策身份版本与当前运行版本不一致，须先登记当前版本的政策身份')
    installed_document_hashes()
    parameters = manifest['parameters']
    risk.validate_parameters(parameters)
    if parameters['source'] == 'not_applied_account_scope_required':
        raise PolicyError('尚未确认账户作用域的参数只能作历史重放，不能启用')
    stamp = db.now() if stamp is None else stamp
    if risk.policy_window_status(parameters, datetime.fromisoformat(stamp)) is not None:
        raise PolicyError('政策参数在切换时尚未生效、未确认或已经到期')
    old = read_activation(conn)
    if (old['id'] if old else 0) != expected_id:
        raise PolicyError('生效指针已变化，请重新读取后决定')
    conn.execute('INSERT INTO policy_activations (policy,activated_at,activated_by,identity,request_id,expected_id,reason)'
                 ' VALUES (?,?,?,?,?,?,?)',
                 (manifest['policy'], stamp, activated_by, selected, request_id, expected_id, reason))
    return read_activation(conn)


def _check_expected_id(expected_id):
    if type(expected_id) is not int or expected_id < 0:
        raise PolicyError('expected_id 须为当前指针编号，首次为 0', 422)


def activate(conn, selected, *, expected_id, request_id, reason, activated_by='local:deploy'):
    """Append a compare-and-swap pointer locally."""
    with db.transaction(conn):
        request_id = _text(request_id, 'request_id')
        reason = _text(reason, 'reason', 1000)
        _check_expected_id(expected_id)
        if (saved := _saved_activation(conn, activated_by, request_id)) is not None:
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
                    value = risk.untradable_boards(value)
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


def adjust(conn, changes: dict, *, expected_id, request_id):
    """Register the active parameters with owner edits applied and activate them; None in changes drops an optional field."""
    request_id = _text(request_id, 'request_id')
    _check_expected_id(expected_id)
    unknown = changes.keys() - ADJUSTABLE.keys()
    if unknown:
        raise PolicyError(f'不可在此调整：{sorted(unknown)}', 422)
    required = {'max_position_risk_pct', 'max_portfolio_risk_pct'} | risk.DECISION_FIELDS
    for field, value in changes.items():
        if field in required and value is None:
            raise PolicyError(f'{ADJUSTABLE[field]}须填写', 422)
    with db.transaction(conn):
        # The form carries one request_id per render: a resubmission returns the activation it already made.
        if (saved := _saved_activation(conn, 'web:owner', request_id)) is not None:
            return saved, []
        activation, manifest = active_policy(conn)
        if activation['id'] != expected_id:
            raise PolicyError('生效指针已变化，请重新读取后决定')
        parameters, diff = _apply_adjust(manifest['parameters'], changes)
        if not diff:
            return activation, []
        stamp = db.now()
        parameters |= dict(confirmed_at=stamp, confirmation_ref=f'web:owner {request_id}')
        try:
            target = _register_in_tx(conn, parameters)
        except ValueError as exc:
            raise PolicyError(f'参数无效：{exc}', 422) from None
        reason = '所有者在 Web 调整：' + '；'.join(diff)
        return _activate_in_tx(conn, target['identity'], expected_id=expected_id, request_id=request_id,
                               reason=reason, activated_by='web:owner', stamp=stamp), diff


def load_guides() -> dict[str, str]:
    """Load policy guides directly from disk, so the installed files are the only source."""
    base = ROOT / identity.GUIDE
    try:
        guides = {path.relative_to(base).as_posix(): path.read_text(encoding='utf-8')
                  for path in sorted(base.rglob('*')) if path.suffix in ('.md', '.json')}
    except (OSError, UnicodeError) as exc:
        raise PolicyError('无法读取政策指南', 503) from exc
    if not guides:
        raise PolicyError('政策指南缺失', 503)
    return guides


def installed_document_hashes() -> dict[str, str]:
    """Fingerprint the installed rules independently of the registered parameter identity."""
    try:
        docs = {identity.RULES: (ROOT / identity.RULES).read_text(encoding='utf-8')}
    except (OSError, UnicodeError) as exc:
        raise PolicyError('无法读取已安装的政策规则', 503) from exc
    docs.update({identity.GUIDE + name: body for name, body in load_guides().items()})
    return {name: hashlib.sha256(content.encode('utf-8')).hexdigest() for name, content in docs.items()}


def guide(conn, principal, name):
    """Load policy guides from the container guide directory for the active policy."""
    state = _state(conn,principal)
    if not state['installed']:
        raise PolicyError('尚未启用当前版本政策；不能读取政策指南',404)
    manifest = state['manifest']
    guides = load_guides()
    commit = os.environ.get('GIT_COMMIT') or None
    if name is None:
        return dict(identity=manifest['identity'], code_commit=commit, paths=sorted(guides))
    try:
        content = guides[name]
    except KeyError:
        raise PolicyError('该政策没有此指南，请先发现可用路径', 404) from None
    return dict(identity=manifest['identity'], code_commit=commit, path=name, content=content)


class Evaluation(dict):
    """Preserve the stored JSON verbatim; reuse its checked model within this read."""
    snapshot: models.MonitorSnapshot | None = None

    @property
    def blind_report_ids(self) -> dict[str, int] | None:
        """The full input, not just the valid candidates retained in the monitor's output."""
        research = self['input'].get('research_result')
        if not research or research['status'] != 'ok':
            return None
        return {card['code']: card['report_id'] for card in research['cards']}

    @property
    def monitoring(self) -> dict:
        """The stored account snapshot; a daily brief keeps it beside its text and dividend check."""
        brief = self['capture_context']['request']['action'] == 'policy.daily_brief'
        return self['result']['snapshot'] if brief else self['result']


def _evaluation(row):
    try:
        result = Evaluation(row)
        for field in ('input', 'result', 'capture_context'):
            result[field] = gate.loads_strict(result[field])
            if not isinstance(result[field], dict):
                raise ValueError('评估记录须为 JSON 对象')
        action = result['capture_context']['request']['action']
        result['mode'] = result['capture_context']['mode']
        if action in ('policy.monitor', 'policy.daily_brief'):
            result.snapshot = models.MonitorSnapshot.model_validate(result.monitoring)
        return result
    except (ValueError, KeyError, TypeError) as exc:
        raise PolicyError('评估记录或采集来源损坏') from exc


def evaluation(conn, principal, evaluation_id):
    authorize(conn, principal)
    row = conn.execute('SELECT * FROM policy_evaluations WHERE id=?', (evaluation_id,)).fetchone()
    if row is None:
        raise PolicyError('评估记录不存在', 404)
    return _evaluation(row)


def inspect(conn):
    problems = []
    activation = read_activation(conn)
    if activation:
        try:
            manifest = read_version(conn, activation['identity'])
            previous, = conn.execute('SELECT COALESCE(MAX(id),0) FROM policy_activations WHERE id<?',
                                     (activation['id'],)).fetchone()
            if (not identity.installed(manifest) or manifest['policy'] != activation['policy']
                    or previous != activation['expected_id']):
                raise PolicyError('政策切换身份或前序不一致')
            installed_document_hashes()
        except ValueError as exc:
            problems.append(f"政策切换 {activation['id']}：{exc}")
    for row in conn.execute('SELECT * FROM policy_evaluations ORDER BY id'):
        try:
            receipt = _evaluation(row)
            version = read_version(conn, receipt['identity'])
            linked = conn.execute('SELECT identity FROM policy_activations WHERE id=?',
                                  (receipt['activation_id'],)).fetchone()
            if linked is None or linked[0] != receipt['identity'] or version['parameters'] != receipt['input']['risk_policy']:
                raise PolicyError('评估关联的生效政策或参数不一致')
            if receipt['capture_context']['request']['expected_activation_id'] != receipt['activation_id']:
                raise PolicyError('评估请求与激活记录不一致')
        except (ValueError, TypeError, KeyError) as exc:
            problems.append(f"政策评估 {row['id']}：{exc}")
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
                parameters = gate.loads_strict(read_private_config(args.parameters,label='policy parameters'))
                manifest = register(conn, parameters)
                result = {k:manifest[k] for k in ('identity', 'policy')}
            elif args.action == 'activate':
                result = activate(conn, args.identity, expected_id=args.expected_id, request_id=args.request_id, reason=args.reason)
            else:
                with db.transaction(conn, immediate=False):
                    result = _current_summary(read_state(conn))
        sys.stdout.write(gate.canonical(result) + '\n')
    except (ValueError,sqlite3.Error,OSError,RuntimeError) as exc:
        parser.exit(1,f'{type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    main()
