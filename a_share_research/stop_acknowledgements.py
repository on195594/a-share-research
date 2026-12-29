"""Append-only owner acknowledgements for first-tier price stops.

Only display and alert delivery consult this module. Policy computation, saved evaluations,
risk totals, capital review items, closing auto-research and ledger watermarks never do.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import sqlite3
from typing import Any

from a_share_research import db, research_queries
from a_share_research.account.reconciliation import money
from a_share_research.core import stock_codes
from a_share_research.policy import account_view, models, monitor_engine, registry as policies

MAX_REASON = 300
MAX_REVIEW_DAYS = 30


def _today() -> date:
    return datetime.fromisoformat(db.now()).astimezone(db.SHANGHAI).date()


def _row_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    return {
        'id': row['id'],
        'account_id': row['account_id'],
        'cycle_id': row['cycle_id'],
        'code': row['code'],
        'status': row['status'],
        'stop_price': row['stop_price'],
        'reason': row['reason'],
        'review_on': row['review_on'],
        'recheck_price': row['recheck_price'],
        'created_at': row['created_at'],
    }


def _parse_money(value: Any, label: str) -> Decimal:
    try:
        parsed = money(value)
    except ValueError as exc:
        raise research_queries.RequestError(f'{label}须为有效数字', 422) from exc
    if parsed <= 0:
        raise research_queries.RequestError(f'{label}须大于 0', 422)
    return parsed


def evaluate_record(
    record: Mapping[str, Any] | None,
    *,
    cycle_id: str,
    stop_price: Decimal | None,
    current_price: Decimal | None,
    today: date,
    has_stop_2: bool,
) -> tuple[bool, str | None]:
    """Single source of truth for whether a first-tier stop acknowledgement currently suppresses alerts."""
    if record is None:
        return False, None
    if record['status'] == 'withdrawn':
        return False, '已撤销'
    if record['cycle_id'] != cycle_id:
        return False, '持仓周期已变更'
    if has_stop_2:
        return False, '已触发第二档止损，恢复报警'
    if stop_price is None or money(record['stop_price']) != stop_price:
        return False, '止损线已变更，恢复报警'
    review_on = date.fromisoformat(record['review_on'])
    if today >= review_on:
        return False, f"已到复核日 {record['review_on']}，恢复报警"
    if record['recheck_price'] is not None:
        recheck = money(record['recheck_price'])
        if current_price is None or current_price <= recheck:
            return False, f"现价已触及重检价 {record['recheck_price']}，恢复报警"
    return True, None


def is_active(
    record: Mapping[str, Any] | None,
    *,
    cycle_id: str,
    stop_price: Decimal | None,
    current_price: Decimal | None,
    today: date,
    has_stop_2: bool,
) -> bool:
    return evaluate_record(
        record,
        cycle_id=cycle_id,
        stop_price=stop_price,
        current_price=current_price,
        today=today,
        has_stop_2=has_stop_2,
    )[0]


def latest_by_cycle(conn: sqlite3.Connection, account_id: str, cycle_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    ids = list(dict.fromkeys(cycle_ids))
    if not ids:
        return {}
    rows = conn.execute(
        'SELECT id, account_id, cycle_id, code, status, stop_price, reason, review_on, recheck_price, created_at '
        'FROM stop_acknowledgements WHERE id IN ('
        '  SELECT max(id) FROM stop_acknowledgements WHERE account_id=? AND cycle_id IN '
        '  (SELECT value FROM json_each(?)) GROUP BY cycle_id)',
        (account_id, json.dumps(ids)),
    ).fetchall()
    return {row['cycle_id']: _row_dict(row) for row in rows}


def latest_for_code(conn: sqlite3.Connection, account_id: str, code: str) -> dict[str, Any] | None:
    row = conn.execute(
        'SELECT id, account_id, cycle_id, code, status, stop_price, reason, review_on, recheck_price, created_at '
        'FROM stop_acknowledgements WHERE account_id=? AND code=? ORDER BY id DESC LIMIT 1',
        (account_id, code),
    ).fetchone()
    return _row_dict(row) if row is not None else None


def _active_from_snapshot(
    conn: sqlite3.Connection,
    account_id: str,
    snapshot: models.MonitorSnapshot,
    *,
    today: date | None = None,
) -> dict[str, dict[str, Any]]:
    day = today or _today()
    stop_1 = {e.code for e in snapshot.escalations if e.reason_code == 'price_stop_1'}
    stop_2 = {e.code for e in snapshot.escalations if e.reason_code == 'price_stop_2'}
    if not stop_1:
        return {}
    holdings = [h for h in snapshot.holdings if h.code in stop_1]
    latest = latest_by_cycle(conn, account_id, (h.cycle_id for h in holdings))
    active: dict[str, dict[str, Any]] = {}
    for holding in holdings:
        record = latest.get(holding.cycle_id)
        if is_active(
            record,
            cycle_id=holding.cycle_id,
            stop_price=holding.stop_loss_15,
            current_price=holding.quote.price,
            today=day,
            has_stop_2=holding.code in stop_2,
        ):
            assert record is not None
            active[holding.code] = record
    return active


def active_for_snapshot(
    conn: sqlite3.Connection,
    account_id: str | None,
    snapshot: models.MonitorSnapshot | None,
    *,
    today: date | None = None,
) -> dict[str, dict[str, Any]]:
    if not account_id or snapshot is None:
        return {}
    return _active_from_snapshot(conn, account_id, snapshot, today=today)


def format_watch_line(ack: Mapping[str, Any]) -> str:
    extra = f"，重检价 {ack['recheck_price']}" if ack.get('recheck_price') is not None else ''
    return f"第一档止损已登记观察（止损线 {ack['stop_price']}，理由：{ack['reason']}，复核日 {ack['review_on']}{extra}）"


def apply_to_attention_groups(
    groups: dict[str, Any],
    active_acks: Mapping[str, Mapping[str, Any]],
    names: Mapping[str, str],
) -> dict[str, Any]:
    """Move actively acknowledged price_stop_1 items from urgent to watch, preserving all other signals."""
    if not active_acks:
        return groups
    urgent = []
    for _who, text, signals in groups['urgent']:
        kept = [s for s in signals if not (s.reason_code == 'price_stop_1' and s.code in active_acks)]
        if not kept:
            continue
        codes = list(dict.fromkeys(s.code for s in kept if s.code))
        who = '、'.join(names.get(c, c) for c in codes)
        urgent.append((who, text, kept))
    watch = list(groups['watch'])
    for code, ack in active_acks.items():
        watch.append((names.get(code, code), format_watch_line(ack)))
    return groups | {'urgent': urgent, 'watch': watch}


def clear_stale_stop_state(
    conn: sqlite3.Connection,
    account_id: str | None,
    previous_state: dict[str, Any],
    previous_finished_at: str | None,
) -> dict[str, Any]:
    """Drop cached stop1 level when a newer acknowledgement or withdrawal exists after the last alert run."""
    if not account_id or not previous_state or not previous_finished_at:
        return previous_state
    changed = {
        row[0] for row in conn.execute(
            'SELECT DISTINCT code FROM stop_acknowledgements WHERE account_id=? AND created_at>=?',
            (account_id, previous_finished_at),
        )
    }
    if not changed:
        return previous_state
    updated = dict(previous_state)
    for key in ('levels', 'last'):
        bucket = updated.get(key)
        if isinstance(bucket, dict):
            updated[key] = {code: lvl for code, lvl in bucket.items() if not (code in changed and lvl == 'stop1')}
    return updated


def filter_stop_alert(
    conn: sqlite3.Connection,
    account_id: str | None,
    captured_input: Mapping[str, Any],
    evaluated: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Suppress active first-tier alerts from stop_alert delivery and saved state while keeping stop2 intact."""
    text = evaluated.get('text') or ''
    state = dict(evaluated.get('state') or {})
    if not account_id:
        return text, state
    alerts = list(evaluated.get('alerts') or ())
    if not alerts and not any(v == 'stop1' for bucket in ('levels', 'last') for v in (state.get(bucket) or {}).values()):
        return text, state
    capture = monitor_engine.Capture.model_validate(captured_input)
    today = capture.now.astimezone(db.SHANGHAI).date()
    stocks = monitor_engine._stock_cycles(capture.cycles)
    latest = latest_by_cycle(conn, account_id, (f.cycle.cycle_id for f in stocks))
    suppressed: set[str] = set()
    for facts in stocks:
        code = facts.cycle.code
        record = latest.get(facts.cycle.cycle_id)
        if record is None:
            continue
        basis = monitor_engine.cycle_risk_basis(facts)
        quote = capture.quotes.get(code)
        price = quote.price if quote is not None else None
        has_stop_2 = monitor_engine._stop_breached(price, basis.stop_loss_20)
        if is_active(
            record,
            cycle_id=facts.cycle.cycle_id,
            stop_price=basis.stop_loss_15,
            current_price=price,
            today=today,
            has_stop_2=has_stop_2,
        ):
            suppressed.add(code)
    if not suppressed:
        return text, state
    for key in ('levels', 'last'):
        bucket = state.get(key)
        if isinstance(bucket, dict):
            state[key] = {code: lvl for code, lvl in bucket.items() if not (code in suppressed and lvl == 'stop1')}
    if not alerts or not text:
        return '', state
    lines = text.splitlines()
    # evaluate_stop_alert appends one trailing advisory line whenever alerts is non-empty.
    if len(lines) == len(alerts) + 1:
        kept_lines = [line for alert, line in zip(alerts, lines[:-1], strict=True)
                      if not (alert['level'] == 'stop1' and alert['code'] in suppressed)]
        text = '\n'.join([*kept_lines, lines[-1]]) + '\n' if kept_lines else ''
    return text, state


