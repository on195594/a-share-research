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


def rotation(orders, *, cash=0, stop='5'):
    shares = 400
    labelled = [dict(code=c, side=s, shares=n, framework='A') for c, s, n in orders]
    legs = [dict(code=c, side=s, index=i, executed_shares=n, cash_delta=float(cash_delta(s, c, n, D(10))))
            for i, (c, s, n) in enumerate(orders)]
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


@pytest.mark.parametrize("missing", ["up_limit", "down_limit", "close", "adj"])
def test_open_market_requires_complete_quote(missing):
    from dataclasses import replace

    with pytest.raises(ValueError):
        step(rotation([(A, "buy", 100)], cash=1200), FIRST, replace(quote(10, 10), **{missing: None}))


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


def _controlled_subset_run(tmp_path, *, initial_cash: D, preopen_deposit: D, benchmark_open: D, benchmark_close: D):
    from datetime import date, datetime
    import json
    from pathlib import Path
    from a_share_research import api_keys, db
    from a_share_research.account import evidence, ledger, nav
    from a_share_research.account.reconciliation import Event, Opening, Snapshot, project

    capture = json.loads((Path(__file__).parent / 'data/account-nav-closes-202611.json').read_text())
    index = {date.fromisoformat(k): D(str(v)) for k, v in capture['index'].items()}
    closes = {code: {date.fromisoformat(k): D(str(v)) for k, v in rows.items()} for code, rows in capture['closes'].items()}
    days = sorted(d for d in index if d >= date(2026, 11, 12))

    conn = db.migrate_database(tmp_path / 'reconcile.db')
    try:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'reconcile'))
        ev_dir = tmp_path / 'account-evidence'
        sha = evidence.store(ev_dir, b'Controlled reconciliation fixture using real 2026-11 TuShare closes')
        opening = Opening(positions={'601600': 1000}, cash=initial_cash)
        ledger.initialize(conn, principal, 'a', opening, datetime.fromisoformat('2026-11-12T15:00:00+08:00'),
                          ev_dir, sha, tolerance=D('0'))

        # Pre-open deposit and morning auction execution of sell 601600 400 + buy 601899 100 on 2026-11-13.
        sell_price = closes['601600'][date(2026, 11, 13)]
        buy_price = closes['601899'][date(2026, 11, 13)]
        sell_delta = cash_delta('sell', '601600', 400, sell_price)
        buy_delta = cash_delta('buy', '601899', 100, buy_price)
        sell_cost = 400 * sell_price - sell_delta
        buy_cost = -buy_delta - 100 * buy_price
        events = []
        if preopen_deposit > 0:
            events.append(Event(kind='deposit', cash=preopen_deposit,
                                occurred_at=datetime.fromisoformat('2026-11-13T09:00:00+08:00'), broker_id='in'))
        events.extend([
            Event(kind='sell', code='601600', shares=400, price=sell_price,
                  fees=D('5.03'), tax=sell_cost - D('5.03'),
                  occurred_at=datetime.fromisoformat('2026-11-13T09:30:00+08:00'), broker_id='sell-601600'),
            Event(kind='buy', code='601899', shares=100, price=buy_price,
                  fees=buy_cost,
                  occurred_at=datetime.fromisoformat('2026-11-13T09:30:00+08:00'), broker_id='buy-601899'),
        ])
        after = project(opening, events)
        snap = Snapshot(
            positions=after.positions,
            cash=after.cash,
            market_values={c: closes[c][date(2026, 11, 13)] * n for c, n in after.positions.items()},
            total_assets=after.cash + sum(closes[c][date(2026, 11, 13)] * n for c, n in after.positions.items()),
        )
        receipt = ledger.submit(conn, principal, 'a', ledger.Batch(
            expected_version=0, events=events, evidence_hashes=[sha], snapshot=snap), ev_dir)
        assert receipt['status'] == 'posted'

        nav_result = nav.daily(
            conn, principal, 'a', today=days[-1],
            fetch_index=lambda s, e: {d: v for d, v in index.items() if s <= d <= e},
            fetch_trading_days=lambda s, e: {d for d in index if s <= d <= e},
            fetch_closes=lambda code, s, e: {d: v for d, v in closes[code].items() if s <= d <= e},
            fetch_suspended=lambda code, s, e: set(),
        )
    finally:
        conn.close()

    open_close_601600 = closes['601600'][date(2026, 11, 12)]
    record = dict(
        snapshot=dict(
            cash=str(initial_cash),
            total_assets=str(initial_cash + 1000 * open_close_601600),
            holdings={'601600': dict(shares=1000, close=str(open_close_601600), framework='A', stop_loss_20='1.00')},
        ),
        proposal=dict(decision='change', changes=[dict(valid_until='2026-11-16', legs=[
            dict(code='601600', side='sell', shares=400, framework='A'),
            dict(code='601899', side='buy', shares=100, framework='A'),
        ])]),
        ruling=dict(legs=[
            dict(code='601600', side='sell', index=0, executed_shares=400, cash_delta=float(sell_delta)),
            dict(code='601899', side='buy', index=1, executed_shares=100, cash_delta=float(buy_delta)),
        ]),
    )
    sim_state = sim.start(record, '2026-11-12')
    for idx_day, day in enumerate(days[1:]):
        q = {
            '601600': quote(closes['601600'][day], closes['601600'][day]),
            '601899': quote(closes['601899'][day], closes['601899'][day]),
            sim.BENCHMARK: quote(benchmark_open, benchmark_close if idx_day == len(days) - 2 else benchmark_open),
        }
        flow = preopen_deposit if day == date(2026, 11, 13) else D(0)
        sim_state = sim.advance(sim_state, day.isoformat(), q, flow, D(0), D(0), 0)
    return sim_state, nav_result


