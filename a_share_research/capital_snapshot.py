"""Freeze the bound account for the host's after-close capital decision."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
import sqlite3

from a_share_research import db, overview, service
from a_share_research.account import nav
from a_share_research.account.reconciliation import Projection
from a_share_research.capital_recommendations import PricedHolding, Snapshot
from a_share_research.policy import account_view, capture, identity, registry
from a_share_research.policy.v0 import account_store, commands_holdings, domain, risk_policy


TRIAL_START = '2026-11-29'


@dataclass(frozen=True, kw_only=True)
class FrozenSnapshot(Snapshot):
    close_day: date
    holding_names: dict[str, str | None]


def trading_days(opened: str, now: datetime, history: nav.CloseHistory) -> set[date]:
    days = history.trading_days(date.fromisoformat(opened[:10]), now.date())
    if not days or (now.date() in days and now.time() < time(15)):
        raise registry.PolicyError('资金快照需要开户后的交易日收盘行情')
    return days


def _trial_cost(holding: dict, events: list[dict]) -> Decimal:
    if holding['buy_date'] >= TRIAL_START:
        return Decimal(str(holding['cost_price'])) * holding['shares']

    # Undo quantity changes to find the surviving fraction of each post-cutover purchase.
    # Sales release average cost pro rata; share adjustments conserve the outstanding cost.
    shares = holding['shares']
    retained = Decimal(1)
    cost = Decimal(0)
    for event in reversed(sorted(events, key=lambda e: e['event_date'])):
        if event['event_date'] < TRIAL_START:
            break
        quantity = event['shares']
        if event['event_type'] == 'sell':
            retained *= Decimal(shares) / (shares + quantity)
            shares += quantity
        elif event['event_type'] == 'buy':
            cost += retained * (quantity * Decimal(str(event['price']))
                                + Decimal(str(event['fees'])) + Decimal(str(event['tax'])))
            shares -= quantity
        elif event['event_type'] == 'adjustment':
            shares -= quantity
    return cost


def decision_parameters(conn: sqlite3.Connection, snapshot: Snapshot) -> dict:
    """Resolve adjudication limits from the frozen identity, including after a policy switch."""
    manifest = registry._version(conn, snapshot.identity)
    parameters = manifest['parameters']
    if missing := risk_policy.DECISION_FIELDS - parameters.keys():
        raise registry.PolicyError(f'冻结政策缺少资金裁决参数：{", ".join(sorted(missing))}')
    if not identity.installed(manifest):
        raise registry.PolicyError('冻结政策的规则或指南与宿主版本不一致')
    return parameters


def _account_scope(conn):
    scope, = conn.execute("SELECT json_extract(watermark,'$.account_scope') FROM account_source WHERE id=1").fetchone()
    return scope


def _still_current(conn, account_id, scope, activation_id, version, held_codes):
    try:
        bound_id = account_view.bound_account_id(conn)
    except registry.PolicyError:
        return False
    if bound_id != account_id or _account_scope(conn) != scope:
        return False
    current = registry._current(conn)
    if current is None or current['id'] != activation_id:
        return False
    current_version, projection = conn.execute('SELECT version,projection FROM account_books WHERE account_id=?',
                                               (account_id,)).fetchone()
    return current_version == version and Projection.model_validate_json(projection).positions.keys() == held_codes


def freeze(conn: sqlite3.Connection, *, candidate_codes: tuple[str, ...] = ()) -> FrozenSnapshot:
    """Price a ledger revision outside the read transactions, then verify it before returning."""
    for attempt in range(2):
        with db.transaction(conn, immediate=False):
            account_id = account_view.bound_account_id(conn)
            now = domain.cst_now()
            scope = _account_scope(conn)
            activation = registry._current(conn)
            if activation is None:
                raise registry.PolicyError('资金快照需要当前生效政策')
            parameters = registry._version(conn, activation['identity'])['parameters']
            capture._current_policy(parameters, now)
            if parameters.get('account_scope') != scope:
                raise registry.PolicyError('生效政策与绑定账本的资金范围不一致')

            opened, version, projection = conn.execute('SELECT opened_at,version,projection FROM account_books '
                                                       'WHERE account_id=?', (account_id,)).fetchone()
            book = Projection.model_validate_json(projection)
            policy_book = account_store.project(conn, account_id)
            book_snapshot = nav._book(conn, account_id)
            held_codes = set(book.positions)
            codes = sorted(held_codes | set(candidate_codes))

        events = defaultdict(list)
        for event in policy_book['holding_events']:
            events[event['holding_id']].append(event)

        history = nav.CloseHistory()
        days = trading_days(opened, now, history)
        close_day = max(days)
        close_time = now if close_day == now.date() else datetime.combine(close_day, time.max, db.SHANGHAI)
        quotes, _ = commands_holdings.fetch_monitor_price_quotes(codes)
        holdings = {}
        holding_names = {}
        trial = Decimal(0)
        for row in policy_book['holdings']:
            if row['exit_date'] is not None:
                continue
            code = row['code']
            holding_names[code] = row['name']
            quote = capture.holding_quote(code, quotes[code], close_time)
            if quote is None:
                raise ValueError(f'{code} 缺少有效收盘价，无法冻结资金快照')
            movements = events[row['id']]
            bought = sum(e['shares'] for e in movements if e['event_type'] == 'buy'
                         and e['event_date'] == close_day.isoformat())
            shares = book.positions[code]
            locked = quote.suspended or row['buy_date'] == close_day.isoformat()
            if row['framework'] is None or row['stop_loss_20'] is None:
                raise ValueError(f'{code} 的持仓投影缺少框架或第二档参考止损线')
            holdings[code] = PricedHolding(shares=shares, sellable_shares=0 if locked else max(0, shares - bought),
                                           suspended=bool(quote.suspended), close=Decimal(str(quote.price)), framework=row['framework'],
                                           stop_loss_20=Decimal(str(row['stop_loss_20'])))
            trial += _trial_cost(row, movements)
        candidates = {}
        for code in sorted(set(candidate_codes) - holdings.keys()):
            quote = quotes[code]
            if quote is not None and not quote.suspended and capture.holding_quote(code, quote, close_time):
                candidates[code] = Decimal(str(quote.price))
        assets = book.cash + sum(h.shares * h.close for h in holdings.values())
        high = nav.pool_high_water(*book_snapshot, trading_days=days, total_assets=assets, history=history)

        with db.transaction(conn, immediate=False):
            if not _still_current(conn, account_id, scope, activation['id'], version, held_codes):
                if attempt == 0:
                    continue
                raise ValueError('冻结资金快照期间账户账本、持仓或生效政策发生变化，已中止')
            reports = [row[0] for code in sorted(holdings)
                       for row in conn.execute(service.LATEST_FORMAL_REPORT_ID, (code,))]
            monitor = overview._saved_monitor(conn)
        refs = dict(report_ids=reports, monitor_evaluation_ids=[monitor['id']] if monitor is not None else [])
        return FrozenSnapshot(close_day=close_day, holding_names=holding_names, as_of=now, account_scope=scope, cash=book.cash,
                              total_assets=assets, holdings=holdings, candidate_closes=candidates,
                              trial_principal=trial.quantize(Decimal('0.01')), pool_high_water=high,
                              pool_drawdown=high - assets, identity=activation['identity'],
                              activation_id=activation['id'], evidence_refs=refs)
