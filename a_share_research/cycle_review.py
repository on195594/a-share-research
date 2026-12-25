"""Review of a closed holding cycle: program-assembled facts and an append-only judgment.

Reviews are individual cases shown to the capital decision. Blind research never reads them.
"""
import calendar
from datetime import date
from decimal import Decimal
import json
import sqlite3
from typing import Annotated, Literal

from pydantic import StringConstraints

from a_share_research import capital_execution, db, gate, research_queries
from a_share_research.account import LedgerError, account_key, cycle_store, position_store
from a_share_research.account.reconciliation import Value
from a_share_research.core.market_data import MarketDataError
from a_share_research.policy.domain import BENCHMARK

AFTER_EXIT_MONTHS = (3, 6)
RECENT_LESSONS = 5
BASIS = ('持仓收益为开户以来卖出的已实现盈亏加分红，除以卖出部分的成本；基准按每笔卖出的成本加权，取买入日至卖出日的中证800全收益。'
         '清仓后走势从清仓日收盘起按复权价计算，与同期中证800全收益比较，满期才显示')

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Lesson(Value):
    text: Short
    applies_when: Short
    not_when: Short


class Review(Value):
    thesis_outcome: Literal['兑现', '证伪', '未验证']
    process: Text  # Whether the decisions held up on what could be seen then.
    outcome: Text  # What happened, judged apart from the process.
    owner_recollection: Text | None = None  # Told afterwards, not a record from the time.
    lesson: Lesson | None = None


def _projection(conn: sqlite3.Connection, account_id: str) -> dict:
    row = conn.execute('SELECT cost_projection FROM account_books WHERE account_id=?',
                       (account_key(account_id),)).fetchone()
    if row is None or row[0] is None:
        return dict(cycles=[], events=[])
    return json.loads(row[0])


def _closed(projection: dict) -> dict[str, dict]:
    """The benchmark fund is parked cash, not a company judgment."""
    return {cycle['cycle_id']: cycle for cycle in projection['cycles']
            if cycle['exit_date'] is not None and cycle['code'] != BENCHMARK}


def _header(conn: sqlite3.Connection, cycle: dict) -> dict:
    name = cycle.get('name') or conn.execute(
        "SELECT max(name) FROM reports WHERE company_key=? AND name != ''", (cycle['code'],)).fetchone()[0]
    days = (date.fromisoformat(cycle['exit_date']) - date.fromisoformat(cycle['buy_date'])).days
    return dict(cycle_id=cycle['cycle_id'], code=cycle['code'], name=name, buy_date=cycle['buy_date'],
                exit_date=cycle['exit_date'], holding_days=days)


def _versions(conn: sqlite3.Connection, account_id: str) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    for row in conn.execute('SELECT cycle_id, version, created_at, review FROM account_cycle_reviews '
                            'WHERE account_id=? ORDER BY cycle_id, version', (account_key(account_id),)):
        found.setdefault(row['cycle_id'], []).append(
            dict(version=row['version'], recorded_at=row['created_at']) | json.loads(row['review']))
    return found


def _current(versions: list[dict], cycle: dict) -> dict | None:
    """A ledger correction that moves the exit makes the cycle due for review again."""
    return versions[-1] if versions and versions[-1]['exit_date'] == cycle['exit_date'] else None


def save(conn: sqlite3.Connection, account_id: str, cycle_id: str, review: Review, *,
         expected_version: int, actor_key_id: int) -> dict:
    """Append one version inside the caller's write transaction; dropping the lesson withdraws it."""
    cycle = _closed(_projection(conn, account_id)).get(cycle_id)
    if cycle is None:
        raise LedgerError('只能复盘已清仓的个股持仓周期', 404)
    request_hash = gate.digest(dict(expected_version=expected_version, review=review.model_dump(mode='json'),
                                    exit_date=cycle['exit_date']))
    versions = _versions(conn, account_id).get(cycle_id, [])
    saved = conn.execute('SELECT version FROM account_cycle_reviews WHERE account_id=? AND cycle_id=? AND request_hash=?',
                         (account_id, cycle_id, request_hash)).fetchone()
    if saved is not None:
        return dict(cycle_id=cycle_id) | versions[saved[0] - 1]
    if expected_version != len(versions):
        raise LedgerError(f'复盘版本已变化，当前版本 {len(versions)}', 409)
    record = dict(exit_date=cycle['exit_date']) | review.model_dump(mode='json')
    row = conn.execute('''INSERT INTO account_cycle_reviews
        (account_id,cycle_id,version,company_key,request_hash,actor_key_id,created_at,review)
        VALUES (?,?,?,?,?,?,?,?) RETURNING version, created_at''',
        (account_id, cycle_id, expected_version + 1, cycle['code'], request_hash, actor_key_id, db.now(),
         gate.canonical(record))).fetchone()
    return dict(cycle_id=cycle_id, version=row['version'], recorded_at=row['created_at']) | record