def company_state(
    conn: sqlite3.Connection,
    account_id: str | None,
    code: str,
    holding: Mapping[str, Any] | None,
    saved_monitor: policies.Evaluation | None,
    *,
    monitor_current: bool,
    today: date | None = None,
) -> dict[str, Any] | None:
    """Read-only state for the company page: latest record, active status, and whether new ack is allowed."""
    if not account_id or holding is None:
        return None
    day = today or _today()
    cycle_id = holding['cycle_id']
    record = latest_by_cycle(conn, account_id, (cycle_id,)).get(cycle_id)
    snapshot = saved_monitor.snapshot if (saved_monitor is not None and monitor_current) else None
    stop_price: Decimal | None = None
    current_price: Decimal | None = None
    has_stop_1 = has_stop_2 = False
    if snapshot is not None:
        row = next((h for h in snapshot.holdings if h.cycle_id == cycle_id), None)
        if row is not None:
            stop_price = row.stop_loss_15
            current_price = row.quote.price
        has_stop_1 = any(e.code == code and e.reason_code == 'price_stop_1' for e in snapshot.escalations)
        has_stop_2 = any(e.code == code and e.reason_code == 'price_stop_2' for e in snapshot.escalations)
    active, inactive_reason = evaluate_record(
        record,
        cycle_id=cycle_id,
        stop_price=stop_price,
        current_price=current_price,
        today=day,
        has_stop_2=has_stop_2,
    )
    return {
        'record': record,
        'active': active,
        'inactive_reason': inactive_reason,
        'can_acknowledge': bool(monitor_current and has_stop_1 and not has_stop_2 and stop_price is not None),
        'stop_price': str(stop_price) if stop_price is not None else None,
        'current_price': str(current_price) if current_price is not None else None,
        'default_review_on': (day + timedelta(days=7)).isoformat(),
        'max_review_on': (day + timedelta(days=MAX_REVIEW_DAYS)).isoformat(),
        'min_review_on': (day + timedelta(days=1)).isoformat(),
        'max_reason': MAX_REASON,
    }


