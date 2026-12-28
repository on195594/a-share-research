"""Daily auction and close replay for inline fictional cash, holdings and bars."""
from copy import deepcopy
from decimal import Decimal as D

import pytest

from a_share_research import capital_simulation as sim
from a_share_research.core.trading_costs import cash_delta


A, B = '600991', '000992'
BASE, FIRST, SECOND, THIRD = '2026-11-27', '2026-11-30', '2026-12-01', '2026-12-02'


def quote(opened, close, *, upper=100, lower=1, adj=1, locked=False):
    return sim.Quote(None if opened is None else D(str(opened)), None if close is None else D(str(close)),
                     D(str(adj)), D(str(upper)), D(str(lower)), D(1), locked)


def rotation(orders, *, cash=0, stop='5', frozen=None):
    shares = 400
    labelled = [dict(code=c, side=s, shares=n, framework='A') for c, s, n in orders]
    legs = [dict(code=c, side=s, index=i, executed_shares=n, cash_delta=float(cash_delta(s, c, n, D(10))))
            for i, (c, s, n) in enumerate(orders)]
    if frozen is not None:
        legs = [leg | dict(second_stop_ratio=frozen) for leg in legs]
    rec = dict(snapshot=dict(cash=str(cash), total_assets=str(cash + shares * 10),
                             holdings={A: dict(shares=shares, close='10', framework='A', stop_loss_20=stop)}),
               proposal=dict(decision='change', changes=[dict(valid_until=SECOND, legs=labelled)]),
               ruling=dict(legs=sorted(legs, key=lambda leg: leg['side'] == 'buy')))
    return sim.start(rec, BASE)


def step(state, day, a, *, b=None, before=0, after=0, bps=0, down_count=0):
    quotes = {A: a, sim.BENCHMARK: quote(10, 10)}
    if b is not None:
        quotes[B] = b
    return sim.advance(state, day, quotes, D(before), D(after), D(bps), down_count)


def test_next_session_open_uses_adjudicated_shares_slippage_minimum_commission_and_preserves_sale_cash():
    state = rotation([(A, 'sell', 100)], cash=1200)
    original = deepcopy(state)
    out = step(state, FIRST, quote(11, 12), bps=10)
    assert state == original
    leg, = out['result']['legs']
    assert (leg['status'], leg['shares'], leg['date'], D(leg['price']), D(leg['cash_delta'])) == (
        'filled', 100, FIRST, D('10.989'), D('1093.34'))
    # Both invest the same original idle cash in the ETF. The recommended net sale stays in cash.
    funds = [t for t in out['result']['trades'] if t['source'] == 'benchmark']
    assert [(t['path'], t['shares']) for t in funds] == [('adopt', 100), ('hold', 100)]
    assert out['result']['mark']['difference'] == '-106.66'


def test_suspension_carries_mark_then_retries_at_next_tradable_open():
    state = rotation([(A, 'sell', 100)])
    out = step(state, FIRST, quote(None, None))
    leg, = out['result']['legs']
    assert (leg['status'], leg['reason'], out['result']['mark']['hold_assets']) == ('pending', '停牌', '4000.00')
    out = step(out, SECOND, quote(9, 9))
    leg, = out['result']['legs']
    assert (leg['date'], leg['price'], leg['status']) == (SECOND, '9', 'filled')


@pytest.mark.parametrize(('side', 'opening', 'reason'), [
    ('sell', quote(9, 9, lower=9), '开盘跌停卖不出'),
    ('buy', quote(11, 11, upper=11), '开盘涨停买不进')])
def test_limit_open_until_expiry_never_fills(side, opening, reason):
    state = rotation([(A, side, 100)], cash=1010)
    for day in (FIRST, SECOND):
        state = step(state, day, opening)
    leg, = state['result']['legs']
    assert (leg['status'], leg['reason']) == ('unfilled', reason)
    assert state['result']['finished'] and state['result']['first_fill'] is None
    assert state['result']['checkpoints'] == {}


def test_rotation_waits_for_actual_net_sale_and_cannot_spend_later_deposit_at_open():
    state = rotation([(B, 'buy', 100), (A, 'sell', 100)])
    day1 = step(state, FIRST, quote(10, 10), b=quote(10, 10), after=12)
    sell, buy = day1['result']['legs']
    assert (sell['status'], sell['cash_delta'], buy['status'], buy['reason']) == (
        'filled', '994.49', 'pending', '现金不足')
    assert day1['paths']['adopt']['cash'] == '1006.49'
    next_day = step(day1, SECOND, quote(10, 10), b=quote(10, 10))
    assert next_day['result']['legs'][1]['cash_delta'] == '-1005.01'
    assert next_day['paths']['adopt']['cash'] == '1.48'


