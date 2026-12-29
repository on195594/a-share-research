"""One trading day beside what was on record: the closing evaluation's reminders, the owner's trades and that evening's decision.

Read-only. Money figures belong to account.nav; an evaluation keeps what was known at its own time, so an entry
posted later never matches it.
"""
from collections.abc import Sequence
import json
import sqlite3
from typing import Any

from a_share_research import capital_execution, capital_recommendations, db
from a_share_research.account import position_store
from a_share_research.policy import account_view, models


def _snapshot(conn: sqlite3.Connection, day: str) -> models.MonitorSnapshot | None:
    saved = account_view.closing_evaluation(conn, day)
    return None if saved is None else saved.snapshot


def _reminder_keys(snapshot: models.MonitorSnapshot) -> set[tuple]:
    return {(item.code, item.reason_code) for item in models.reminded_escalations(snapshot)}


def _streaks(conn: sqlite3.Connection, keys: set[tuple], earlier: Sequence[str]) -> dict[tuple, tuple[int, bool]]:
    """Consecutive closes each reminder was raised on, and whether a missing record cut the count short."""
    counts = dict.fromkeys(keys, 1)
    running = set(keys)
    for day in reversed(earlier):
        if not running:
            break
        snapshot = _snapshot(conn, day)
        if snapshot is None:
            return {key: (count, key in running) for key, count in counts.items()}
        running &= _reminder_keys(snapshot)
        for key in running:
            counts[key] += 1
    return {key: (count, False) for key, count in counts.items()}


def streak_closes(conn: sqlite3.Connection, earlier: Sequence[str]) -> Sequence[str]:
    """The latest closes that settle every streak of the next day, whatever that day's evaluation turns out to raise."""
    snapshot = _snapshot(conn, earlier[-1]) if earlier else None
    streaks = _streaks(conn, _reminder_keys(snapshot), earlier[:-1]) if snapshot else {}
    # One more close shows whether the longest streak ended there or its record is missing.
    return earlier[-1 - max((count for count, _ in streaks.values()), default=0):]


def _evaluation(conn: sqlite3.Connection, day: str, earlier: Sequence[str]) -> dict:
    # Until 2026-12-25 a post-close brief was delivered; its text stays readable for those days.
    brief = conn.execute("SELECT text, created_at FROM scheduled_runs WHERE job='daily_brief' AND slot=? AND text!='' "
                         "AND status IN ('ready','acked') ORDER BY id DESC LIMIT 1", (day,)).fetchone()
    result: dict[str, Any] = dict(brief=dict(text=brief['text'].strip(), at=brief['created_at']) if brief else None)
    saved = account_view.closing_evaluation(conn, day)
    if saved is None or (snapshot := saved.snapshot) is None:
        return result | dict(status='pending' if day == db.now()[:10] else 'missing')
    groups = models.monitor_attention_groups(snapshot)
    names = {h.code: h.name for h in snapshot.holdings}
    # A data gap is a check that could not be made. It has no reason code, so its closes are not counted.
    items = dict.fromkeys((item.code, None if isinstance(item, models.DataGap) else item.reason_code, text, key == 'urgent')
                          for key in ('urgent', 'review') for _, text, group in groups[key] for item in group)
    streaks = _streaks(conn, {(code, reason) for code, reason, _, _ in items if reason}, earlier)
    reminders = []
    for code, reason, text, urgent in items:
        days, at_least = streaks.get((code, reason), (1, False))
        reminders.append(dict(code=code, name=names.get(code), text=text, urgent=urgent, days=days,
                              at_least=at_least, reason_code=reason))
    reminders += [dict(code=code, name=names.get(code), text=text, urgent=False, days=1,
                       at_least=False, reason_code=None)
                  for code, text in models.dividend_lines(snapshot)]
    return result | dict(status='ready', at=saved['created_at'], evaluation_id=saved['id'], reminders=reminders)


def _decision(conn: sqlite3.Connection, scope: str | None, day: str) -> dict:
    task = capital_recommendations.latest_task(conn, scope, day)
    unfinished = dict(status=task['status'], error=task['error']) if task and task['status'] != 'done' else None
    row = conn.execute("""SELECT id, proposal ->> '$.decision' AS decision, proposal ->> '$.keep_reason' AS keep_reason,
                                 ruling -> '$.legs' AS legs, proposal -> '$.changes' AS changes
                          FROM capital_recommendations WHERE account_scope=? AND close_day=? ORDER BY id DESC LIMIT 1""",
                       (scope, day)).fetchone()
    if row is None:
        return dict(status='pending' if day == db.now()[:10] else 'missing', task=unfinished)
    orders = dict(enumerate(leg.get('order') for change in json.loads(row['changes'] or '[]') for leg in change['legs']))
    legs = [leg | dict(order=orders.get(leg['index'])) for leg in json.loads(row['legs'])]
    status = 'keep' if row['decision'] == 'keep' else (
        'change' if any(leg['executed_shares'] for leg in legs) else 'rejected')
    return dict(status=status, id=row['id'], legs=legs, reason=row['keep_reason'], task=unfinished,
                owner_response=capital_recommendations.latest_response(conn, row['id']))


def _trades(conn: sqlite3.Connection, account_id: str, day: str, matched: dict[int, int], advised_since: str | None) -> list[dict]:
    trades = []
    for row in position_store.active_journal(conn, account_id):
        event = json.loads(row['event'])
        if event['kind'] not in ('buy', 'sell') or event['occurred_at'][:10] != day:
            continue
        # Before the first advice there was nothing to follow or ignore.
        advised = matched.get(row['id'], 0) if advised_since and advised_since < day else None
        trades.append(dict(side=event['kind'], code=event['code'], shares=event['shares'], price=event['price'],
                           at=event['occurred_at'], advised=advised))
    return sorted(trades, key=lambda trade: trade['at'])


def read(conn: sqlite3.Connection, scope: str | None, account_id: str, day: str, earlier: Sequence[str]) -> dict:
    """The record of one close; ``earlier`` lists the closes before it, oldest first."""
    records = [record for _, record in capital_execution.changes(conn, scope)]
    matches = capital_execution.match(conn, scope, records)
    matched = {trade['id']: trade['shares'] - trade['remaining_shares'] for trade in matches.trades}
    first, = conn.execute('SELECT min(close_day) FROM capital_recommendations WHERE account_scope=?', (scope,)).fetchone()
    advice: dict[str, Any] | None = None
    if earlier:
        advice = {**_decision(conn, scope, earlier[-1]), 'close_day': earlier[-1]}
    evaluation, decision = _evaluation(conn, day, earlier), _decision(conn, scope, day)
    trades = _trades(conn, account_id, day, matched, first)
    named = [*(advice or {}).get('legs', ()), *decision.get('legs', ()), *trades, *evaluation.get('reminders', ())]
    codes = {item['code'] for item in named if item['code']}
    return dict(evaluation=evaluation, advice=advice, decision=decision, trades=trades, codes=codes)
