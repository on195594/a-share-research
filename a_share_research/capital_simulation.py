"""Daily, fee-inclusive attribution for one frozen capital recommendation."""
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import TypeAdapter

from a_share_research import capital_recommendations
from a_share_research.core import boards, trading_costs
from a_share_research.core.market_data import months_after
from a_share_research.policy import domain
from a_share_research.policy.domain import BENCHMARK

CENT = Decimal('0.01')
# Second stops in force for every ruling saved before it froze its own ratio. Never follow later framework changes.
_UNFROZEN_SECOND_STOPS = {'A通用': '0.8', 'B银行': '0.82', 'C资源': '0.75', 'D公用': '0.82', 'E消费': '0.8', 'F科技': '0.72'}


@dataclass(frozen=True)
class Quote:
    open: Decimal | None
    close: Decimal | None
    adj: Decimal | None
    up_limit: Decimal | None
    down_limit: Decimal | None
    previous_adj: Decimal | None
    limit_down_locked: bool
    high: Decimal | None = None
    low: Decimal | None = None

    def blocked(self, side: trading_costs.Side) -> str | None:
        if self.open is None:
            return '停牌'
        if self.up_limit is None or self.down_limit is None or self.close is None or self.adj is None:
            raise ValueError('非停牌行情缺少涨跌停价、收盘价或复权因子')
        if side == 'sell' and self.open <= self.down_limit:
            return '开盘跌停卖不出'
        if side == 'buy' and self.open >= self.up_limit:
            return '开盘涨停买不进'
        return None


@dataclass
class Position:
    shares: int
    units: Decimal      # Total-return shares, including the reinvested distribution component.
    close: Decimal
    stop: Decimal | None
    signal: str         # clear -> deferred (P3) or sell -> executed until recovery.


@dataclass
class Portfolio:
    cash: Decimal
    realized_adjustment: Decimal
    positions: dict[str, Position]

    def assets(self) -> Decimal:
        return (self.cash + self.realized_adjustment + sum(p.units * p.close for p in self.positions.values())).quantize(CENT)


_PATH = TypeAdapter(Portfolio)


_ORDER_PRICES = ('limit_price', 'worst_price', 'review_price')


def _mark(day: str, adopt: Decimal, hold: Decimal) -> dict:
    return dict(date=day, adopt_assets=str(adopt), hold_assets=str(hold), difference=str(adopt - hold))


def start(record: dict, close_day: str) -> dict:
    snapshot = record['snapshot']
    positions = {c: Position(h['shares'], Decimal(h['shares']), Decimal(h['close']),
                             None if c == BENCHMARK else Decimal(h['stop_loss_20']), 'clear')
                 for c, h in snapshot['holdings'].items()}
    path = Portfolio(Decimal(snapshot['cash']), Decimal(0), positions)
    legs = [
        dict(index=leg.index, change=leg.change, code=leg.code, side=leg.side, shares=leg.shares,
             framework=leg.framework, second_stop_ratio=leg.second_stop_ratio,
             committed_cash=str(-leg.cash_delta) if leg.side == 'buy' else '0',
             valid_until=leg.valid_until, status='pending', reason=None)
        | ({} if leg.order is None else dict(order={k: str(v) for k in _ORDER_PRICES if (v := leg.order.get(k)) is not None}))
        for leg in capital_recommendations.executable_legs(record)
    ]
    assets = Decimal(snapshot['total_assets']).quantize(CENT)
    return dict(paths={name: _PATH.dump_python(path, mode='json') for name in ('adopt', 'hold')},
                result=dict(legs=legs, trades=[], first_fill=None, finished=False,
                            mark=_mark(close_day, assets, assets), checkpoints={}))