def test_both_paths_apply_next_open_half_stop_once_per_breach():
    state = rotation([(A, 'sell', 200)], stop='8')
    triggered = step(state, FIRST, quote(10, 8))
    assert not any(t['source'] == 'stop' for t in triggered['result']['trades'])
    blocked = step(triggered, SECOND, quote(7, 7, lower=7, locked=True))
    filled = step(blocked, THIRD, quote(7.5, 7), bps=10)
    stops = [t for t in filled['result']['trades'] if t['source'] == 'stop']
    assert [(t['path'], t['date'], t['shares'], D(t['price']), D(t['cash_delta'])) for t in stops] == [
        ('adopt', THIRD, 100, D('7.4925'), D('743.87')), ('hold', THIRD, 200, D('7.4925'), D('1492.74'))]
    assert filled['paths']['hold']['positions'][A]['signal'] == 'executed'


def test_p3_deferral_requires_reconfirmation_after_a_tradable_close():
    state = rotation([(A, 'sell', 100)], stop='10.1')
    with pytest.raises(ValueError, match='P3'):
        sim.seed_stops(state, {A: quote(10, 10)}, None)
    state = sim.seed_stops(state, {A: quote(10, 10)}, 501)
    state = step(state, FIRST, quote(9, 9, lower=9, locked=True), down_count=None)
    assert state['paths']['hold']['positions'][A]['signal'] == 'deferred'
    state = step(state, SECOND, quote(10, 10), down_count=None)
    assert state['paths']['hold']['positions'][A]['signal'] == 'sell'
    state = step(state, THIRD, quote(11, 11))
    assert [(t['date'], t['shares']) for t in state['result']['trades'] if t['source'] == 'stop'] == [
        (THIRD, 200), (THIRD, 200)]


def test_flows_enter_both_books_and_adjusted_closes_include_distributions_once():
    state = rotation([(A, 'sell', 100)])
    day1 = step(state, FIRST, quote(10, 10), before=60, after=-15)
    assert day1['paths']['adopt']['cash'] == '1039.49' and day1['paths']['hold']['cash'] == '45'
    day2 = step(day1, SECOND, quote(8, 8, adj='1.25'), after=-20)
    assert day2['result']['mark'] == dict(date=SECOND, adopt_assets='4019.49', hold_assets='4025.00',
                                         difference='-5.51')


def test_same_auction_rotation_and_realized_adjustment_are_distinct_from_buying_power():
    # The ex-date adjustment preserves opening wealth but supplies no sale proceeds for an order.
    state = rotation([(B, 'buy', 100), (A, 'sell', 100)])
    day1 = step(state, FIRST, quote(8, 8, adj='1.25'), b=quote(8, 8))
    sell, buy = day1['result']['legs']
    assert sell['cash_delta'] == '794.59' and buy['reason'] == '现金不足'
    assert day1['paths']['adopt']['realized_adjustment'] == '200.00'
    assert day1['result']['mark']['difference'] == '-5.41'

    same_day = step(state, FIRST, quote(10, 10), b=quote(9, 9))
    assert [(t['code'], t['side'], t['cash_delta']) for t in same_day['result']['trades']] == [
        (A, 'sell', '994.49'), (B, 'buy', '-905.01')]
    assert same_day['paths']['adopt']['cash'] == '89.48'


def test_security_contributions_account_for_the_whole_difference():
    state = rotation([(A, 'sell', 100), (B, 'buy', 100)], cash=1000)
    state = step(state, FIRST, quote(8, 8, adj='1.25'), b=quote(8, 8))
    state = step(state, SECOND, quote(7, 6, adj='1.25'), b=quote(8, 11))
    parts = sim.contributions(state)
    assert sum(parts['by_code'].values()) + parts['distributions'] == D(state['result']['mark']['difference'])
    assert parts['by_code'][B] == D('294.99') and parts['closes'][B] == 11
    assert parts['distributions'] == 200


def test_external_withdrawal_releases_benchmark_without_liquidating_original_stocks():
    state = rotation([(A, 'sell', 100)], cash=2200)
    day1 = step(state, FIRST, quote(10, 10))
    day2 = step(day1, SECOND, quote(10, 10), before=-2500)
    closes = [t for t in day2['result']['trades'] if t['date'] == SECOND]
    assert [(t['path'], t['side'], t['shares']) for t in closes] == [
        ('adopt', 'sell', 200), ('hold', 'sell', 200)]
    assert day2['paths']['hold']['positions'][A]['shares'] == 400


