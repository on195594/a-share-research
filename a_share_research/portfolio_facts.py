"""Independent, point-in-time portfolio valuation. No policy, research or page projections."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
import json
from time import sleep

from pydantic import BaseModel, ConfigDict

from a_share_research import db, market
from a_share_research.account import ledger, nav
from a_share_research.account.reconciliation import Event, Opening, cash_change, project
from a_share_research.core.account_nav import Valuation
from a_share_research.core.market_data import MarketDataError

ZERO = Decimal(0)


@dataclass(frozen=True)
class Book:
    opened_at: datetime
    opening: Opening
    events: list[Event]
    current: Opening
    costs: dict[str, Decimal]
    posted_at: str
    unposted: bool


def read_book(conn, account: str) -> Book:
    """Read in the same snapshot as verified_bound_account, before doing network I/O."""
    opened, opening, events = nav._book(conn, account)
    current, cost, posted, unposted = conn.execute("""
        SELECT b.projection,p.projection,
               coalesce((SELECT created_at FROM account_batches WHERE account_id=b.account_id AND status='posted'
                         ORDER BY id DESC LIMIT 1),b.created_at),
               (SELECT status!='posted' FROM account_batches WHERE account_id=b.account_id ORDER BY id DESC LIMIT 1)
        FROM account_books b JOIN account_position_books p USING(account_id) WHERE b.account_id=?
    """, (account,)).fetchone()
    costs = {c['code']: Decimal(c['cost_price']) for c in json.loads(cost)['cycles'] if c['shares']}
    return Book(opened, opening, events, Opening.model_validate_json(current), costs, posted, bool(unposted))


class Line(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    code: str
    shares: int
    cost: Decimal | None
    price: Decimal | None
    quote_at: str | None
    source: str
    value: Decimal | None
    floating: Decimal | None
    contribution: Decimal | None
    weight_pct: Decimal | None = None
    contribution_pp: Decimal | None = None


class Facts(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    posted_at: str
    unposted: bool
    captured_at: str
    session: str
    lines: list[Line]
    cash: Decimal
    assets: Decimal | None
    cash_pct: Decimal | None
    gain: Decimal | None
    account_income: Decimal | None
    gaps: list[str]

    def report(self) -> dict:
        times = sorted(line.quote_at for line in self.lines if line.quote_at)
        return self.model_dump(mode='json') | dict(quoted=len(times), held=sum(bool(line.shares) for line in self.lines),
                                                   first_quote=times[0] if times else None,
                                                   last_quote=times[-1] if times else None)

    def model_input(self) -> dict:
        return dict(session=self.session, captured_at=self.captured_at, cash_pct=None if self.cash_pct is None else str(self.cash_pct),
                    gaps=self.gaps,
                    unposted=self.unposted, positions=[line.model_dump(mode='json', include={
                        'code', 'cost', 'price', 'quote_at', 'source', 'weight_pct', 'contribution_pp',
                    }) | {'held': bool(line.shares)} for line in self.lines])


def _quote_batch(codes, halts):
    """Wait at most once for a small clock lead; never advance the valuation clock ourselves."""
    raw = market.fetch_current_price_quotes(codes) if codes else {}
    received = datetime.fromisoformat(db.now()).astimezone(db.SHANGHAI)
    quotes, gaps = {}, {}
    wait = 0
    for code in codes:
        if halts is not None and code in halts:
            continue
        q = raw.get(code)
        if q is None:
            gaps[code] = '未收到有效报价'
        elif q.suspended or (halts is None and q.suspended is not False):
            gaps[code] = '停牌或无法确认交易状态'
        elif not (as_of := q.quote_as_of) or not market.holding_quote(code, q, received):
            gaps[code] = '报价冲突、日期或价格无效'
        else:
            # Sina fields 30/31 are the source timestamp, not proof of a trade.
            stamp = datetime.fromisoformat(as_of).replace(tzinfo=db.SHANGHAI)
            quotes[code] = (q, stamp)
            lead = (stamp - received).total_seconds()
            if 0 < lead <= 8:
                wait = max(wait, lead)
    captured = received
    if wait:
        sleep(wait)
        captured = datetime.fromisoformat(db.now()).astimezone(db.SHANGHAI)
    valid = {}
    for code, (q, stamp) in quotes.items():
        if reason := _time_gap(stamp, captured):
            gaps[code] = reason
        else:
            valid[code] = q
    return captured, valid, gaps


def _time_gap(stamp, captured):
    if stamp > captured:
        return f'报价比采价时间超前 {(stamp - captured).total_seconds():g} 秒，请核对服务器时钟'
    if stamp.time() >= time(15):
        return None  # A same-day closing quote does not age during the evening.
    morning = captured.time() < time(13)
    if stamp.time() < (time(9, 30) if morning else time(13)):
        return '报价不在当前交易时段'
    if time(11, 30) <= captured.time() < time(13):
        captured = captured.replace(hour=11, minute=30, second=0, microsecond=0)
        if (stamp - captured).total_seconds() > 5:
            return '报价晚于上午收盘容差'
    if (captured - stamp).total_seconds() > 120:
        return '报价已过期（超过 120 秒）'
    return None


def _closing_day(history, code, closes, day, actions):
    if day in closes:
        return day
    # Only a confirmed halt can carry an older bar, and not across a dividend or split.
    on = max((d for d in closes if d < day), default=None)
    if not on or any(on < d <= day for d in actions):
        return None
    try:
        return on if day in history.suspended(code, day, day) else None
    except MarketDataError:
        return None


def _pct(amount, base):
    if amount is None or not base:
        return None
    return (amount * 100 / base).quantize(Decimal('0.0001'))


def capture(book: Book) -> Facts:
    history = market.CloseHistory()
    now = datetime.fromisoformat(db.now()).astimezone(db.SHANGHAI)
    today = now.date()
    with nav.ledger_market_errors():
        days = sorted(day for day in history.trading_days(today - timedelta(days=40), today)
                      if day < today or (day == today and now.time() >= time(9, 30)))
    if len(days) < 2:
        raise ledger.LedgerError('交易日历不完整，无法确认估值时段', 503)
    previous, day = days[-2:]
    live = day == today
    intraday = live and now.time() < time(15)
    close = datetime.combine(day, time(15), db.SHANGHAI)
    # The latest holdings and cost projection are inseparable. Never rewind just the prices.
    if not intraday and (book.opened_at > close or any(not nav.counts_at_close(e, close) for e in book.events)):
        raise ledger.LedgerError('账本有晚于最近收盘的变动，不能套用旧收盘价，请开盘后重新分析')
    prior_close = datetime.combine(previous, time(15), db.SHANGHAI)
    before = []
    corporate_actions = defaultdict(list)
    flows = income = ZERO
    movements: dict[str, Decimal] = defaultdict(Decimal)
    for event in book.events:
        if event.kind in ('adjustment', 'dividend'):
            corporate_actions[event.code].append(event.occurred_at.astimezone(db.SHANGHAI).date())
        if nav.counts_at_close(event, prior_close):
            before.append(event)
        elif event.code:
            movements[event.code] += cash_change(event)
        elif event.kind in ('deposit', 'withdrawal'):
            flows += nav._flow(event)
        else:
            income += cash_change(event)
    base = project(book.opening, before) if book.opened_at <= prior_close else None

    held = book.current.positions
    halts = market.session_halts(day.strftime('%Y%m%d')) if held else set()
    captured, quotes, quote_gaps = _quote_batch(sorted(held) if live else [], halts)
    if captured.date() != today or any(now.time() < t <= captured.time() for t in (time(9, 30), time(13), time(15))):
        raise ledger.LedgerError('采价跨越交易时段，请重新分析')
    if book.opened_at > captured or any(e.occurred_at > captured for e in book.events):
        raise ledger.LedgerError('账本含晚于采价时间的事件，请先核账')
    label = '午休' if time(11, 30) <= captured.time() < time(13) else '盘中'
    session = f"{day} {label if intraday else '收盘'}"
    gaps = [] if base else ['缺上一交易日收盘账本，无法计算当日盈亏']
    if live and halts is None:
        gaps.append('全天停牌清单不可用，仅采用行情源明确标为正常的当日报价')
    prior_assets = base.cash if base else None
    assets = book.current.cash
    lines = []
    for code in sorted(held.keys() | movements.keys() | (base.positions.keys() if base else set())):
        shares = held.get(code, 0)
        old_shares = base.positions.get(code, 0) if base else 0
        cost = book.costs[code] if shares else None
        price = stamp = None
        source = '已清仓' if not shares else '缺价'
        old_price = None
        halted = halts is not None and code in halts
        use_close = shares and (not live or halted)
        if old_shares or use_close:
            try:
                closes = history.closes(code, previous - nav.PRICE_LOOKBACK, previous if live or halted else day)
                actions = corporate_actions[code]
                prior_on = _closing_day(history, code, closes, previous, actions) if old_shares or halted else None
                if prior_on:
                    old_price = closes[prior_on]
                if use_close:
                    on = prior_on if halted else _closing_day(history, code, closes, day, actions)
                    if halted and any(d > previous for d in actions):
                        gaps.append(f'{code} 分红送转后不能沿用此前收盘价')
                    elif on:
                        price = closes[on]
                        stamp = f'{on}T15:00:00+08:00'
                        source = 'TuShare 收盘' if on == day else '全天停牌，沿用前收'
            except MarketDataError:
                gaps.append(f'{code} 收盘或停牌资料缺失')
        if q := quotes.get(code):
            price, stamp, source = Decimal(str(q.price)), q.quote_as_of + '+08:00', q.source
        value = price * shares if price is not None else (None if shares else ZERO)
        prior_value = old_price * old_shares if old_price is not None else (None if old_shares else ZERO)
        if prior_value is None:
            prior_assets = None
            gaps.append(f'{code} 缺上一交易日收盘价')
        elif prior_assets is not None:
            prior_assets += prior_value
        if value is None:
            assets = None
            gaps.append(f"{code} {quote_gaps.get(code, '缺少可用收盘价')}")
        elif assets is not None:
            assets += value
        contribution = (value - prior_value + movements[code]
                        if base and value is not None and prior_value is not None else None)
        lines.append(Line(code=code, shares=shares, cost=cost, price=price, quote_at=stamp, source=source,
                          value=value, floating=(price - cost) * shares if price is not None and cost is not None else None,
                          contribution=contribution))
    gain = None
    if assets is not None and prior_assets is not None:
        gain = Valuation(date=day, total_assets=assets, flow=flows).gain_since(
            Valuation(date=previous, total_assets=prior_assets))
        if gain != income + sum(line.contribution for line in lines if line.contribution is not None):
            raise ledger.LedgerError('逐股贡献未能与账户盈亏核对，请先核账')
    for line in lines:
        line.weight_pct = _pct(line.value, assets)
        line.contribution_pp = _pct(line.contribution, prior_assets)
    return Facts(posted_at=book.posted_at, unposted=book.unposted, captured_at=captured.isoformat(), session=session,
                 lines=lines, cash=book.current.cash, assets=assets, cash_pct=_pct(book.current.cash, assets),
                 gain=gain, account_income=income if base else None, gaps=gaps)
