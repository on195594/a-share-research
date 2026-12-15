"""Verified economic holdings and the revisions used by policy evaluation."""
from collections.abc import Mapping
from datetime import datetime
import json
import sqlite3
from typing import Any

from a_share_research import db
from a_share_research.account import ledger
from a_share_research.policy import registry, risk
from a_share_research.policy.domain import BENCHMARK


class _Unset:
    pass


_UNSET = _Unset()

_SAVED_MONITOR_QUERY = """
    SELECT e.* FROM policy_evaluations e JOIN account_books b
      ON e.capture_context ->> '$.source.account_id' = b.account_id
     AND e.capture_context ->> '$.source.account_scope' = b.account_scope
    WHERE b.is_bound=1 AND e.capture_context ->> '$.request.action'='policy.monitor'
"""


def bound_account_id(conn: sqlite3.Connection) -> str:
    try:
        return ledger.bound_account(conn)['account_id']
    except ledger.LedgerError as exc:
        raise registry.PolicyError(str(exc), exc.status) from exc


def account_watermarks(conn: sqlite3.Connection) -> dict | None:
    """Track ledger and analysis edits, excluding daily dividend-check progress."""
    row = conn.execute('''
        SELECT b.account_id,b.account_scope,b.version,p.version,
               (SELECT COALESCE(MAX(id),0) FROM account_observations WHERE account_id=b.account_id)
        FROM account_books b LEFT JOIN account_position_books p USING(account_id)
        WHERE b.is_bound=1
    ''').fetchone()
    if row is None:
        return None
    account, scope, version, positions_version, observed_id = row
    versions = dict(conn.execute("SELECT cycle_id, MAX(version) FROM account_analysis_history "
                                 "WHERE account_id=? AND source != 'dividend_watermark' GROUP BY cycle_id", (account,)))
    return dict(account_id=account, account_scope=scope, account_version=version,
                position_version=positions_version, last_observation_id=observed_id, analysis_versions=versions)


def _verified_codes(conn, verify_evidence):
    try:
        account = ledger.verified_bound_account(conn, verify_evidence=verify_evidence)
        return account, ledger.holding_codes(conn, account)
    except ledger.LedgerError as exc:
        raise registry.PolicyError(str(exc), exc.status) from exc


def verified_current(conn: sqlite3.Connection, *, verify_evidence: bool = True,
                     gap_code: str | None = None) -> dict:
    """Read economic positions even when an open stock cycle awaits its first policy baseline."""
    account, codes = _verified_codes(conn, verify_evidence)
    source = account_watermarks(conn)
    gaps = []
    for raw, in conn.execute('''
        SELECT c.value FROM account_position_books b,json_each(b.projection,'$.cycles') c
        WHERE b.account_id=? AND c.value ->> '$.exit_date' IS NULL AND c.value ->> '$.code' != ?
          AND (? IS NULL OR c.value ->> '$.code'=?)
          AND (SELECT h.snapshot ->> '$.policy_baseline' FROM account_analysis_history h
               WHERE h.account_id=b.account_id AND h.cycle_id=c.value ->> '$.cycle_id'
               ORDER BY version DESC LIMIT 1) IS NULL
    ''', (account, BENCHMARK, gap_code, gap_code)):
        cycle = json.loads(raw)
        gaps.append(f"{cycle['code']} 周期 {cycle['cycle_id']} 待初始化政策框架")
    return dict(codes=codes, source=source, policy_gaps=gaps)


def current_holding_codes(conn: sqlite3.Connection, *, allow_unconfigured: bool = False,
                          verify_evidence: bool = True) -> list[str]:
    if allow_unconfigured and not conn.execute('SELECT 1 FROM account_books WHERE is_bound=1').fetchone():
        return []
    _, codes = _verified_codes(conn, verify_evidence)
    return codes


def current(conn: sqlite3.Connection, principal) -> dict:
    with db.transaction(conn, immediate=False):
        registry._authorize(conn, principal)
        return verified_current(conn)