def test_historical_buy_retains_its_frozen_comparison_from_fill_open():
    C = '600993'
    state = rotation([(B, 'buy', 100)], cash=5000)
    leg, = state['result']['legs']
    assert 'peers' not in leg
    leg['peers'] = dict(batch_id=3, group='Q20', pool=[B, C], top=[B])
    assert {B, C} <= sim.needed_codes(state, FIRST)
    # C cannot be bought at the fill open, so its seat stays in cash for the whole comparison.
    out = sim.advance(state, FIRST, {A: quote(10, 10), B: quote(10, 11, adj=2), C: quote(None, None),
                                     sim.BENCHMARK: quote(10, 10)}, D(0), D(0), D(0), 0)
    out = sim.advance(out, SECOND, {A: quote(10, 10), B: quote(11, 12, adj=2), C: quote(9, 9),
                                    sim.BENCHMARK: quote(10, 10)}, D(0), D(0), D(0), 0)
    leg, = out['result']['legs']
    assert leg['selection']['date'] == FIRST and leg['selection']['base'][C] is None
    assert leg['selection']['mark'] == dict(date=SECOND, stock='0.2000', pool='0.1000', top='0.2000', excess='0.1000')


def test_single_trade_cash_delta_matches_ledger_reconciliation_to_the_fen():
    from decimal import ROUND_HALF_UP
    from datetime import datetime
    from a_share_research.account.reconciliation import Event, Opening, project

    def cents(value: D) -> D:
        return value.quantize(D('0.01'), rounding=ROUND_HALF_UP)

    cases = [
        ('buy', 300, D('26.50')),   # Min 5 CNY commission + transfer fee
        ('buy', 2000, D('26.50')),  # Proportional commission + transfer fee
        ('sell', 300, D('26.50')),  # Min 5 CNY commission + transfer fee + stamp tax
        ('sell', 2000, D('26.50')), # Proportional commission + transfer fee + stamp tax
    ]
    for side, shares, price in cases:
        turnover = cents(shares * price)
        commission = max(D('5'), cents(turnover * D('0.00025')))
        transfer = cents(turnover * D('0.00001'))
        stamp = cents(turnover * D('0.0005')) if side == 'sell' else D('0')
        start_cash = D('100000.00')
        opening = Opening(positions={'601899': shares} if side == 'sell' else {}, cash=start_cash)
        event = Event(
            kind=side,
            code='601899',
            occurred_at=datetime.fromisoformat('2026-11-13T09:30:00+08:00'),
            shares=shares,
            price=price,
            fees=commission + transfer,
            tax=stamp,
        )
        projected = project(opening, [event])
        assert projected.cash - start_cash == cash_delta(side, '601899', shares, price)


def test_exchange_funds_pay_neither_stamp_duty_nor_transfer_fee():
    from a_share_research.core import trading_costs
    # 515800 at the 2026-12-04 close: 11,060 turnover pays only the 5-yuan minimum commission.
    assert cash_delta('sell', sim.BENCHMARK, 10000, D('1.106')) == D('11055.00')
    assert cash_delta('buy', sim.BENCHMARK, 10000, D('1.106')) == D('-11065.00')
    # A stock of the same turnover still pays 0.11 transfer fee and 5.53 stamp duty on the sale.
    assert cash_delta('sell', '600900', 100, D('110.60')) == D('11049.36')
    assert cash_delta('buy', '600900', 100, D('110.60')) == D('-11065.11')
    # Fewest whole lots whose proceeds cover the need; the whole holding when lots cannot.
    price = D('1.106')
    sale = trading_costs.covering_sale(sim.BENCHMARK, D('3000'), 10050, price)
    assert cash_delta('sell', sim.BENCHMARK, sale, price) >= 3000 > cash_delta('sell', sim.BENCHMARK, sale - 100, price)
    assert trading_costs.covering_sale(sim.BENCHMARK, D('11110'), 10050, price) == 10050
    assert trading_costs.covering_sale(sim.BENCHMARK, D('20000'), 10050, price) is None