def _check_account(conn: sqlite3.Connection, account_id: str | None) -> str:
    bound = account_view.bound_account_id(conn)
    if account_id is not None and account_id != bound:
        raise policies.PolicyError('account_id 与当前绑定账户不一致，请核对账户或省略此字段', 409)
    return bound


def acknowledge(
    conn: sqlite3.Connection,
    principal,
    *,
    code: str,
    reason: str,
    review_on: str | date,
    recheck_price: Decimal | str | None = None,
    account_id: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    policies.authorize(conn, principal)
    bound = _check_account(conn, account_id)
    try:
        key = stock_codes.normalize_key(code)
    except ValueError as exc:
        raise research_queries.RequestError(str(exc), 422) from exc
    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise research_queries.RequestError('请填写登记理由', 422)
    if len(clean_reason) > MAX_REASON:
        raise research_queries.RequestError(f'登记理由不能超过 {MAX_REASON} 字', 422)
    day = today or _today()
    try:
        review_date = review_on if isinstance(review_on, date) else date.fromisoformat(str(review_on))
    except ValueError as exc:
        raise research_queries.RequestError('复核日须为 YYYY-MM-DD 格式', 422) from exc
    if review_date <= day:
        raise research_queries.RequestError('复核日须晚于今天', 422)
    if review_date > day + timedelta(days=MAX_REVIEW_DAYS):
        raise research_queries.RequestError(f'复核日不能超过今天起 {MAX_REVIEW_DAYS} 个自然日', 422)
    with db.transaction(conn):
        policies.authorize(conn, principal)
        bound = _check_account(conn, account_id)
        current = account_view.current_monitor(conn)
        if current is None or current.snapshot is None:
            raise research_queries.RequestError('当前没有已保存且适用的监控评估，请先运行 policy_monitor', 409)
        snapshot = current.snapshot
        has_stop_2 = any(e.code == key and e.reason_code == 'price_stop_2' for e in snapshot.escalations)
        if has_stop_2:
            raise research_queries.RequestError('该持仓已触发第二档止损，不能登记第一档观察', 409)
        has_stop_1 = any(e.code == key and e.reason_code == 'price_stop_1' for e in snapshot.escalations)
        if not has_stop_1:
            raise research_queries.RequestError('当前适用的监控评估中该持仓未触发第一档止损', 409)
        holding = next((h for h in snapshot.holdings if h.code == key), None)
        if holding is None or holding.stop_loss_15 is None:
            raise research_queries.RequestError('当前监控评估缺少该持仓的第一档止损线', 409)
        stop_text = str(holding.stop_loss_15)
        recheck_text: str | None = None
        if recheck_price is not None and str(recheck_price).strip() != '':
            parsed_recheck = _parse_money(recheck_price, '重检价')
            current_price = holding.quote.price
            if current_price is None or parsed_recheck >= current_price:
                raise research_queries.RequestError('重检价须低于当前现价', 422)
            recheck_text = str(parsed_recheck)
        latest = latest_by_cycle(conn, bound, (holding.cycle_id,)).get(holding.cycle_id)
        if (latest is not None and latest['status'] == 'acknowledged'
                and latest['stop_price'] == stop_text
                and latest['reason'] == clean_reason
                and latest['review_on'] == review_date.isoformat()
                and latest['recheck_price'] == recheck_text):
            return latest
        row = conn.execute(
            'INSERT INTO stop_acknowledgements '
            '(account_id, cycle_id, code, status, stop_price, reason, review_on, recheck_price, created_by, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
            'RETURNING id, account_id, cycle_id, code, status, stop_price, reason, review_on, recheck_price, created_at',
            (bound, holding.cycle_id, key, 'acknowledged', stop_text, clean_reason,
             review_date.isoformat(), recheck_text, principal.key_id, db.now()),
        ).fetchone()
        return _row_dict(row)


def withdraw(
    conn: sqlite3.Connection,
    principal,
    *,
    code: str,
    reason: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    policies.authorize(conn, principal)
    bound = _check_account(conn, account_id)
    try:
        key = stock_codes.normalize_key(code)
    except ValueError as exc:
        raise research_queries.RequestError(str(exc), 422) from exc
    clean_reason = (reason or '').strip() or None
    if clean_reason is not None and len(clean_reason) > MAX_REASON:
        raise research_queries.RequestError(f'撤销备注不能超过 {MAX_REASON} 字', 422)
    with db.transaction(conn):
        policies.authorize(conn, principal)
        bound = _check_account(conn, account_id)
        latest = None
        row = conn.execute('SELECT cost_projection FROM account_books WHERE account_id=?', (bound,)).fetchone()
        if row is not None and row['cost_projection']:
            open_cycle = next(
                (c['cycle_id'] for c in json.loads(row['cost_projection'])['cycles']
                 if c['code'] == key and c['exit_date'] is None),
                None,
            )
            if open_cycle is not None:
                latest = latest_by_cycle(conn, bound, (open_cycle,)).get(open_cycle)
        if latest is None:
            latest = latest_for_code(conn, bound, key)
        if latest is None:
            raise research_queries.RequestError('该持仓没有第一档止损登记记录', 404)
        if latest['status'] == 'withdrawn':
            return latest
        row = conn.execute(
            'INSERT INTO stop_acknowledgements '
            '(account_id, cycle_id, code, status, stop_price, reason, review_on, recheck_price, created_by, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?) '
            'RETURNING id, account_id, cycle_id, code, status, stop_price, reason, review_on, recheck_price, created_at',
            (bound, latest['cycle_id'], key, 'withdrawn', latest['stop_price'], clean_reason,
             principal.key_id, db.now()),
        ).fetchone()
        return _row_dict(row)
