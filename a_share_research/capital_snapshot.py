"""Freeze the bound account for the host's after-close capital decision."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
import sqlite3

from a_share_research import db, market, research_queries
from a_share_research.account import ledger, nav
from a_share_research.account.reconciliation import Projection
from a_share_research.core.market_data import positive_finite
from a_share_research.core.providers.tushare_financials import TushareDividendProvider
from a_share_research.core.stock_codes import to_tushare_stock_code
from a_share_research.capital_recommendations import OrderCalendar, PricedHolding, ReviewItem, Snapshot
from a_share_research.policy import account_view, domain, identity, models, monitor_engine, registry, risk, service
from a_share_research.industry import industry_cache_path


@dataclass(frozen=True, kw_only=True)
class FrozenSnapshot(Snapshot):
    close_day: date
    watermarks: dict
    monitor: models.MonitorSnapshot | None
    holding_names: dict[str, str | None]
    # Tushare stock_basic industry from the cache the quotes were read with; a code without one is unconfirmed.
    candidate_industries: dict[str, str]
    csi800_total_return_pct: dict[str, float | None]
    market_breadth: dict[str, float] | None


def order_calendar(code: str, *, close_day: date, as_of: date) -> OrderCalendar | None:
    """Freeze the first announced price reset after the quoted close. None means unverified."""
    result = TushareDividendProvider().fetch_ex_dates(code)
    if (result.status != 'ok' or result.value is None
            or datetime.fromisoformat(result.fetched_at).astimezone(db.SHANGHAI).date() != as_of):
        return None
    upcoming = []
    for row in market.frame_records(result.value):
        ex_date = date.fromisoformat(row['ex_date'])
        if ex_date <= close_day:
            continue
        if not row['imp_ann_date']:
            return None
        announced = date.fromisoformat(row['imp_ann_date'])
        if announced <= as_of:
            upcoming.append((ex_date, announced))
    ex_date, announced = min(upcoming, default=(None, None))
    return OrderCalendar(result.source, result.fetched_at, ex_date, announced)


def _review_items(holdings: dict[str, PricedHolding], monitor: models.MonitorSnapshot | None) -> tuple[ReviewItem, ...]:
    signals: list[models.Escalation] = []
    for code, holding in sorted(holdings.items()):
        stop = monitor_engine.price_stop_escalation(code, holding.close, holding.stop_loss_15, holding.stop_loss_20)
        if stop:
            signals.append(stop)
    if monitor is not None:
        signals.extend(e for e in models.reminded_escalations(monitor)
                       if not isinstance(e, models.PriceStopEscalation) and e.reason_code != 'l3_watch')
    items = []
    for i, signal in enumerate(signals, 1):
        items.append(ReviewItem(f'R{i}', signal.code, signal.reason_code, signal.render_zh(), signal.dedup_key))
    return tuple(items)


def market_breadth(day: date, halted: set[str] | None) -> dict[str, float] | None:
    """Use the exact same suspension evidence as the held and candidate quotes."""
    if halted is None:
        return None
    stamp = day.strftime('%Y%m%d')
    try:
        pro = market.client()
        limits = market.full_table(pro, 'stk_limit', trade_date=stamp, fields='ts_code,trade_date,down_limit')
        bars = market.full_table(pro, 'daily', trade_date=stamp, fields='ts_code,trade_date,close,pre_close,amount')
        if any(not frame.empty and not frame['trade_date'].isin([stamp]).all() for frame in (limits, bars)):
            return None
        codes = market._a_share_floors(limits).keys() - halted
        if not codes:
            return None
        traded = bars.reindex([to_tushare_stock_code(code) for code in sorted(codes)])
        if not all(traded[col].map(positive_finite).all() for col in ('close', 'pre_close', 'amount')):
            return None
    except (market.SourceError, market.ScreenError, KeyError, ValueError):
        return None
    changes = traded['close'] / traded['pre_close'] - 1
    up = changes > 0
    total = traded['amount'].sum()
    return dict(up=int(up.sum()), flat=int((changes == 0).sum()), down=int((changes < 0).sum()),
                median_pct=round(float(changes.median()) * 100, 2), turnover_yi=round(float(total) / 100_000, 2),
                up_turnover_pct=round(float(traded.loc[up, 'amount'].sum() / total) * 100, 2))


def benchmark_returns(history: market.CloseHistory, days: set[date]) -> dict[str, float | None]:
    """Trailing changes to this exact close, using the NAV calendar and total-return index."""
    sessions = sorted(days)[-21:]
    returns: dict[str, float | None] = {'5d': None, '20d': None}
    if len(sessions) <= 5:
        return returns
    try:
        closes = history.index(sessions[0], sessions[-1])
    except market.MarketDataError:
        return returns
    for n in (5, 20):
        window = sessions[-n - 1:]
        if len(window) == n + 1 and all(closes.get(d, 0) > 0 for d in window):
            returns[f'{n}d'] = round(float((closes[window[-1]] / closes[window[0]] - 1) * 100), 2)
    return returns


@nav.ledger_market_errors()
def trading_days(opened: str, now: datetime, history: market.CloseHistory) -> set[date]:
    days = history.trading_days(date.fromisoformat(opened[:10]), now.date())
    if not days or (now.date() in days and now.time() < time(15)):
        raise registry.PolicyError('资金快照需要开户后的交易日收盘行情')
    return days


def decision_parameters(conn: sqlite3.Connection, snapshot: Snapshot) -> dict:
    """Resolve adjudication limits from the frozen identity, including after a policy switch."""
    manifest = registry.read_version(conn, snapshot.identity)
    parameters = manifest['parameters']
    if missing := risk.DECISION_FIELDS - parameters.keys():
        raise registry.PolicyError(f'冻结政策缺少资金裁决参数：{", ".join(sorted(missing))}')
    if not identity.installed(manifest):
        raise registry.PolicyError('冻结政策的规则或指南与宿主版本不一致')
    return parameters


def freeze(conn: sqlite3.Connection, *, candidate_codes: tuple[str, ...] = ()) -> FrozenSnapshot:
    """Price a ledger revision outside the read transactions, then verify it before returning."""
    for attempt in range(2):
        with db.transaction(conn, immediate=False):
            account_id = ledger.verified_bound_account(conn)
            now = datetime.fromisoformat(db.now())
            watermarks = service.watermarks(conn)
            scope = watermarks['account_scope']
            activation, manifest = service._active(conn)
            parameters = manifest['parameters']
            if parameters.get('account_scope') != scope:
                raise registry.PolicyError('生效政策与绑定账本的资金范围不一致')

            opened, projection = conn.execute('SELECT opened_at,projection FROM account_books '
                                                       'WHERE account_id=?', (account_id,)).fetchone()
            posted_batch_id, = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM account_batches WHERE account_id=? AND status='posted'",
                (account_id,)).fetchone()
            book = Projection.model_validate_json(projection)
            cycles = service.cycle_facts(conn, account_id)
            book_snapshot = nav._book(conn, account_id)
            codes = sorted(book.positions.keys() | set(candidate_codes))
            database, = conn.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()

        history = market.CloseHistory()
        days = trading_days(opened, now, history)
        close_day = max(days)
        close_time = now if close_day == now.date() else datetime.combine(close_day, time.max, db.SHANGHAI)
        quotes, industry = market.fetch_monitor_price_quotes(codes, industry_cache_path(Path(database).parent),
                                                              quote_day=close_day.isoformat())
        industries = industry.value if industry is not None and industry.status == 'ok' and industry.value else {}
        halted = market.session_halts(close_day.strftime('%Y%m%d'))
        confirmed = halted or set()
        corporate_actions: dict[str, list[date]] = defaultdict(list)
        for event in book_snapshot[2]:
            if event.kind in ('adjustment', 'dividend') and event.code:
                corporate_actions[event.code].append(event.occurred_at.astimezone(db.SHANGHAI).date())
        holdings = {}
        holding_names = {}
        for facts in cycles:
            cycle = facts.cycle
            if cycle.exit_date is not None:
                continue
            code = cycle.code
            holding_names[code] = cycle.name
            quote = market.holding_quote(code, quotes[code], close_time, close_day.isoformat(),
                                         halted_today=code in confirmed,
                                         corporate_actions=corporate_actions[code])
            if quote is None:
                raise ValueError(f'{code} 缺少有效收盘价，无法冻结资金快照')
            shares = book.positions[code]
            benchmark = code == domain.BENCHMARK  # quasi-cash sleeve: no framework or stop line
            baseline = facts.analysis.policy_baseline
            basis = monitor_engine.cycle_risk_basis(facts)
            if not benchmark and (baseline is None or basis.stop_loss_20 is None):
                raise ValueError(f'{code} 的持仓投影缺少框架或第二档参考止损线')
            holdings[code] = PricedHolding(shares=shares, sellable_shares=shares if quote.suspended is False else 0,
                                           suspended=quote.suspended, adds_paused=facts.analysis.adds_paused, close=Decimal(str(quote.price)),
                                           framework=None if benchmark else baseline.framework,
                                           stop_loss_15=None if benchmark else basis.stop_loss_15,
                                           stop_loss_20=None if benchmark else basis.stop_loss_20,
                                           active_theses=tuple(dict(version=t.version, l1=t.l1, l2=t.l2)
                                                               for t in facts.analysis.theses if t.status == 'active'))
        candidates = {}
        for code in sorted(set(candidate_codes) - holdings.keys()):
            if quotes[code] is None:  # No historical price lookup for a prospective buy.
                continue
            quote = market.holding_quote(code, quotes[code], close_time, close_day.isoformat(),
                                         halted_today=code in confirmed, allow_fallback=False)
            if quote is not None and quote.suspended is False:
                candidates[code] = Decimal(str(quote.price))
        candidate_industries = {code: industries[code] for code in candidates if code in industries}
        assets = book.cash + sum(h.shares * h.close for h in holdings.values())
        high = nav.pool_high_water(*book_snapshot, trading_days=days, total_assets=assets, history=history)
        trend = benchmark_returns(history, days)
        breadth = market_breadth(close_day, halted)

        with db.transaction(conn, immediate=False):
            current, _ = service._active(conn)
            refreshed_as_of = datetime.fromisoformat(db.now())
            if (current['id'] != activation['id'] or service.watermarks(conn) != watermarks
                    or refreshed_as_of.date() != now.date()):
                if attempt == 0:
                    continue
                raise ValueError('冻结资金快照期间账户账本、持仓、自然日或生效政策发生变化，已中止')
            reports = [row[0] for code in sorted(holdings)
                       for row in conn.execute(research_queries.LATEST_FORMAL_REPORT_ID, (code,))]
            monitor = account_view.current_monitor(conn, watermarks=watermarks, activation=current)
        refs = dict(report_ids=reports, monitor_evaluation_ids=[monitor['id']] if monitor is not None else [])
        policy = monitor.snapshot if monitor is not None else None
        return FrozenSnapshot(close_day=close_day, holding_names=holding_names, candidate_industries=candidate_industries,
                              watermarks=watermarks, monitor=policy, review_items=_review_items(holdings, policy),
                              as_of=refreshed_as_of, account_scope=scope, cash=book.cash, posted_batch_id=posted_batch_id,
                              total_assets=assets, holdings=holdings, candidate_closes=candidates,
                              pool_high_water=high, csi800_total_return_pct=trend, market_breadth=breadth,
                              pool_drawdown=high - assets, identity=activation['identity'],
                              activation_id=activation['id'], evidence_refs=refs)
