"""Daily auction and close replay for inline fictional cash, holdings and bars."""
from copy import deepcopy
from decimal import Decimal as D

import pytest

from a_share_research import capital_simulation as sim
from a_share_research.policy.v0.trading_costs import cash_delta


A, B = '600991', '000992'
BASE, FIRST, SECOND, THIRD = '2026-11-27', '2026-11-30', '2026-12-01', '2026-12-02'


def quote(opened, close, *, upper=100, lower=1, adj=1, locked=False):
    return sim.Quote(None if opened is None else D(str(opened)), None if close is None else D(str(close)),
                     D(str(adj)), D(str(upper)), D(str(lower)), D(1), locked)


def rotation(orders, *, cash=0, stop='5', peers=None):
    shares = 400
    labelled = [dict(code=c, side=s, shares=n, framework='A') for c, s, n in orders]
    legs = [dict(code=c, side=s, index=i, executed_shares=n, cash_delta=float(cash_delta(s, n, D(10))))
            for i, (c, s, n) in enumerate(orders)]
    rec = dict(snapshot=dict(cash=str(cash), total_assets=str(cash + shares * 10),
                             holdings={A: dict(shares=shares, close='10', framework='A', stop_loss_20=stop)}),
               proposal=dict(decision='change', changes=[dict(valid_until=SECOND, legs=labelled)]),
               ruling=dict(legs=sorted(legs, key=lambda leg: leg['side'] == 'buy')))
    return sim.start(rec, BASE, peers)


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


def test_captured_checkpoints_use_first_trading_session_on_or_after_calendar_anniversary():
    state = rotation([(A, 'sell', 100)])
    state = step(state, FIRST, quote(10, 10))
    # 2027-02-28 and 2027-05-30 are Sundays. The fixture contains their surrounding exchange closes.
    for day in ('2027-02-26', '2027-03-01', '2027-05-28', '2027-05-31', '2027-11-30'):
        state = step(state, day, quote(12, 12))
    checkpoints = state['result']['checkpoints']
    assert {k: v['date'] for k, v in checkpoints.items()} == {
        '3m': '2027-03-01', '6m': '2027-05-31', '12m': '2027-11-30'}
    assert checkpoints['6m']['difference'] == '-205.51' and state['result']['finished']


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


def test_external_withdrawal_releases_benchmark_without_liquidating_original_stocks():
    state = rotation([(A, 'sell', 100)], cash=2200)
    day1 = step(state, FIRST, quote(10, 10))
    day2 = step(day1, SECOND, quote(10, 10), before=-2500)
    closes = [t for t in day2['result']['trades'] if t['date'] == SECOND]
    assert [(t['path'], t['side'], t['shares']) for t in closes] == [
        ('adopt', 'sell', 200), ('hold', 'sell', 200)]
    assert day2['paths']['hold']['positions'][A]['shares'] == 400


def test_buy_expiring_during_closure_needs_no_quote_on_reopening():
    state = rotation([(B, 'buy', 100)], cash=2000)
    state['result']['legs'][0]['valid_until'] = '2026-11-29'
    assert sim.needed_codes(state, FIRST) == {A, sim.BENCHMARK}
    out = step(state, FIRST, quote(10, 10))
    assert out['result']['finished'] and out['result']['legs'][0]['reason'] == '有效期内无交易日'


def test_bought_stock_is_compared_with_frozen_seats_from_its_fill_open():
    C = '600993'
    state = rotation([(B, 'buy', 100)], cash=5000, peers={B: dict(batch_id=3, group='Q20', pool=[B, C], top=[B])})
    assert {B, C} <= sim.needed_codes(state, FIRST)
    # C cannot be bought at the fill open, so its seat stays in cash for the whole comparison.
    out = sim.advance(state, FIRST, {A: quote(10, 10), B: quote(10, 11, adj=2), C: quote(None, None),
                                     sim.BENCHMARK: quote(10, 10)}, D(0), D(0), D(0), 0)
    out = sim.advance(out, SECOND, {A: quote(10, 10), B: quote(11, 12, adj=2), C: quote(9, 9),
                                    sim.BENCHMARK: quote(10, 10)}, D(0), D(0), D(0), 0)
    leg, = out['result']['legs']
    assert leg['selection']['date'] == FIRST and leg['selection']['base'][C] is None
    assert leg['selection']['mark'] == dict(date=SECOND, stock='0.2000', pool='0.1000', top='0.2000', excess='0.1000')