def for_decision(conn: sqlite3.Connection, account_id: str, codes: set[str]) -> list[dict]:
    """Whole reviews of the companies in front of the decision, plus the latest lessons from others."""
    closed = _closed(_projection(conn, account_id))
    versions = _versions(conn, account_id)
    same, others = [], []
    for cycle in sorted(closed.values(), key=lambda c: c['exit_date'], reverse=True):
        review = _current(versions.get(cycle['cycle_id'], []), cycle)
        if review is None:
            continue
        header = {key: value for key, value in _header(conn, cycle).items() if key != 'cycle_id'}
        if cycle['code'] in codes:
            same.append(header | {key: review[key] for key in Review.model_fields})
        elif review['lesson'] is not None:
            others.append(header | dict(lesson=review['lesson']))
    return same + others[:RECENT_LESSONS]


def _ratio(value: Decimal) -> str:
    return str(value.quantize(Decimal('1e-6')))


def _add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _performance(cycle: dict, events: list[dict], history, gaps: list[str]) -> dict | None:
    """Sales since the account opened against the index over the same days."""
    sales = [(date.fromisoformat(e['occurred_at'][:10]),
              Decimal(e['before_cost']) * (e['before_shares'] - e['after_shares']))
             for e in events if e['kind'] == 'sell']
    cost = sum((amount for _, amount in sales), Decimal(0))
    if not cost:
        return None
    bought, sold = date.fromisoformat(cycle['buy_date']), date.fromisoformat(cycle['exit_date'])
    gain = Decimal(cycle['realized_pnl_since_opening']) + Decimal(cycle['dividends_since_opening'])
    result = dict(holding_return=_ratio(gain / cost), benchmark_return=None)
    try:
        index = history.index(bought, sold)
    except MarketDataError as exc:
        gaps.append(str(exc))
        return result
    if missing := sorted({bought, *(day for day, _ in sales)} - index.keys()):
        gaps.append(f'中证800全收益缺少 {missing[0]} 收盘，持仓期间基准暂缺')
        return result
    weighted = sum((amount * (index[day] / index[bought] - 1) for day, amount in sales), Decimal(0))
    return result | dict(benchmark_return=_ratio(weighted / cost))


def _after_exit(cycle: dict, history, today: date, gaps: list[str]) -> list[dict]:
    sold = date.fromisoformat(cycle['exit_date'])
    marks = []
    for months in AFTER_EXIT_MONTHS:
        due = _add_months(sold, months)
        mark = dict(months=months, due=due.isoformat(), stock_return=None, benchmark_return=None,
                    excess=None)
        marks.append(mark)
        if due >= today:
            continue
        try:
            closes = history.closes(cycle['code'], sold, due)
            factors = history.factors(cycle['code'], sold, due)
            index = history.index(sold, due)
        except MarketDataError as exc:
            gaps.append(str(exc))
            continue
        end = max(closes, default=sold)  # A suspended stock keeps its last close inside the window.
        if not all(day in table for day in (sold, end) for table in (closes, factors, index)):
            gaps.append(f"{cycle['code']} 清仓后 {months} 个月的行情不全")
            continue
        stock = closes[end] * factors[end] / (closes[sold] * factors[sold]) - 1
        benchmark = index[end] / index[sold] - 1
        mark.update(stock_return=_ratio(stock), benchmark_return=_ratio(benchmark), excess=_ratio(stock - benchmark))
    return marks


def _outcomes(cycle: dict, events: list[dict], history, today: date, gaps: list[str]) -> dict:
    return dict(performance=_performance(cycle, events, history, gaps),
                after_exit=_after_exit(cycle, history, today, gaps))


def overview(conn: sqlite3.Connection, account_id: str, history, *, today: date) -> dict:
    """Every closed cycle with its outcome and current review; a missing review means it is due."""
    with db.transaction(conn, immediate=False):
        projection = _projection(conn, account_id)
        versions = _versions(conn, account_id)
        closed = [(cycle, _header(conn, cycle)) for cycle in
                  sorted(_closed(projection).values(), key=lambda c: c['exit_date'], reverse=True)]
    gaps: list[str] = []
    cycles = []
    for cycle, header in closed:
        events = [e for e in projection['events'] if e['cycle_id'] == cycle['cycle_id']]
        found = versions.get(cycle['cycle_id'], [])
        cycles.append(header | _outcomes(cycle, events, history, today, gaps)
                      | dict(version=len(found), review=_current(found, cycle)))
    return dict(cycles=cycles, basis=BASIS, gaps=list(dict.fromkeys(gaps)))


