"""Refresh the price basis of unfilled orders, independently of the original ruling and scoring."""
from datetime import date, datetime, time, timedelta
import json
import sqlite3

from a_share_research import capital_execution, capital_recommendations as recommendations, capital_snapshot, db
from a_share_research.policy import account_view

# Notices precede the ex-date: by 2+ days for 287 exchange funds and 4+ for 268 stock payouts (2026-12-30).
CHECK_FROM = time(8, 30)
REQUIRED_FROM = time(9, 15)  # The opening auction. Until then the previous day's check still stands.
RETRY_AFTER = timedelta(minutes=5)


def _outstanding(legs, changes, fills) -> dict[str, date]:
    return {leg['code']: date.fromisoformat(end)
            for leg, _, end, proposal in recommendations.joined_executions(legs, changes)
            if proposal.get('order') and (fills or {}).get(leg['index'], 0) < leg['executed_shares']}


def _conflict(orders, calendars) -> str | None:
    for code, end in orders.items():
        if (calendar := calendars.get(code)) and calendar.crosses(end):
            return f'{code} 已公告 {calendar.ex_date} 除权除息，原挂单有效至 {end}，整案不能照做。'
    return None


def _load(receipt: str | None, snapshot: dict) -> recommendations.OrderCalendars:
    if receipt:
        return recommendations.ORDER_CALENDARS.validate_json(receipt)
    return recommendations.ORDER_CALENDARS.validate_python(snapshot.get('order_calendars', {}))


def _checked(calendar: recommendations.OrderCalendar, now: datetime, turnover: time) -> bool:
    """Whether evidence belongs to the check day that begins at `turnover`. A future timestamp never counts."""
    day = now.date() if now.time() >= turnover else now.date() - timedelta(days=1)
    fetched = datetime.fromisoformat(calendar.fetched_at).replace(microsecond=0)  # db.now() is second precision.
    return datetime.combine(day, CHECK_FROM, now.tzinfo) <= fetched <= now


def expiry_reason(conn: sqlite3.Connection, key: int, snapshot: dict, legs, changes, fills, now: datetime) -> str | None:
    """Only a reader. A failed recheck leaves the last evidence in place, so its age alone decides."""
    orders = _outstanding(legs, changes, fills)
    if not orders:
        return None
    row = conn.execute('SELECT calendars FROM capital_order_checks WHERE recommendation_id=?', (key,)).fetchone()
    calendars = _load(row and row[0], snapshot)
    if problem := _conflict(orders, calendars):
        return problem
    for code in orders:
        calendar = calendars.get(code)
        if calendar is None:
            return f'{code} 除权除息日未核实，整案暂停，待重新核验。'
        if not _checked(calendar, now, REQUIRED_FROM):
            return f'{code} 除权除息核验已过期，整案暂停，待重新核验。'
    return None


def tick(conn: sqlite3.Connection) -> None:
    """Idle fast worker. Only revisit the surviving proposal for each close of the bound account."""
    now = datetime.fromisoformat(db.now())
    rows = conn.execute(f"""
        SELECT r.id, r.close_day, r.activation_id, a.account_id, r.snapshot,
               r.ruling -> '$.legs' AS legs, r.proposal -> '$.changes' AS changes, c.calendars
        FROM capital_recommendations r JOIN account_books a ON a.is_bound=1 AND a.account_scope=r.account_scope
        LEFT JOIN capital_order_checks c ON c.recommendation_id=r.id
        WHERE r.proposal ->> '$.decision'='change' AND {recommendations.LATEST_PER_CLOSE_DAY}
          AND NOT EXISTS (SELECT 1 FROM json_each(r.proposal, '$.changes') WHERE value ->> '$.valid_until' < ?)
          AND (c.checked_at IS NULL OR c.checked_at <= ?)
        ORDER BY r.id DESC""", (now.date().isoformat(), (now - RETRY_AFTER).isoformat())).fetchall()
    if not rows or not (activation := account_view.active_activation(conn)):
        return
    for row in rows:
        if row['activation_id'] != activation['id']:
            continue
        snapshot, legs, changes = (json.loads(row[name]) for name in ('snapshot', 'legs', 'changes'))
        changed, _, fills = capital_execution.progress(conn, row['account_id'], snapshot, legs, changes)
        if changed or not (orders := _outstanding(legs, changes, fills)):
            continue
        calendars = _load(row['calendars'], snapshot)
        if _conflict(orders, calendars):
            continue  # An announced reset invalidates this price basis even if the feed later drops it.
        due = [code for code in orders if not (known := calendars.get(code)) or not _checked(known, now, CHECK_FROM)]
        if not due:
            continue
        close_day = date.fromisoformat(row['close_day'])
        # Keep the last evidence of filled legs, which a voided fill can reopen, and of failed requests.
        for code in due:
            if fresh := capital_snapshot.order_calendar(code, close_day=close_day, as_of=now.date()):
                calendars[code] = fresh
        # No transaction spans the upstream calls. A correction has a new id and never inherits this receipt.
        conn.execute("""INSERT INTO capital_order_checks(recommendation_id,checked_at,calendars) VALUES(?,?,?)
                        ON CONFLICT(recommendation_id) DO UPDATE SET
                            checked_at=excluded.checked_at, calendars=excluded.calendars""",
                     (row['id'], now.isoformat(), recommendations.ORDER_CALENDARS.dump_json(calendars).decode()))