def test_controlled_subset_simulation_reconciles_to_account_nav_to_the_cent(tmp_path):
    # Initial cash (40.00) < 1 lot of 515800 at 10.00; sale proceeds stay reserved in cash so no 515800 is parked.
    sim_state, nav_result = _controlled_subset_run(
        tmp_path, initial_cash=D('40.00'), preopen_deposit=D('10.00'),
        benchmark_open=D('10.00'), benchmark_close=D('11.00'),
    )
    assert not any(t['code'] == sim.BENCHMARK for t in sim_state['result']['trades'])
    assert D(sim_state['result']['mark']['adopt_assets']) == D(nav_result['days'][-1]['total_assets'])


def test_idle_cash_parked_in_515800_causes_expected_divergence_from_account_nav(tmp_path):
    # Initial cash (5000.00) exceeds 1 lot of 515800 (10.00 * 100), so adopt parks idle cash in 515800.
    sim_state, nav_result = _controlled_subset_run(
        tmp_path, initial_cash=D('5000.00'), preopen_deposit=D('0.00'),
        benchmark_open=D('10.00'), benchmark_close=D('11.00'),
    )
    parked = [t for t in sim_state['result']['trades'] if t['path'] == 'adopt' and t['code'] == sim.BENCHMARK]
    assert len(parked) == 1
    parked_shares = parked[0]['shares']
    expected_gap = parked_shares * D('11.00') + D(parked[0]['cash_delta'])
    actual_gap = D(sim_state['result']['mark']['adopt_assets']) - D(nav_result['days'][-1]['total_assets'])
    assert actual_gap == expected_gap and actual_gap > 0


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


def test_shared_lot_sizing_and_funding_helpers_preserve_decimal_boundaries():
    from a_share_research.core import trading_costs

    # Whole-lot max buy fits minimum commission, board minimums (STAR 200 vs MAIN/ETF 100) and zero/tight budgets.
    assert trading_costs.max_buy_shares(sim.BENCHMARK, D('115.60'), D('1.106')) == 100
    assert trading_costs.max_buy_shares(sim.BENCHMARK, D('115.59'), D('1.106')) == 0
    assert trading_costs.max_buy_shares('688984', D('2005.01'), D('10.00')) == 0
    assert trading_costs.max_buy_shares('688984', D('2005.02'), D('10.00')) == 200
    assert trading_costs.max_buy_shares('600900', D('0'), D('10.00')) == 0

    # Funding sale returns 0 when cash already covers the buy, fewest lots when topping up, None when insufficient.
    buy_price = trading_costs.fill_price('buy', D('14.59'), D('10'))
    sell_price = trading_costs.fill_price('sell', D('1.106'), D('10'))
    assert trading_costs.funding_sale_shares('000982', 100, buy_price, D('5000'), sim.BENCHMARK, 10000, sell_price) == 0
    assert trading_costs.funding_sale_shares('000982', 300, buy_price, D('1000'), sim.BENCHMARK, 10000, sell_price) == 3100
    assert trading_costs.funding_sale_shares('000982', 300, buy_price, D('1000'), sim.BENCHMARK, 3000, sell_price) is None

    # Settle provides exact Decimal breakdown consistent with cash_delta.
    stock_sell = trading_costs.settle('sell', '600900', 100, D('110.60'), D('10'))
    assert stock_sell.cash_delta == trading_costs.cash_delta('sell', '600900', 100, stock_sell.fill_price)
    assert stock_sell.fees == stock_sell.commission + stock_sell.transfer_fee + stock_sell.stamp_tax
    assert stock_sell.fees + stock_sell.slippage_yuan == stock_sell.known_cost
    assert stock_sell.stamp_tax > 0 and stock_sell.transfer_fee > 0


def test_split_legs_retain_per_leg_settlement_and_minimum_commission():
    split_state = rotation([(A, 'sell', 100), (A, 'sell', 100)])
    single_state = rotation([(A, 'sell', 200)])
    split_out = step(split_state, FIRST, quote(10, 10), bps=10)
    single_out = step(single_state, FIRST, quote(10, 10), bps=10)
    assert [leg['shares'] for leg in split_out['result']['legs']] == [100, 100]
    assert [D(leg['cash_delta']) for leg in split_out['result']['legs']] == [D('993.49'), D('993.49')]
    assert [D(leg['cash_delta']) for leg in single_out['result']['legs']] == [D('1991.98')]
    assert D(split_out['result']['mark']['adopt_assets']) < D(single_out['result']['mark']['adopt_assets'])