def contributions(state: dict) -> dict:
    """Split the latest difference by security, with each closing price; both paths start from one book.

    Distributions realized on sold shares are kept for the path as a whole, so they are a separate part.
    """
    amounts, closes = defaultdict(Decimal), {}
    paths = {name: _PATH.validate_python(raw) for name, raw in state['paths'].items()}
    for name, sign in (('adopt', 1), ('hold', -1)):
        for code, position in paths[name].positions.items():
            amounts[code] += sign * position.units * position.close
            closes[code] = position.close
    for trade in state['result']['trades']:
        amounts[trade['code']] += (1 if trade['path'] == 'adopt' else -1) * Decimal(trade['cash_delta'])
    return dict(by_code=dict(amounts), closes=closes,
                distributions=paths['adopt'].realized_adjustment - paths['hold'].realized_adjustment)


def _compared(leg: dict, day: str) -> bool:
    return 'peers' in leg and (leg['status'] == 'filled' or leg['status'] == 'pending' and day <= leg['valid_until'])


def needed_codes(state: dict, day: str) -> set[str]:
    legs = state['result']['legs']
    return ({BENCHMARK} | {c for p in state['paths'].values() for c in p['positions']}
            | {leg['code'] for leg in legs if leg['status'] == 'pending' and day <= leg['valid_until']}
            | {c for leg in legs if _compared(leg, day) for c in leg['peers']['pool'] + leg['peers']['top']})


RATIO = Decimal('0.0001')


def _selection(leg: dict[str, Any], day: str, quotes: dict[str, Quote]) -> None:
    """Gross total return of a bought stock against equal-weight frozen screening seats from its fill open."""
    peers = leg['peers']
    if 'selection' not in leg:
        if leg['status'] != 'filled' or leg['date'] != day:
            return
        # Seats that could not be bought at that open stay in cash, as in the batch simulation.
        base: dict[str, str | None] = {}
        for c in dict.fromkeys([leg['code'], *peers['pool'], *peers['top']]):
            q = quotes[c]
            if q.blocked('buy') or q.open is None or q.adj is None:
                base[c] = None
            else:
                base[c] = str(q.open * q.adj)
        leg['selection'] = dict(date=day, base=base, ratios={}, checkpoints={})
    selection: dict[str, Any] = leg['selection']
    base_map: dict[str, str | None] = selection['base']
    ratios: dict[str, str] = selection['ratios']
    for code, entry_base in base_map.items():
        q = quotes[code]
        if entry_base is None:
            ratios[code] = '1'
        elif q.close is not None and q.adj is not None:  # A halted seat keeps its last valuation.
            ratios[code] = str(q.close * q.adj / Decimal(entry_base))

    def mean(codes: list[str]) -> Decimal:
        total = sum((Decimal(ratios[c]) for c in codes), Decimal(0))
        return (total / len(codes) - Decimal(1)).quantize(RATIO)

    stock, pool = mean([leg['code']]), mean(peers['pool'])
    selection['mark'] = dict(date=day, stock=str(stock), pool=str(pool), top=str(mean(peers['top'])),
                             excess=str(stock - pool))
    _checkpoint(selection, day, selection['date'])


def _checkpoint(result, day, origin):
    for months in (3, 6, 12):
        key = f'{months}m'
        if key not in result['checkpoints'] and day.replace('-', '') >= months_after(origin.replace('-', ''), months):
            result['checkpoints'][key] = result['mark']


def _signal(p: Position, q: Quote, limit_down_count: int | None):
    if p.stop is None or q.close is None or p.signal == 'sell':
        return
    if p.signal == 'deferred' and q.limit_down_locked:
        return
    if p.close > p.stop:
        p.signal = 'clear'
    elif p.signal == 'clear':
        if limit_down_count is None:
            raise ValueError('全市场有效跌停数覆盖不足，无法判定第二档止损 P3 门禁')
        if limit_down_count > 500:
            p.signal = 'deferred'
        elif not q.limit_down_locked:
            p.signal = 'sell'
    elif p.signal != 'executed' and not q.limit_down_locked:
        # Subsequent closing observations are at least 24h after the original P3 deferral.
        p.signal = 'sell'


