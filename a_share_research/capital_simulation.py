"""Daily, fee-inclusive attribution for one frozen capital recommendation."""
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import TypeAdapter

from a_share_research.core import boards, trading_costs
from a_share_research.core.market_data import months_after
from a_share_research.policy import domain
from a_share_research.policy.domain import BENCHMARK

CENT = Decimal('0.01')


@dataclass(frozen=True)
class Quote:
    open: Decimal | None
    close: Decimal | None
    adj: Decimal | None
    up_limit: Decimal | None
    down_limit: Decimal | None
    previous_adj: Decimal | None
    limit_down_locked: bool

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


def _mark(day: str, adopt: Decimal, hold: Decimal) -> dict:
    return dict(date=day, adopt_assets=str(adopt), hold_assets=str(hold), difference=str(adopt - hold))


def start(record: dict, close_day: str) -> dict:
    snapshot = record['snapshot']
    positions = {c: Position(h['shares'], Decimal(h['shares']), Decimal(h['close']),
                             None if c == BENCHMARK else Decimal(h['stop_loss_20']), 'clear')
                 for c, h in snapshot['holdings'].items()}
    path = Portfolio(Decimal(snapshot['cash']), Decimal(0), positions)
    proposals = [(i, change['valid_until'], leg) for i, change in enumerate(record['proposal']['changes'])
                 for leg in change['legs']]
    frameworks = {c: h['framework'] for c, h in snapshot['holdings'].items()}
    legs = []
    for ruling in record['ruling']['legs']:  # Host order is sales first, then purchases.
        if not ruling['executed_shares']:
            continue
        index, code, side = ruling['index'], ruling['code'], ruling['side']
        change, until, proposal = proposals[index]
        if side == 'buy' and code not in frameworks and code != BENCHMARK:
            frameworks[code] = proposal['framework']
        legs.append(dict(index=index, change=change, code=code, side=side, shares=ruling['executed_shares'],
                         framework=frameworks[code] if side == 'buy' and code != BENCHMARK else None,
                         committed_cash=str(-Decimal(str(ruling['cash_delta']))) if side == 'buy' else '0',
                         valid_until=until, status='pending', reason=None))
    assets = Decimal(snapshot['total_assets']).quantize(CENT)
    return dict(paths={name: _PATH.dump_python(path, mode='json') for name in ('adopt', 'hold')},
                result=dict(legs=legs, trades=[], first_fill=None, finished=False,
                            mark=_mark(close_day, assets, assets), checkpoints={}))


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


class _Session:
    """One book's opening auction. The public step only mutates these local copies."""

    def __init__(self, name, path, day, quotes, slippage, result):
        self.name, self.path, self.day = name, path, day
        self.quotes, self.slippage, self.result = quotes, slippage, result

    def trade(self, code: str, side: trading_costs.Side, shares: int, source: str,
              framework: str | None = None) -> dict[str, Any]:
        q = self.quotes[code]
        if q.open is None or q.close is None:
            raise ValueError(f'{code} 缺少开盘价或收盘价，无法模拟成交')
        fill = trading_costs.settle(side, code, shares, q.open, self.slippage)
        price, delta = fill.fill_price, fill.cash_delta
        self.path.cash += delta
        if side == 'sell':
            p = self.path.positions[code]
            units = p.units * shares / p.shares
            # Realize the monthly marks' reinvested distributions on the disposed fraction.
            self.path.realized_adjustment += (units - shares) * q.open
            p.shares -= shares
            p.units -= units
            if not p.shares:
                del self.path.positions[code]
        else:
            if code not in self.path.positions:
                self.path.positions[code] = Position(0, Decimal(0), q.close, None, 'clear')
            p = self.path.positions[code]
            if code != BENCHMARK:
                if framework is None:
                    raise ValueError(f'{code} 缺少止损框架，无法计算买入止损线')
                second = domain.get_stop_loss_pct(domain.FRAMEWORK_ALIASES[framework])[1]
                stop = domain.stop_price(price, second)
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

    def release_benchmark(self, need: Decimal) -> None:
        """Sell the fewest benchmark lots whose net proceeds cover a cash shortfall."""
        if need <= 0 or BENCHMARK not in self.path.positions or self.quotes[BENCHMARK].blocked('sell'):
            return
        open_price = self.quotes[BENCHMARK].open
        if open_price is None:
            return
        price = trading_costs.fill_price('sell', open_price, self.slippage)
        shares = self.path.positions[BENCHMARK].shares
        if (sale := trading_costs.covering_sale(BENCHMARK, need, shares, price)) is not None:
            self.trade(BENCHMARK, 'sell', sale, 'benchmark')
        elif self.path.cash < 0:
            # Withdrawals are external facts even when the entire benchmark sleeve is insufficient.
            self.trade(BENCHMARK, 'sell', shares, 'benchmark')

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
        side, code, shares = leg['side'], leg['code'], leg['shares']
        q = self.quotes[code]
        reason = q.blocked(side)
        if reason is None and side == 'sell':
            if code not in self.path.positions or self.path.positions[code].shares < shares:
                reason = '止损减仓后可卖股数不足'
        if reason is None and side == 'buy':
            assert q.open is not None  # blocked() rejects a suspended open.
            cost = -trading_costs.settle('buy', code, shares, q.open, self.slippage).cash_delta
            if code != BENCHMARK:
                self.release_benchmark(cost - self.path.cash)
            if self.path.cash < cost:
                reason = '现金不足'
        leg['reason'] = reason
        if reason is None:
            trade = self.trade(code, side, shares, 'recommendation', leg['framework'])
            leg.update(status='filled', **{k: trade[k] for k in ('date', 'price', 'cash_delta')})
            if self.result['first_fill'] is None:
                self.result['first_fill'] = self.day
        elif self.day == leg['valid_until']:
            leg['status'] = 'unfilled'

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