def test_split_legs_retain_per_leg_settlement_and_minimum_commission():
    split_state = rotation([(A, 'sell', 100), (A, 'sell', 100)])
    single_state = rotation([(A, 'sell', 200)])
    split_out = step(split_state, FIRST, quote(10, 10), bps=10)
    single_out = step(single_state, FIRST, quote(10, 10), bps=10)
    assert [leg['shares'] for leg in split_out['result']['legs']] == [100, 100]
    assert [D(leg['cash_delta']) for leg in split_out['result']['legs']] == [D('993.49'), D('993.49')]
    assert [D(leg['cash_delta']) for leg in single_out['result']['legs']] == [D('1991.98')]
    assert D(split_out['result']['mark']['adopt_assets']) < D(single_out['result']['mark']['adopt_assets'])


@pytest.mark.parametrize('frozen, stop', [(0.9, 9), (None, 8)])
def test_buy_stop_keeps_the_ratio_it_was_ruled_under(monkeypatch, frozen, stop):
    """A later framework width must not move an open simulation, nor one saved before the ratio was frozen."""
    state = rotation([(B, 'buy', 100)], cash=2000, frozen=frozen)
    monkeypatch.setattr('a_share_research.policy.framework_catalog.DEFAULT_STOP_LOSS_PCT', (D('.6'), D('.5')))
    out = step(state, FIRST, quote(10, 10), b=quote(10, 10))
    assert D(out['paths']['adopt']['positions'][B]['stop']) == D(stop)


def order_state(side, *, cash=0, **prices):
    state = rotation([(A, side, 100)], cash=cash)
    state['result']['legs'][0]['order'] = {k: str(v) for k, v in prices.items()}
    return state


def bar(opened, high, low, close, *, adj=1):
    return sim.Quote(D(str(opened)), D(str(close)), D(str(adj)), D(100), D(1), D(1), False, D(str(high)), D(str(low)))


BUY = dict(limit_price=10, worst_price='10.2', review_price=9)
SELL = dict(limit_price=10, worst_price='9.8')


@pytest.mark.parametrize(('side', 'prices', 'day', 'price', 'reason'), [
    ('buy', BUY, bar('9.9', 10, '9.8', 10), '9.9', None),        # Opens better than the order.
    ('buy', BUY, bar('10.1', '10.3', '9.9', '10.3'), '10', None),  # Trades through it later.
    ('buy', BUY, bar('10.1', '10.3', 10, '10.1'), '10.1', None),  # A mere touch is no fill; chased at the close.
    ('buy', BUY, bar('10.5', 11, '10.4', '10.6'), None, '高于最高追价'),
    ('buy', BUY, bar('8.8', 11, '8.7', 10), None, '跌到复核价，暂停买入'),
    ('sell', SELL, bar('10.3', '10.4', 10, 10), '10.3', None),
    ('sell', SELL, bar('9.9', '10.1', '9.7', '9.7'), '10', None),
    ('sell', SELL, bar('9.7', '9.9', '9.5', '9.6'), None, '低于最低接受价'),
    ('sell', dict(limit_price=10), bar('9.7', '9.9', '9.5', '9.6'), '9.6', None),  # A risk sale has no floor.
])
def test_priced_orders_fill_only_inside_their_limits(side, prices, day, price, reason):
    out = step(order_state(side, cash=2000, **prices), FIRST, day)
    leg, = out['result']['legs']
    assert (leg['status'], leg.get('price'), leg['reason']) == ('filled' if price else 'pending', price, reason)
    if price is None:
        out = step(out, SECOND, day)
        assert out['result']['legs'][0]['status'] == 'unfilled' and out['result']['finished']


def test_slippage_never_carries_a_fill_past_the_order():
    out = step(order_state('buy', cash=2000, **BUY), FIRST, bar(10, 10, 10, 10), bps=10)
    assert out['result']['legs'][0]['price'] == '10'


def test_intraday_sale_funds_a_buy_only_at_the_close():
    state = rotation([(A, 'sell', 100), (B, 'buy', 100)])
    sell, buy = state['result']['legs']
    sell['order'] = {k: str(v) for k, v in SELL.items()}
    buy['order'] = dict(limit_price='9.5', worst_price='9.7', review_price='9')
    out = step(state, FIRST, bar('9.9', '10.1', '9.7', '9.9'), b=bar('9.4', '9.8', '9.2', '9.6'))
    assert [leg['price'] for leg in out['result']['legs']] == ['10', '9.6']


def test_ex_date_moves_an_unfilled_order_with_the_reference_price():
    out = step(order_state('sell', **SELL), FIRST, bar('5.1', '5.2', 5, 5, adj=2))
    assert out['result']['legs'][0]['price'] == '5.1'