def effective_policy(
    conn: sqlite3.Connection,
    *,
    expected_id: int | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve the active, installed policy activation whose confirmation and effective window hold."""
    activation, manifest = registry.active_policy(conn)
    if expected_id is not None and activation['id'] != expected_id:
        previous = conn.execute('SELECT 1 FROM policy_activations WHERE id=? AND id<?',
                                (expected_id, activation['id'])).fetchone()
        raise registry.PolicyError('生效政策已变化，请读取当前指针',
                                   code='policy_activation_changed' if previous else None)
    parameters = manifest['parameters']
    risk.validate_parameters(parameters)
    check_time = datetime.fromisoformat(db.now()) if now is None else now
    if (parameters['source'] == 'not_applied_account_scope_required'
            or risk.policy_window_status(parameters, check_time) is not None):
        raise registry.PolicyError('当前政策参数未确认或不在生效期内')
    return activation, manifest


def active_activation(conn: sqlite3.Connection, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Return the active, installed, in-window policy activation pointer, or None when unavailable/expired."""
    try:
        activation, _ = effective_policy(conn, now=now)
    except registry.PolicyError:
        return None
    return activation


def is_current_monitor(
    evaluation: Mapping[str, Any] | None,
    *,
    watermarks: Mapping[str, Any] | None,
    activation: Mapping[str, Any] | None,
) -> bool:
    """True iff a saved evaluation is a monitor capture matching current watermarks and active policy."""
    if evaluation is None or watermarks is None or activation is None:
        return False
    return (
        evaluation.get('mode') == 'service_monitor_capture'
        and evaluation['capture_context']['source'] == watermarks
        and evaluation['identity'] == activation['identity']
        and evaluation['activation_id'] == activation['id']
    )


def monitor_stale_reason(
    evaluation: Mapping[str, Any] | None,
    *,
    watermarks: Mapping[str, Any] | None,
    activation: Mapping[str, Any] | None,
) -> str | None:
    """Explain why a saved monitor receipt is not currently applicable, or None when it is current."""
    if evaluation is None or is_current_monitor(evaluation, watermarks=watermarks, activation=activation):
        return None
    reasons: list[str] = []
    source = evaluation['capture_context']['source']
    if watermarks is None:
        reasons.append('当前账本状态未核实')
    elif source != watermarks:
        if source.get('account_version') != watermarks.get('account_version'):
            reasons.append(
                f"评估基于账户版本 {source.get('account_version')}，账本已更新到版本 {watermarks.get('account_version')}"
            )
        else:
            reasons.append('账本观察或持仓分析已更新')
    if activation is None:
        reasons.append('当前尚未启用有效政策')
    elif evaluation['identity'] != activation['identity'] or evaluation['activation_id'] != activation['id']:
        reasons.append(f"评估基于政策启用编号 {evaluation['activation_id']}，当前已切换至编号 {activation['id']}")
    if evaluation.get('mode') != 'service_monitor_capture' and not reasons:
        reasons.append('记录不是标准监控评估')
    return '；'.join(reasons) if reasons else '评估已不适用于当前账本或生效政策'


def saved_monitor(conn: sqlite3.Connection, evaluation_id: int) -> registry.Evaluation | None:
    """Read a historical bound-account monitor receipt by id without requiring current applicability."""
    row = conn.execute(_SAVED_MONITOR_QUERY + ' AND e.id=?', (evaluation_id,)).fetchone()
    return registry._evaluation(row) if row is not None else None


def latest_saved_monitor(conn: sqlite3.Connection) -> registry.Evaluation | None:
    """Read the single latest bound-account monitor receipt; raises PolicyError if corrupt."""
    row = conn.execute(_SAVED_MONITOR_QUERY + ' ORDER BY e.created_at DESC, e.id DESC LIMIT 1').fetchone()
    return registry._evaluation(row) if row is not None else None


def current_monitor(
    conn: sqlite3.Connection,
    *,
    watermarks: Mapping[str, Any] | None | _Unset = _UNSET,
    activation: Mapping[str, Any] | None | _Unset = _UNSET,
) -> registry.Evaluation | None:
    """Return the latest bound-account monitor iff it matches current watermarks and active policy."""
    saved = latest_saved_monitor(conn)
    if saved is None:
        return None
    current_watermarks = account_watermarks(conn) if isinstance(watermarks, _Unset) else watermarks
    current_activation = active_activation(conn) if isinstance(activation, _Unset) else activation
    return saved if is_current_monitor(saved, watermarks=current_watermarks, activation=current_activation) else None
