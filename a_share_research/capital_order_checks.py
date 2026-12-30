"""Refresh the price basis of unfilled orders, independently of the original ruling and scoring."""
from datetime import date, datetime, timedelta
import json
import sqlite3

from a_share_research import capital_execution, capital_recommendations as recommendations, capital_snapshot, db
from a_share_research.policy import account_view

REFRESH_AFTER = timedelta(hours=1)


def _outstanding(legs, changes, fills) -> dict[str, date]:
    return {leg['code']: date.fromisoformat(end)
            for leg, _, end, proposal in recommendations.joined_executions(legs, changes)
            if proposal.get('order') and (fills or {}).get(leg['index'], 0) < leg['executed_shares']}


def _conflict(orders, calendars) -> str | None:
    for code, end in orders.items():
        if (calendar := calendars.get(code)) and calendar.crosses(end):
            return f'{code} 已公告 {calendar.ex_date} 除权除息，原挂单有效至 {end}，整案不能照做。'
    return None


def expiry_reason(conn: sqlite3.Connection, key: int, snapshot: dict, legs, changes, fills, now: datetime) -> str | None:
    """Only a reader: a failed recheck supersedes the freeze, never fall back to an older clearance."""
    orders = _outstanding(legs, changes, fills)
    if not orders:
        return None
    row = conn.execute('SELECT calendars FROM capital_order_checks WHERE recommendation_id=?', (key,)).fetchone()
    calendars = (recommendations.ORDER_CALENDARS.validate_json(row[0]) if row else
                 recommendations.ORDER_CALENDARS.validate_python(snapshot.get('order_calendars', {})))
    if problem := _conflict(orders, calendars):
        return problem
    for code in orders:
        calendar = calendars.get(code)
        if calendar is None:
            return f'{code} 除权除息日未核实，整案暂停，待重新核验。'
        # Allow one missed refresh, but neither a stopped worker nor a future timestamp can grant permission.
        fetched = datetime.fromisoformat(calendar.fetched_at).replace(microsecond=0)  # db.now() is second precision.
        if not timedelta(0) <= now - fetched < 2 * REFRESH_AFTER:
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
          AND (coalesce(c.checked_at, r.created_at) <= ?
               OR (c.recommendation_id IS NULL AND r.snapshot -> '$.order_calendars' IS NULL))
        ORDER BY r.id DESC""", (now.date().isoformat(), (now - REFRESH_AFTER).isoformat())).fetchall()
    if not rows or not (activation := account_view.active_activation(conn)):
        return
    for row in rows:
        if row['activation_id'] != activation['id']:
            continue
        snapshot, legs, changes = (json.loads(row[name]) for name in ('snapshot', 'legs', 'changes'))
        changed, _, fills = capital_execution.progress(conn, row['account_id'], snapshot, legs, changes)
        if changed or not (orders := _outstanding(legs, changes, fills)):
            continue
        calendars = recommendations.ORDER_CALENDARS.validate_json(row['calendars']) if row['calendars'] else {}
        if _conflict(orders, calendars):
            continue  # An announced reset invalidates this price basis even if the feed later drops it.
        close_day = date.fromisoformat(row['close_day'])
        # A correction to an earlier fill can reopen that leg. Keep its last evidence while checking the rest.
        for code in orders:
            calendars[code] = capital_snapshot.order_calendar(code, close_day=close_day, as_of=now.date())
        # No transaction spans the upstream calls. A correction has a new id and never inherits this receipt.
        conn.execute("""INSERT INTO capital_order_checks(recommendation_id,checked_at,calendars) VALUES(?,?,?)
                        ON CONFLICT(recommendation_id) DO UPDATE SET
                            checked_at=excluded.checked_at, calendars=excluded.calendars""",
                     (row['id'], now.isoformat(), recommendations.ORDER_CALENDARS.dump_json(calendars).decode()))