def _report_at(conn: sqlite3.Connection, code: str, moment: str) -> dict | None:
    row = conn.execute(f"""SELECT id, substr(created_at, 1, 10) AS date, verdict,
               json_extract(body, '$.stance.action') AS stance_action, json_extract(body, '$.stance.text') AS stance
          FROM reports WHERE id=({research_queries.blind_report_at(':code', ':moment')})""",
        dict(code=code, moment=moment)).fetchone()
    return dict(row) if row else None


def _advice_at(conn: sqlite3.Connection, scope: str, code: str, moment: str) -> dict | None:
    """The newest recommendation that existed then, and what it said about this company."""
    row = conn.execute('SELECT id, close_day, proposal FROM capital_recommendations '
                       'WHERE account_scope=? AND created_at<=? ORDER BY created_at DESC, id DESC LIMIT 1',
                       (scope, moment)).fetchone()
    if row is None:
        return None
    proposal = json.loads(row['proposal'])
    return dict(id=row['id'], close_day=row['close_day'],
                reason=proposal.get('holdings', {}).get(code, {}).get('reason'),
                legs=[dict(side=leg['side'], shares=leg['shares']) for change in proposal.get('changes', [])
                      for leg in change['legs'] if leg['code'] == code])


def _advised_changes(conn: sqlite3.Connection, scope: str, cycle: dict) -> list[dict]:
    pairs = list(capital_execution.changes(conn, scope))
    matches = capital_execution.match(conn, scope, [record for _, record in pairs])
    found = []
    for row, record in pairs:
        if not cycle['buy_date'] <= record['close_day'] <= cycle['exit_date']:
            continue
        for fill in matches.fills(record):
            if fill['code'] != cycle['code']:
                continue
            reason = next((change['reason_vs_keep'] for change in json.loads(row['changes'])
                           if any(leg['code'] == cycle['code'] for leg in change['legs'])), None)
            found.append(dict(id=record['id'], close_day=record['close_day'], side=fill['side'],
                              shares=fill['shares'], filled=fill['filled'], reason=reason))
    return found


def dossier(conn: sqlite3.Connection, account_id: str, cycle_id: str, history, *, today: date) -> dict:
    """What was recorded while the cycle was open. A null means nothing was recorded at the time."""
    with db.transaction(conn, immediate=False):
        projection = _projection(conn, account_id)
        cycle = _closed(projection).get(cycle_id)
        if cycle is None:
            raise LedgerError('只能复盘已清仓的个股持仓周期', 404)
        code = cycle['code']
        scope = conn.execute('SELECT account_scope FROM account_books WHERE account_id=?', (account_id,)).fetchone()[0]
        events = [e for e in projection['events'] if e['cycle_id'] == cycle_id]
        journal = {row['business_id']: json.loads(row['event'])
                   for row in position_store.active_journal(conn, account_id)}
        trades = []
        for event in events:
            if event['kind'] not in ('buy', 'sell'):
                continue
            booked, at = journal[event['business_id']], event['occurred_at']
            trades.append(dict(occurred_at=at, side=event['kind'], shares=booked['shares'], price=str(booked['price']),
                               after_shares=event['after_shares'], research=_report_at(conn, code, at),
                               advice=_advice_at(conn, scope, code, at)))
        opening = None
        if not cycle_id.startswith('event:'):
            # Held before the ledger began: the purchase itself was never booked.
            end_of_day = f"{cycle['buy_date']}T23:59:59+08:00"
            opening = dict(buy_date=cycle['buy_date'], trade_recorded=False,
                           research=_report_at(conn, code, end_of_day), advice=_advice_at(conn, scope, code, end_of_day))
        analysis = cycle_store.current(conn, account_id, cycle_id)
        state = analysis['snapshot'] if analysis else {}
        reviews = _versions(conn, account_id).get(cycle_id, [])
        result = _header(conn, cycle) | dict(
            opening=opening, trades=trades, advised_changes=_advised_changes(conn, scope, cycle),
            theses=state.get('theses', []), l3_conditions=state.get('l3_conditions', []),
            alerts=state.get('alerts', []), reviews=reviews)
    gaps: list[str] = []
    result |= _outcomes(cycle, events, history, today, gaps)
    return result | dict(version=len(reviews), basis=BASIS, gaps=list(dict.fromkeys(gaps)))
