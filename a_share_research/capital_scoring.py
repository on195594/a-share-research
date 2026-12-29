"""Advance independent capital counterfactuals after the worker freezes its decision."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache, lru_cache
import json
import logging
from time import monotonic
from typing import NamedTuple

from a_share_research import capital_quotes, capital_recommendations, capital_simulation, db, gate, market
from a_share_research.account import nav
from a_share_research.account.reconciliation import Event
from a_share_research.policy import registry

log = logging.getLogger(__name__)

COOLDOWN_SECONDS = 900
# Both paths park cash in whole fund lots, so a flow that changes no advice still moves their difference slightly.
REPLAY_TOLERANCE = Decimal('0.001')  # Share of the book held still.
_PENDING = f"""FROM capital_recommendations r LEFT JOIN capital_simulations s ON s.recommendation_id=r.id
    LEFT JOIN account_books a ON a.is_bound=1 AND a.account_scope=r.account_scope
    WHERE r.proposal ->> '$.decision'='change'
      AND (s.finished IS NOT 1 OR EXISTS (SELECT 1 FROM json_each(s.result, '$.checkpoint_conflicts')))
      AND r.close_day<=?
      AND {capital_recommendations.SCORED_PER_CLOSE_DAY}
      AND EXISTS (SELECT 1 FROM json_each(r.ruling,'$.legs') WHERE value ->> '$.executed_shares'>0)"""
_ACCOUNT_ID = "coalesce(s.account_id, a.account_id)"


class _Cooldown(NamedTuple):
    fingerprint: tuple
    attempted_at: float
    succeeded: bool


_cooldowns: dict[str | int, _Cooldown] = {}


def _default_close_day() -> str:
    now = datetime.fromisoformat(db.now())
    day = now.date()
    if now.time() < time(16, 35):
        day -= timedelta(days=1)
    return day.isoformat()


_ACTIVE_TRANSFERS = """FROM account_journal j WHERE j.event ->> '$.kind' IN ('deposit','withdrawal')
                       AND NOT EXISTS (SELECT 1 FROM account_voids v WHERE v.event_id=j.id)"""


def _saved_transfers_match(rows, transfers):
    # On a cold start compare the same interval that _advance has already valued.
    for row in rows:
        frozen = datetime.fromisoformat(row['frozen_at'])
        close = datetime.combine(date.fromisoformat(row['mark_date']), time(15), db.SHANGHAI)
        ids = [t['id'] for t in transfers if t['account_id'] == row['account_id']
               and frozen < datetime.fromisoformat(t['occurred_at']) <= close]
        if ids != json.loads(row['transfer_ids']):
            return False
    return True


def tick(conn, *, close_day: str | None = None, force: bool = False) -> None:
    target_day = close_day or _default_close_day()
    rows = conn.execute(f"""SELECT r.id, {_ACCOUNT_ID} AS account_id, r.snapshot ->> '$.as_of' AS frozen_at,
        s.last_date AS mark_date, s.error AS sim_error, s.state -> '$.transfer_ids' AS transfer_ids
        {_PENDING} ORDER BY r.id""", (target_day,)).fetchall()
    if not rows:
        return

    accounts = sorted({row['account_id'] for row in rows if row['account_id'] is not None})
    transfers = conn.execute(f"""SELECT j.account_id,j.id,j.occurred_at {_ACTIVE_TRANSFERS}
        AND j.account_id IN (SELECT value FROM json_each(?))
        ORDER BY j.account_id,j.id""", (json.dumps(accounts),)).fetchall()
    transfer_ids = tuple((t['account_id'], t['id']) for t in transfers)
    fingerprint = (target_day, tuple(r['id'] for r in rows), transfer_ids)
    key = conn.execute('PRAGMA database_list').fetchone()['file'] or id(conn)
    last = _cooldowns.get(key)
    if not force:
        unchanged = last is not None and last.fingerprint == fingerprint
        if unchanged and (last.succeeded or monotonic() - last.attempted_at < COOLDOWN_SECONDS):
            return
        if all(r['mark_date'] and r['mark_date'] >= target_day and r['sim_error'] is None for r in rows):
            if (last is None or last.fingerprint[2] == transfer_ids) and _saved_transfers_match(rows, transfers):
                _cooldowns[key] = _Cooldown(fingerprint, monotonic(), True)
                return

    _cooldowns[key] = _Cooldown(fingerprint, monotonic(), False)
    advance_all(conn, target_day)
    error = conn.execute(f'SELECT 1 {_PENDING} AND s.error IS NOT NULL LIMIT 1', (target_day,)).fetchone()
    _cooldowns[key] = _Cooldown(fingerprint, monotonic(), error is None)


def _transfers(conn, account_id, frozen_at):
    rows = conn.execute(f'SELECT j.id,j.event {_ACTIVE_TRANSFERS} AND j.account_id=? ORDER BY j.id', (account_id,))
    events = [(row['id'], Event.model_validate_json(row['event'])) for row in rows]
    return [(i, e.occurred_at, nav._flow(e)) for i, e in events if e.occurred_at > frozen_at]


def _save(conn, key, account_id, state):
    conn.execute("""INSERT INTO capital_simulations(recommendation_id,account_id,state) VALUES(?,?,?)
        ON CONFLICT(recommendation_id) DO UPDATE SET state=excluded.state,account_id=excluded.account_id,error=NULL""",
                 (key, account_id, gate.canonical(state)))


def _advance(conn, row, through, trading_days, session):
    key = row['id']
    record = capital_recommendations.get(conn, key)
    snap = record['snapshot']
    account_id = row['account_id']
    if account_id is None:
        raise ValueError('冻结建议的资金范围未绑定可读账本，无法归属后续出入金')
    origin = date.fromisoformat(row['close_day'])
    frozen_at = datetime.fromisoformat(snap['as_of'])
    if row['state'] is None:
        state = capital_simulation.start(record, origin.isoformat())
        state['transfer_ids'] = []
        _save(conn, key, account_id, state)
    else:
        state = json.loads(row['state'])
    last = date.fromisoformat(state['result']['mark']['date'])
    previous = max(datetime.combine(last, time(15), db.SHANGHAI), frozen_at)
    transfers = _transfers(conn, account_id, frozen_at)
    frozen = {}
    publish_from = last
    # Backdated or voided transfers change buying power on their original session.
    # Rebuild the open measurement while retaining already published checkpoints.
    if state['transfer_ids'] != [i for i, at, _ in transfers if at <= previous]:
        frozen = state['result']['checkpoints']
        # An unfilled replay can finish earlier than the frozen points a later void restores.
        for point in frozen.values():
            publish_from = max(publish_from, date.fromisoformat(point['date']))
        old_legs = state['result']['legs']
        state = capital_simulation.start(record, origin.isoformat())
        for leg, old in zip(state['result']['legs'], old_legs, strict=True):
            if 'peers' in old:
                leg['peers'] = old['peers']
        last, previous = origin, frozen_at
    elif state['result']['finished']:
        _save(conn, key, account_id, state)  # Clears the error of a replay the ledger no longer asks for.
        return
    if through <= last:
        return
    slippage = Decimal(str(registry.read_version(conn, snap['identity'])['parameters']['slippage_bps']))
    days = trading_days(last + timedelta(days=1), through)
    if last == origin:
        holdings = snap['holdings']
        baseline = session(origin)
        state['factors'] = {code: str(baseline.factor(code)) for code in holdings.keys() | {
            leg['code'] for leg in state['result']['legs'] if 'order' in leg}}
        breached = {c for c, h in holdings.items() if c != capital_simulation.BENCHMARK
                    and Decimal(h['close']) <= Decimal(h['stop_loss_20'])}
        if breached:
            state = capital_simulation.seed_stops(state, baseline.quotes(breached, state['factors']),
                                                  baseline.limit_down_count)
    for day in days:
        prices = session(day)
        quotes = prices.quotes(capital_simulation.needed_codes(state, day.isoformat()), state['factors'])
        opening = datetime.combine(day, time(9, 30), db.SHANGHAI)
        closing = datetime.combine(day, time(15), db.SHANGHAI)
        early = sum((v for _, at, v in transfers if previous < at <= opening), Decimal(0))
        intraday = sum((v for _, at, v in transfers if max(previous, opening) < at <= closing), Decimal(0))
        state = capital_simulation.advance(state, day.isoformat(), quotes, early, intraday, slippage,
                                           prices.limit_down_count)
        state['factors'].update((c, str(q.adj)) for c, q in quotes.items() if q.adj is not None)
        state['transfer_ids'] = [i for i, at, _ in transfers if at <= closing]
        # A replay is published atomically when it catches up with the previous valuation.
        if day >= publish_from or state['result']['finished']:
            if frozen:
                # Compare before restoring the original publication, once per replay.
                result = state['result']
                for term, point in frozen.items():
                    replay = result['checkpoints'].get(term)
                    if not replay or replay['date'] != point['date']:
                        reason = '按当前账本未在原日到期'
                    elif (abs(Decimal(replay['difference']) - Decimal(point['difference']))
                          > Decimal(point['hold_assets']) * REPLAY_TOLERANCE):
                        reason = '按当前账本重放的差额与原记录不同'
                    else:
                        continue
                    result['checkpoint_conflicts'][term] = reason
                result['checkpoints'].update(frozen)
                frozen = {}
            _save(conn, key, account_id, state)
        if state['result']['finished']:
            break
        previous = closing


def advance_all(conn, close_day: str) -> None:
    through = date.fromisoformat(close_day)
    rows = conn.execute(f'SELECT r.id, r.close_day, s.state, '
                        f'{_ACCOUNT_ID} AS account_id {_PENDING} ORDER BY r.id', (close_day,)).fetchall()

    client = cache(market.client)

    @lru_cache(maxsize=2)
    def session(day):
        return capital_quotes.Session(client(), day.isoformat())

    @cache
    def trading_days(start, end):
        return sorted(market.CloseHistory().trading_days(start, end))

    for row in rows:
        try:
            _advance(conn, row, through, trading_days, session)
        except Exception as exc:
            # Each recommendation is its own retry boundary. Keep the last successfully valued day.
            message = market.redact_error(exc)
            log.error('Capital simulation %s through %s: %s', row['id'], close_day, message)
            conn.execute("""INSERT INTO capital_simulations(recommendation_id,error) VALUES(?,?)
                ON CONFLICT(recommendation_id) DO UPDATE SET error=excluded.error""", (row['id'], message))