def seed_stops(state: dict, quotes: dict[str, Quote], limit_down_count: int | None) -> dict:
    paths = {name: _PATH.validate_python(raw) for name, raw in state['paths'].items()}
    for path in paths.values():
        for code, position in path.positions.items():
            if position.stop is not None and position.close <= position.stop:
                _signal(position, quotes[code], limit_down_count)
    return state | dict(paths={name: _PATH.dump_python(path, mode='json') for name, path in paths.items()})


def _half(code: str, shares: int) -> int:
    board = boards.board(code)
    if board in ('STAR', 'BSE'):
        return min(shares, max(boards.minimum(code), shares // 2))
    lots = max(1, (shares + 100) // 200)
    return min(shares, lots * 100)


def _second_stop(leg: dict[str, Any]) -> Decimal | None:
    """The stop ratio the leg was ruled under, not the one current code would give its framework."""
    if (ratio := leg.get('second_stop_ratio')) is not None:
        return Decimal(ratio)
    framework = leg['framework']
    return None if framework is None else Decimal(_UNFROZEN_SECOND_STOPS[domain.FRAMEWORK_ALIASES[framework]])


class _Session:
    """One book's opening auction. The public step only mutates these local copies."""

    def __init__(self, name, path, day, quotes, slippage, result):
        self.name, self.path, self.day = name, path, day
        self.quotes, self.slippage, self.result = quotes, slippage, result

    def trade(self, code: str, side: trading_costs.Side, shares: int, source: str,
              second_stop: Decimal | None = None, at: Decimal | None = None) -> dict[str, Any]:
        """Fill at the slipped open, or at the exact price ``at``."""
        q = self.quotes[code]
        if q.open is None or q.close is None:
            raise ValueError(f'{code} 缺少开盘价或收盘价，无法模拟成交')
        reference = q.open if at is None else at
        fill = trading_costs.settle(side, code, shares, reference, self.slippage if at is None else Decimal(0))
        price, delta = fill.fill_price, fill.cash_delta
        self.path.cash += delta
        if side == 'sell':
            p = self.path.positions[code]
            units = p.units * shares / p.shares
            # Realize the monthly marks' reinvested distributions on the disposed fraction.
            self.path.realized_adjustment += (units - shares) * reference
            p.shares -= shares
            p.units -= units
            if not p.shares:
                del self.path.positions[code]
        else:
            if code not in self.path.positions:
                self.path.positions[code] = Position(0, Decimal(0), q.close, None, 'clear')
            p = self.path.positions[code]
            if code != BENCHMARK:
                if second_stop is None:
                    raise ValueError(f'{code} 缺少第二档止损比例，无法计算买入止损线')
                stop = domain.stop_price(price, second_stop)
                combined = stop * shares
                if p.shares:
                    if p.stop is None:
                        raise ValueError(f'{code} 持仓缺少第二档止损线')
                    combined += p.stop * p.shares
                p.stop = combined / (shares + p.shares)
            p.shares += shares
            p.units += shares
        trade = dict(path=self.name, source=source, date=self.day, side=side, code=code,
                     shares=shares, price=str(price), cash_delta=str(delta))
        self.result['trades'].append(trade)
        return trade

    def release_benchmark(self, need: Decimal, *, late: bool = False) -> None:
        """Sell the fewest benchmark lots whose net proceeds cover a cash shortfall, after the open at its close."""
        if need <= 0 or BENCHMARK not in self.path.positions or self.quotes[BENCHMARK].blocked('sell'):
            return
        reference = self.quotes[BENCHMARK].close if late else self.quotes[BENCHMARK].open
        if reference is None:
            return
        price = trading_costs.fill_price('sell', reference, self.slippage)
        at = price if late else None
        shares = self.path.positions[BENCHMARK].shares
        if (sale := trading_costs.covering_sale(BENCHMARK, need, shares, price)) is not None:
            self.trade(BENCHMARK, 'sell', sale, 'benchmark', at=at)
        elif self.path.cash < 0:
            # Withdrawals are external facts even when the entire benchmark sleeve is insufficient.
            self.trade(BENCHMARK, 'sell', shares, 'benchmark', at=at)

    def stops(self):
        for code, p in list(self.path.positions.items()):
            if p.signal == 'sell' and not self.quotes[code].blocked('sell'):
                p.signal = 'executed'
                self.trade(code, 'sell', _half(code, p.shares), 'stop')

    def recommendation(self, leg):
        if leg['status'] != 'pending':
            return
        if self.day > leg['valid_until']:
            leg['status'] = 'unfilled'
            if leg['reason'] is None:
                leg['reason'] = '有效期内无交易日'
            return
        q = self.quotes[leg['code']]
        reason, at = q.blocked(leg['side']), None
        if reason is None and 'order' in leg:
            reason, at = self._order_price(leg, q.open)
        self._fill(leg, reason, at)
        if leg['status'] == 'pending' and self.day == leg['valid_until'] and 'order' not in leg:
            leg['status'] = 'unfilled'

    def _order_price(self, leg, reference, *, chase: bool = False) -> tuple[str | None, Decimal | None]:
        """What an order does at this market price: why it waits, or its slipped fill inside the order's own limit."""
        order, side = leg['order'], leg['side']
        bound = Decimal(order['limit_price'])
        if side == 'buy' and reference <= Decimal(order['review_price']):
            return '跌到复核价，暂停买入', None
        if chase:
            bound = Decimal(order['worst_price']) if 'worst_price' in order else None
        price = trading_costs.fill_price(side, reference, self.slippage)
        if bound is None:
            return None, price
        if side == 'buy':
            return ('高于最高追价' if chase else '未到挂单价', None) if reference > bound else (None, min(price, bound))
        return ('低于最低接受价' if chase else '未到挂单价', None) if reference < bound else (None, max(price, bound))

    def work_orders(self, legs) -> None:
        """Follow unfilled orders after the open: a touch fills at the limit, then the close is the last chance.

        Daily bars do not order events within a session. Buys are tried on a touch before sales, so they never spend
        money a sale had not raised yet; at the close sales come first. A buy that opens at its review price is left
        for the owner to check that day.
        """
        open_orders = [leg for leg in legs if 'order' in leg and leg['status'] == 'pending' and self.day <= leg['valid_until']]
        live = [leg for leg in open_orders if self.quotes[leg['code']].open is not None
                and not (leg['side'] == 'buy' and self.quotes[leg['code']].open <= Decimal(leg['order']['review_price']))]
        for leg in sorted(live, key=lambda leg: leg['side'] == 'sell'):
            q, limit = self.quotes[leg['code']], Decimal(leg['order']['limit_price'])
            if q.high is None or q.low is None:
                raise ValueError(f"{leg['code']} 缺少最高价或最低价，无法模拟挂单")
            # Trading only at the limit does not prove this order's place in the queue was reached.
            if q.low < limit if leg['side'] == 'buy' else q.high > limit:
                self._fill(leg, None, limit, late=True)
        for leg in sorted(live, key=lambda leg: leg['side'] == 'buy'):
            if leg['status'] != 'pending':
                continue
            q = self.quotes[leg['code']]
            locked = q.close >= q.up_limit if leg['side'] == 'buy' else q.close <= q.down_limit
            reason, at = ('收盘涨跌停，未能成交', None) if locked else self._order_price(leg, q.close, chase=True)
            self._fill(leg, reason, at, late=True)
        for leg in open_orders:
            if leg['status'] == 'pending' and self.day == leg['valid_until']:
                leg['status'] = 'unfilled'

    def _fill(self, leg, reason: str | None, at: Decimal | None, *, late: bool = False) -> None:
        side, code, shares = leg['side'], leg['code'], leg['shares']
        q = self.quotes[code]
        if reason is None and side == 'sell':
            if code not in self.path.positions or self.path.positions[code].shares < shares:
                reason = '止损减仓后可卖股数不足'
        if reason is None and side == 'buy':
            assert q.open is not None  # blocked() rejects a suspended open.
            cost = -trading_costs.settle('buy', code, shares, q.open if at is None else at,
                                         self.slippage if at is None else Decimal(0)).cash_delta
            if code != BENCHMARK:
                self.release_benchmark(cost - self.path.cash, late=late)
            if self.path.cash < cost:
                reason = '现金不足'
        leg['reason'] = reason
        if reason is None:
            trade = self.trade(code, side, shares, 'recommendation', _second_stop(leg), at=at)
            leg.update(status='filled', **{k: trade[k] for k in ('date', 'price', 'cash_delta')})
            if self.result['first_fill'] is None:
                self.result['first_fill'] = self.day

    def park(self, reserved: Decimal) -> None:
        q = self.quotes[BENCHMARK]
        idle = self.path.cash - reserved
        if idle <= 0 or q.blocked('buy') or q.open is None:
            return
        price = trading_costs.fill_price('buy', q.open, self.slippage)
        shares = trading_costs.max_buy_shares(BENCHMARK, idle, price)
        if shares:
            self.trade(BENCHMARK, 'buy', shares, 'benchmark')


def _reserved(legs):
    # Keep each change's net sale proceeds in cash. A live buy earmarks its adjudicated outlay.
    proceeds = defaultdict(Decimal)
    commitments = defaultdict(Decimal)
    for leg in legs:
        if leg['status'] == 'filled':
            proceeds[leg['change']] += Decimal(leg['cash_delta'])
        elif leg['status'] == 'pending':
            commitments[leg['change']] += Decimal(leg['committed_cash'])
    return sum(max(proceeds[key], commitments[key]) for key in proceeds.keys() | commitments.keys())


def advance(state: dict, day: str, quotes: dict[str, Quote], flow_at_open: Decimal, flow_after_open: Decimal,
            slippage_bps: Decimal, limit_down_count: int | None) -> dict:
    """Apply one subsequent exchange session, in order, to a previously committed state."""
    result = deepcopy(state['result'])
    for leg in result['legs']:
        # The exchange shifts its reference price on an ex-date, and so must an order priced before it.
        if leg['status'] == 'pending' and 'order' in leg and day <= leg['valid_until']:
            q = quotes[leg['code']]
            if q.adj is not None and q.previous_adj is not None and q.adj != q.previous_adj:
                leg['order'] = {k: str(Decimal(v) * q.previous_adj / q.adj) for k, v in leg['order'].items()}
    paths = {}
    for name, raw in state['paths'].items():
        path = _PATH.validate_python(raw)
        paths[name] = path
        for code, p in path.positions.items():
            q = quotes[code]
            if q.close is not None:
                if q.adj is None or q.previous_adj is None:
                    raise ValueError(f'{code} 缺少复权因子，无法推进模拟估值')
                ratio = q.adj / q.previous_adj
                p.units *= ratio
                if p.stop is not None:
                    p.stop /= ratio
                p.close = q.close
        path.cash += flow_at_open
        auction = _Session(name, path, day, quotes, slippage_bps, result)
        auction.stops()
        if name == 'adopt':
            for leg in result['legs']:
                auction.recommendation(leg)
        auction.release_benchmark(-path.cash)
        auction.park(_reserved(result['legs']) if name == 'adopt' else Decimal(0))
        if name == 'adopt':
            auction.work_orders(result['legs'])
        path.cash += flow_after_open
        for code, p in path.positions.items():
            _signal(p, quotes[code], limit_down_count)

    for leg in result['legs']:
        if 'peers' in leg:
            _selection(leg, day, quotes)
    mark = _mark(day, paths['adopt'].assets(), paths['hold'].assets())
    result['mark'] = mark
    if result['first_fill'] is None:
        result['finished'] = all(leg['status'] == 'unfilled' for leg in result['legs'])
    else:
        _checkpoint(result, day, result['first_fill'])
        result['finished'] = '12m' in result['checkpoints']
    return state | dict(paths={name: _PATH.dump_python(path, mode='json') for name, path in paths.items()}, result=result)
