"""Freeze a fictional ledger through the same projections used by monitoring."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from support.continuation import insert_captured_report
from a_share_research.report import BlindSecondCheckRun
from a_share_research import api_keys, capital_material, capital_recommendations, capital_snapshot, contract, db, holdings_context, market, overview
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Event, Opening, Snapshot
from a_share_research.core.market_data import MarketDataError, MarketDataResult
from a_share_research.policy import registry, service as policy_service
from support.batches import groups as tracked_groups
from a_share_research.core.providers.sina_quotes import PriceQuote
from a_share_research.policy.portfolio_scenario import Leg, adjudicate_plan
from support.policy import initialize_open_baselines, scoped_parameters


AS_OF = datetime.fromisoformat('2026-12-01T17:00:00+08:00')
DAYS = [date.fromisoformat(d) for d in ('2026-11-26', '2026-11-27', '2026-11-30', '2026-12-01')]
PARAMETERS = scoped_parameters(drawdown_halt_amount=15000, slippage_bps=10)


@pytest.fixture
def account(tmp_path, bind_account, monkeypatch):
    monkeypatch.setattr(db, 'now', lambda: AS_OF.isoformat())
    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'fixture', role='owner'))
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fixture ledger'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional cash opening and trades')
        ledger.initialize(conn, assistant, 'fixture', Opening(positions={}, cash=20000),
                          datetime.fromisoformat('2026-11-26T09:00:00+08:00'), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fixture', [], directory, [sha])
        bind_account(conn, 'fixture')
        manifest = registry.register(conn, PARAMETERS)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')

        events = [Event(kind=side, code=code, shares=shares, price=price, fees=fees,
                        occurred_at=f'{day}T{hour}:00:00+08:00')
                  for day, hour, side, code, shares, price, fees in (
                      ('2026-11-26', 10, 'buy', '600991', 200, 10, 4),
                      ('2026-11-27', 10, 'buy', '600992', 100, 12, 2),
                      ('2026-11-30', 10, 'buy', '600993', 100, 8, 2),
                      ('2026-11-30', 11, 'buy', '600991', 100, 9, 5),
                      ('2026-12-01', 10, 'sell', '600991', 100, 10, 4),
                      ('2026-12-01', 11, 'buy', '600994', 100, 6, 5),
                      ('2026-12-01', 13, 'buy', '600991', 100, 11, 3))]
        events.append(Event(kind='deposit', cash=2000, occurred_at='2026-12-01T16:00:00+08:00'))
        positions = {'600991': 300, '600992': 100, '600993': 100, '600994': 100}
        close = Snapshot(positions=positions, market_values={'600991': 3000, '600992': 1100, '600993': 850,
                                                            '600994': 600}, cash=16375, total_assets=21925)
        batch = ledger.Batch(expected_version=0, events=events, evidence_hashes=[sha], snapshot=close,
                             position_entries={str(i): dict() for i in (0, 1, 2, 5)})
        assert ledger.submit(conn, assistant, 'fixture', batch, directory)['status'] == 'posted'

        for code, passed in [('600991', True), ('600991', True), ('600991', False), ('600993', True)]:
            run = db.create_run(conn, code)
            db.update_run(conn, run, status='done')
            insert_captured_report(conn, run, code, 'fixture', '2026Q3', passed, None, {})

        initialize_open_baselines(conn, assistant, 'fixture', sha)
        from policy.helpers import stock

        alert = dict(level='red', category='holding_deterioration', reason_code='margin', reason='private scope',
                     opened_at=AS_OF, updated_at=AS_OF, review_due='2026-12-04', evidence='private broker receipt')
        card = dict(code='600995', report_id=5, status='有效', verdict='值得继续研究',
                    current=dict(last_close=7, last_close_date='2026-12-01', note='long alert text'),
                    stance_calc=dict(action='等价格', price=7, valid_until='2026-12-31'))
        # An earlier standalone capture: 300 × 2.00 stop exposure / 20000 portfolio = 3%.
        capture = policy_service.Capture(
            risk_policy=PARAMETERS, account_scope=PARAMETERS['account_scope'], ledger_cash=17000,
            cycles=[stock('600991', shares=300, price=10, now=AS_OF, alerts=[alert])],
            now=AS_OF, quote_day=AS_OF.date(), research_result=dict(status='ok', cards=[card]),
            quotes={'600991': policy_service.domain.PriceQuote(price=10, previous_close=10, industry_change_pct=0,
                      quote_date='2026-12-01', quote_time='15:00:00', source='fixture')})
        with monkeypatch.context() as patch:
            patch.setattr(policy_service, '_bounded_collect', lambda *_: capture)
            policy_service.evaluate_monitor(conn, assistant, tmp_path / 'app.db', 'monitor', 1)

        history = {'600991': ['10.02', '15', '14'], '600992': [None, '12', '11'], '600993': [None, None, '9']}
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS))
        monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {
            day: Decimal(price) for day, price in zip(DAYS, history[code]) if price is not None})
        quotes = {code: PriceQuote(price, '2026-12-01', '15:00:00', 'fixture', suspended=False)
                  for code, price in [('600991', 10), ('600993', 8.5), ('600994', 6), ('600995', 7),
                                      ('600996', 12), ('600997', 10), ('600998', 10)]}
        quotes['600992'] = None
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None, **options: ({code: quotes[code] for code in codes}, None))
        monkeypatch.setattr(market, 'last_close', lambda code, current, quote_day=None, **options: PriceQuote(
            11, '2026-11-30', '15:00:00', 'daily', suspended=True))
        monkeypatch.setattr(db, 'now', lambda: AS_OF.isoformat())
        yield conn, owner


def industries(monkeypatch, mapping):
    # The Tushare stock_basic map read with the quotes; labels below are real ones from the production cache.
    fetch = market.fetch_monitor_price_quotes
    result = MarketDataResult(mapping, 'ok', 'tushare.stock_basic', AS_OF.isoformat())
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', lambda codes, industry_cache, quote_day=None, **options: (fetch(codes, industry_cache)[0], result))


def test_breadth_uses_same_day_traded_a_shares_or_reports_unknown(monkeypatch):
    # TuShare daily 2026-12-14: one rising, one flat, one falling. Structural halt and B-share controls.
    day = date(2026, 12, 14)
    rows = [
        ['002594.SZ', '20261214', 77.15, 73.36, 5928799.82126],
        ['000901.SZ', '20261214', 11.94, 11.94, 126484.8308],
        ['600519.SH', '20261214', 1539.8, 1542.0, 4262662.515],
        ['900901.SH', '20261214', 1.1, 1.0, 1000.0],
    ]

    halt = dict(ts_code='601899.SH', trade_date='20261214', suspend_type='S', suspend_timing='')

    class Replay:
        def query(self, api, **params):
            assert params['trade_date'] == '20261214'
            if api == 'daily':
                return pd.DataFrame(rows, columns=['ts_code', 'trade_date', 'close', 'pre_close', 'amount'])
            if api == 'stk_limit':
                return pd.DataFrame({'ts_code': ['002594.SZ', '000901.SZ', '600519.SH', '900901.SH', '601899.SH'],
                                     'trade_date': '20261214', 'down_limit': [66.02, 10.75, 1387.8, 0.90, 22.28]})
            assert api == 'suspend_d'
            return pd.DataFrame([halt])

    monkeypatch.setenv('TUSHARE_CACHE', '0')
    monkeypatch.setattr(market, 'client', Replay)
    def breadth():
        return capital_snapshot.market_breadth(day, market.session_halts('20261214'))

    assert breadth() == dict(up=1, flat=1, down=1, median_pct=0.0,
                                                       turnover_yi=103.18, up_turnover_pct=57.46)
    halt['trade_date'] = '20261211'
    assert breadth() is None
    del halt['trade_date']
    assert breadth() is None
    halt['trade_date'] = '20261214'
    rows[0][1] = '20261211'
    assert breadth() is None
    rows[0][1] = '20261214'
    rows[0][3] = 0
    assert breadth() is None
    rows.pop(0)
    assert breadth() is None


def test_market_context_uses_exact_sessions_not_last_available_bar(monkeypatch):
    # Same H00906.CSI capture as account NAV. Five sessions back from 11/23 is 11/16.
    data = json.loads((Path(__file__).parent / 'data/account-nav-closes-202611.json').read_text())
    bars = {date.fromisoformat(day): Decimal(str(value)) for day, value in data['index'].items()}
    days = set(bars)
    history = market.CloseHistory()
    monkeypatch.setattr(history, 'index', lambda start, end: bars)
    trend = capital_snapshot.benchmark_returns
    assert trend(history, days) == {'5d': -1.08, '20d': None}
    del bars[date(2026, 11, 16)]
    assert trend(history, days) == {'5d': None, '20d': None}
    del bars[date(2026, 11, 23)]
    assert trend(history, days) == {'5d': None, '20d': None}

    def unavailable(start, end):
        raise MarketDataError('行情暂不可用')

    monkeypatch.setattr(history, 'index', unavailable)
    assert trend(history, days) == {'5d': None, '20d': None}


def test_frozen_capital_and_ruling_inputs(account):
    conn, _ = account
    frozen = capital_snapshot.freeze(conn, candidate_codes=('600995',))
    assert (frozen.as_of, frozen.account_scope, frozen.cash, frozen.total_assets) == (
        AS_OF, 'real', 16375, 21925)
    assert {c: (h.shares, h.sellable_shares, h.close) for c, h in frozen.holdings.items()} == {
        '600991': (300, 300, 10), '600992': (100, 0, 11), '600993': (100, 100, Decimal('8.5')),
        '600994': (100, 100, 6)}
    assert frozen.holdings['600992'].suspended and not frozen.holdings['600994'].suspended
    assert frozen.candidate_closes == {'600995': 7}
    assert (frozen.holdings['600994'].framework, frozen.holdings['600994'].stop_loss_20) == ('A通用', Decimal('4.8'))
    # The peak was 21,287 before the 2,000 transfer. External cash cannot change the yuan drawdown.
    assert frozen.pool_high_water == 23287
    assert frozen.pool_drawdown == 1362
    assert frozen.pool_drawdown == frozen.pool_high_water - frozen.total_assets
    assert frozen.evidence_refs == dict(report_ids=[2, 4], monitor_evaluation_ids=[1])
    assert frozen.activation_id == 1

    legacy = registry.register(conn, scoped_parameters())
    registry.activate(conn, legacy['identity'], expected_id=1, request_id='switch', reason='fixture')
    policy = capital_snapshot.decision_parameters(conn, frozen)
    assert policy == PARAMETERS
    ruling = adjudicate_plan(frozen.holdings, {c: h.close for c, h in frozen.holdings.items()},
                             [Leg('buy', '600992', 100)], cash=frozen.cash,
                             total_assets=frozen.total_assets, risk_policy=policy,
                             pool_drawdown=frozen.pool_drawdown).to_dict()
    assert ruling['legs'][0]['reason_code'] == 'suspended'
    assert ruling['total_assets_after'] == 21925
    with pytest.raises(registry.PolicyError, match='drawdown_halt_amount.*slippage_bps'):
        capital_snapshot.decision_parameters(conn, capital_snapshot.freeze(conn))


def test_reviews_use_frozen_closes_and_only_reminded_monitor_signals(account, tmp_path, monkeypatch):
    from policy.helpers import stock

    conn, owner = account
    facts = stock('600994', shares=100, price=6, now=AS_OF)
    condition, = facts.analysis.l3_conditions
    facts.analysis.l3_conditions[:] = [
        condition.model_copy(update=dict(status='pending')),
        condition.model_copy(update=dict(id=2, status='watch', next_review_date=date(2026, 12, 3))),
    ]
    capture = policy_service.Capture(
        risk_policy=PARAMETERS, account_scope='real', ledger_cash=16375, cycles=[facts],
        now=AS_OF, quote_day=AS_OF.date(), quotes={'600994': policy_service.domain.PriceQuote(
            price=5, previous_close=6, industry_change_pct=0, quote_date='2026-12-01', quote_time='15:00:00', source='fixture')})
    monkeypatch.setattr(policy_service, '_bounded_collect', lambda *_: capture)
    receipt = policy_service.evaluate_monitor(conn, owner, tmp_path / 'app.db', 'review', 1)
    assert {e['reason_code'] for e in receipt['result']['escalations']} == {
        'price_stop_1', 'daily_drop', 'relative_underperformance', 'l3_candidate', 'l3_watch'}
    fetch = market.fetch_monitor_price_quotes

    def quotes(*args, **kwargs):
        found, industry = fetch(*args, **kwargs)
        found['600994'] = PriceQuote(4.8, '2026-12-01', '15:00:00', 'fixture', suspended=False)
        return found, industry

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', quotes)
    snapshot, _, material, _ = capital_material.prepare_session(conn)
    assert snapshot.evidence_refs['monitor_evaluation_ids'] == [receipt['id']]
    assert [(item['id'], item['dedup_key']) for item in material['snapshot']['review_items']] == [
        ('R1', ['600994', 'price_stop_2']), ('R2', ['600994', 'daily_drop']),
        ('R3', ['600994', 'relative_underperformance'])]
    assert '触及第二档' in snapshot.review_items[0].text
    assert [item.id for item in snapshot.citable_evidence] == ['R1']


def test_only_triggered_l3_conditions_are_citable():
    from policy.helpers import snapshot, stock

    facts = stock('600994', shares=100, price=6, now=AS_OF)
    condition, = facts.analysis.l3_conditions
    facts.analysis.l3_conditions[:] = [
        condition.model_copy(update=dict(status='triggered')),
        condition.model_copy(update=dict(id=2, status='pending')),
    ]
    monitor = snapshot([facts], day=AS_OF.date())
    items = capital_snapshot._review_items({}, monitor)
    l3 = [item for item in items if item.reason_code == 'l3_candidate']
    assert len(l3) == 2
    assert [item.text for item in l3 if item.citable] == ['L3 条件 #1 已触发']


def test_missing_suspended_close_prevents_freeze(account, monkeypatch):
    monkeypatch.setattr(market, 'last_close', lambda code, current, quote_day=None, **options: None)
    with pytest.raises(ValueError, match='600992.*收盘价'):
        capital_snapshot.freeze(account[0])


@pytest.mark.parametrize('close, action, threshold, ready', [
    (7, '等价格', 7.0, True),
    (Decimal('7.01'), '等价格', 7.0, False),  # 三花智控 2026-12-11: close 33.41 above the 33.37 threshold.
    (7, '回避', None, False),
])
def test_adds_to_a_holding_need_its_blind_card_buy_threshold(account, monkeypatch, close, action, threshold, ready):
    conn, _ = account
    body = dict(verdict='需要谨慎', summary='检验回款', stance_calc=dict(action=action, price=7, valid_until='2026-12-31'),
                risks=[dict(text='应收款逾期')], gaps=[])
    run = db.create_run(conn, '600991', status='done')
    insert_captured_report(conn, run, '600991', '持仓', '2026Q3', True, body['verdict'], body)
    fetch = market.fetch_monitor_price_quotes

    def quotes(codes, industry_cache, quote_day=None, **options):
        found, industry = fetch(codes, industry_cache)
        return found | ({'600991': PriceQuote(close, '2026-12-01', '15:00:00', 'fixture', suspended=False)} if '600991' in found else {}), industry

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', quotes)
    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T08:00:00+08:00')
    snapshot, _, material, _ = capital_material.prepare_session(conn)
    card = material['holding_cards']['600991']
    assert (card['add_threshold'], card['add_ready']) == (threshold, ready)
    assert snapshot.addable_codes == (('600991',) if ready else ())
    targets = {plan['code'] for plan in material['comparisons']['cash_buys']}
    targets |= {code for item in material['comparisons']['blocked_buys'] for code in (item.get('code'), item.get('buy_code'))}
    assert ('600991' in targets) is (ready and card['expected_return'] is not None)
    add = dict(decision='change', holdings={code: dict(reason='维持') for code in snapshot.holdings},
               review_responses=dict.fromkeys(snapshot.review_ids, '维持，已核对止损风险'),
               changes=[dict(legs=[dict(side='buy', code='600991', shares=100)], funding_source='账内现金',
                             destination='600991', reason_vs_keep='收盘达到买入门槛', invalidating_evidence='回款恶化',
                             valid_until='2026-12-04')])
    validate = lambda: capital_recommendations.validate_proposal(add, snapshot, snapshot.candidate_closes)
    if ready:
        validate()
    else:
        with pytest.raises(capital_recommendations.ProposalError, match=r'legs\[0\]\.code 600991 .*不可加仓'):
            validate()
    # The benchmark sleeve is quasi-cash: buying it is never an add to a researched holding.
    sleeve = replace(snapshot, holdings=snapshot.holdings | {'515800': capital_snapshot.PricedHolding(
        100, 100, None, None, Decimal('1.1'))})
    sleeve_add = add | dict(holdings=add['holdings'] | {'515800': dict(reason='准现金')},
                            changes=[add['changes'][0] | dict(legs=[dict(side='buy', code='515800', shares=100)])])
    capital_recommendations.validate_proposal(sleeve_add, sleeve, snapshot.candidate_closes)


def test_executable_yuan_comparison_catches_sample4_small_buy_and_enforces_policy_limits():
    # Failure sample #4: +6.5pp spread (4.35% -> 10.85%), sell MV 3503, 1-lot buy 1459 leaves ~2027 cash at 0%.
    parameters = scoped_parameters(max_position_risk_pct=6.0, max_portfolio_risk_pct=18.0,
                                   drawdown_halt_amount=15000, slippage_bps=10)
    snapshot = capital_snapshot.Snapshot(
        as_of=AS_OF, account_scope='sample4', cash=Decimal('0'), total_assets=Decimal('50000'),
        holdings={'600981': capital_snapshot.PricedHolding(100, 100, Decimal('28.00'), 'A', Decimal('35.03'))},
        candidate_closes={'000982': Decimal('14.59')},
        pool_high_water=Decimal('50000'), pool_drawdown=Decimal('0'),
        identity='sample4', activation_id=1, evidence_refs={})
    cards = {
        '600981': {'card_status': '有效', 'expected_return': 0.0435, 'conservative_return': -0.02, 'horizon_years': 2.41,
                   'add_ready': False},
        '000982': {'card_status': '有效', 'expected_return': 0.1085, 'conservative_return': 0.01, 'horizon_years': 2.41},
    }
    one_lot = capital_material.rule(
        snapshot, parameters, [Leg('sell', '600981', 100), Leg('buy', '000982', 100, 'A')], cards=cards)
    comp1 = one_lot['comparison']
    p1 = comp1['proposed']
    assert p1['comparable'] and p1['horizon_years'] == 2.41
    assert p1['sold_market_value'] == 3503.0 and p1['bought_market_value'] == 1459.0
    assert p1['position_changes']['600981']['target_shares'] == 0
    assert p1['position_changes']['000982']['net_assets_pct'] == 2.918
    assert p1['optimistic_net_diff_yuan'] is None
    # Pre-cost 1y difference: 1459*10.85% - 3503*4.35% = 158.3015 - 152.3805 = +5.92 yuan!
    assert p1['annual_pre_cost_diff_yuan'] == pytest.approx(5.92, abs=0.05)
    assert p1['annual_net_diff_first_year_yuan'] < 0
    assert p1['expected_net_diff_yuan'] < p1['drift_3pp_yuan']
    assert comp1['sell_to_cash']['sold_market_value'] == 3503.0
    assert comp1['buy_vs_sell_to_cash_yuan'] > 0

    # Sample 4 variant: rounding only after subtraction would change the displayed difference by one cent.
    variant = {code: card | dict(horizon_years=1, expected_return=rate)
               for (code, card), rate in zip(cards.items(), (0.0455, 0.1082), strict=True)}
    comparison = capital_material.rule(
        snapshot, parameters, [Leg('sell', '600981', 100), Leg('buy', '000982', 100, 'A')], cards=variant)['comparison']
    assert comparison['buy_vs_sell_to_cash_yuan'] == round(
        comparison['proposed']['expected_net_diff_yuan'] - comparison['sell_to_cash']['expected_net_diff_yuan'], 2)
    assert any('零息' in u for u in p1['unknowns'])

    # Under normal 6%/18% policy limits, 2 lots (2918 buy) execute cleanly with real net gain.
    two_lots = capital_material.rule(
        snapshot, parameters, [Leg('sell', '600981', 100), Leg('buy', '000982', 200, 'A')], cards=cards)
    assert [leg['status'] for leg in two_lots['legs']] == ['executable', 'executable']
    assert two_lots['comparison']['proposed']['expected_net_diff_yuan'] > 100

    # Under tight 1%/5% policy limits, 2 lots are rejected by position_risk_limit and comparisons cap to 1 lot.
    tight = parameters | dict(max_position_risk_pct=1.0, max_portfolio_risk_pct=5.0)
    rejected_two = capital_material.rule(
        snapshot, tight, [Leg('sell', '600981', 100), Leg('buy', '000982', 200, 'A')], cards=cards)
    assert rejected_two['legs'][1]['status'] == 'rejected'
    assert rejected_two['legs'][1]['reason_code'] == 'position_risk_limit'
    assert rejected_two['legs'][1]['executed_shares'] == 0
    candidates = [dict(code='000982', ready=True, card=cards['000982'], opening=dict(framework='A通用'))]
    tight_cmp = capital_material._material_comparisons(snapshot, tight, {'600981': cards['600981']}, candidates)
    assert tight_cmp['buy_policy_status']['allowed'] is True
    assert [item['buy_shares'] for item in tight_cmp['sell_then_buy']] == [100]

    # At drawdown halt (>= 15,000), even a 35%-return candidate is blocked for buy legs while sell_to_cash remains open.
    halted = replace(snapshot, pool_high_water=Decimal('65000'), pool_drawdown=Decimal('15000'))
    high_cards = cards | {'000982': {'card_status': '有效', 'expected_return': 0.35, 'conservative_return': 0.1, 'horizon_years': 2.41}}
    halted_ruling = capital_material.rule(
        halted, parameters, [Leg('sell', '600981', 100), Leg('buy', '000982', 100, 'A')], cards=high_cards)
    assert halted_ruling['legs'][0]['status'] == 'executable'
    assert (halted_ruling['legs'][1]['status'], halted_ruling['legs'][1]['reason_code']) == ('rejected', 'drawdown_halt')
    assert halted_ruling['legs'][1]['executed_shares'] == 0
    halted_cmp = capital_material._material_comparisons(
        halted, parameters, {'600981': high_cards['600981']},
        [dict(code='000982', ready=True, card=high_cards['000982'], opening=dict(framework='A通用'))])
    assert halted_cmp['buy_policy_status']['allowed'] is False
    assert halted_cmp['buy_policy_status']['reason_code'] == 'drawdown_halt'
    assert '15000' in halted_cmp['buy_policy_status']['detail'] and '不可建议' not in halted_cmp['buy_policy_status']['detail']
    assert halted_cmp['cash_buys'] == [] and halted_cmp['sell_then_buy'] == []
    assert any(b['code'] == '000982' and b['reason_code'] == 'drawdown_halt' for b in halted_cmp['blocked_buys'])
    assert all('detail' not in b for b in halted_cmp['blocked_buys'])
    assert len(halted_cmp['sell_to_cash']) == 1


def test_policy_switch_replaces_stale_monitor_and_aligns_off_account_risk(account, tmp_path, monkeypatch):
    # External cash reduces measured stop risk without adding to spendable cash.
    conn, owner = account
    db_path = tmp_path / 'app.db'
    params = PARAMETERS | dict(
        off_account_strategy_cash=0,
        field_sources=PARAMETERS['field_sources'] | dict(
            drawdown_halt_amount='policy_file', slippage_bps='policy_file', off_account_strategy_cash='policy_file'),
    )
    active = registry.activate(conn, registry.register(conn, params)['identity'],
                               expected_id=1, request_id='off-account', reason='fixture')
    _publish_blind_fixture(conn, '600995', close=7, support=8, horizon=2, created_at=AS_OF - timedelta(hours=1))
    orig_fetch = market.fetch_monitor_price_quotes
    ind_res = MarketDataResult({'600995': '电气设备'}, 'ok', 'tushare.stock_basic', AS_OF.isoformat())
    monkeypatch.setattr(
        market, 'fetch_monitor_price_quotes',
        lambda codes, cache, quote_day=None, **kw: (
            orig_fetch(codes, cache, quote_day, **kw)[0] | (
                {'600992': PriceQuote(11, '2026-12-01', '15:00:00', 'fixture', suspended=False)} if '600992' in codes else {}),
            ind_res,
        ),
    )
    monkeypatch.setattr(market, 'quote_session', lambda now: AS_OF.date().isoformat())

    before = policy_service.evaluate_monitor(conn, owner, db_path, 'monitor-x', active['id'])['result']
    assert before['account']['risk_budget_status'] == 'over_budget'
    assert any(e['reason_code'] == 'risk_budget_exceeded' for e in before['escalations'])

    new, _ = registry.adjust(conn, {'off_account_strategy_cash': 100000},
                             expected_id=active['id'], request_id='switch-to-y')
    snapshot, _, material, _ = capital_material.prepare_session(conn)
    assert snapshot.activation_id == new['id']
    assert snapshot.evidence_refs['monitor_evaluation_ids'] == []
    assert '监控缺失' in material['monitor']['note']
    assert material['position_references']['portfolio_risk_pct'] < 2.0
    assert material['position_references']['reference_reductions'] == {}

    receipt = policy_service.evaluate_monitor(conn, owner, db_path, 'monitor-y', new['id'])
    monitor = receipt['result']
    assert monitor['account']['risk_budget_status'] == 'within_budget'
    assert float(monitor['account']['portfolio_value']) == 121925.0
    before_h0 = float(before['holdings'][0]['stop_risk'])
    before_total = float(before['account']['total_stop_risk'])
    assert float(monitor['holdings'][0]['stop_risk']) == pytest.approx(before_h0)
    assert float(monitor['holdings'][0]['stop_risk_pct']) == pytest.approx(before_h0 * 100 / 121925.0, abs=0.01)
    assert float(monitor['account']['total_stop_risk_pct']) == pytest.approx(before_total * 100 / 121925.0, abs=0.01)
    assert not any(e['reason_code'] == 'risk_budget_exceeded' for e in monitor['escalations'])

    snapshot, parameters, material, _ = capital_material.prepare_session(conn)
    assert snapshot.evidence_refs['monitor_evaluation_ids'] == [receipt['id']]
    assert material['monitor']['over_budget'] == []
    assert (snapshot.cash, snapshot.total_assets) == (Decimal('16375'), Decimal('21925'))
    assert material['position_references']['portfolio_risk_pct'] == round(before_total * 100 / 121925.0, 2)
    assert material['position_references']['reference_reductions'] == {}
    assert material['policy_constraints']['off_account_strategy_cash'] == 100000

    opening = material['candidates'][0]['opening']
    bought_leg, = capital_material.rule(snapshot, parameters, [Leg('buy', '600995', 100, opening['framework'])])['legs']
    assert bought_leg['status'] == 'executable'
    assert round(bought_leg['position_stop_risk_pct'], 2) == opening['position_risk_pct']
    assert -bought_leg['cash_delta'] == opening['cash_needed']


def test_benchmark_sleeve_freezes_as_quasi_cash(account, tmp_path, monkeypatch):
    conn, _ = account
    assistant = api_keys.authenticate(conn, api_keys.create(conn, 'sleeve ledger'))
    directory = tmp_path / 'account-evidence'
    sha = evidence.store(directory, b'fictional benchmark sleeve purchase')
    # No position entry: the sleeve opens without a framework or policy profile.
    batch = ledger.Batch(expected_version=1, evidence_hashes=[sha],
        events=[Event(kind='buy', code='515800', shares=10000, price=Decimal('1.106'), fees=5,
                      occurred_at='2026-12-01T14:00:00+08:00')],
        snapshot=Snapshot(positions={'600991': 300, '600992': 100, '600993': 100, '600994': 100, '515800': 10000},
                          market_values={'600991': 3000, '600992': 1100, '600993': 850, '600994': 600, '515800': 11060},
                          cash=5310, total_assets=21920))
    assert ledger.submit(conn, assistant, 'fixture', batch, directory)['status'] == 'posted'
    fetch, closes = market.fetch_monitor_price_quotes, market.CloseHistory.closes
    sleeve_quote = PriceQuote(1.106, '2026-12-01', '15:00:00', 'fixture', suspended=False)
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', lambda codes, industry_cache, quote_day=None, **options: (
        fetch([c for c in codes if c != '515800'], industry_cache)[0] | {'515800': sleeve_quote}, None))
    monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: (
        {DAYS[-1]: Decimal('1.106')} if code == '515800' else closes(self, code, start, end)))

    frozen = capital_snapshot.freeze(conn, candidate_codes=('600995',))
    sleeve = frozen.holdings['515800']
    assert (sleeve.shares, sleeve.sellable_shares, sleeve.close, sleeve.framework, sleeve.stop_loss_20) == (
        10000, 10000, Decimal('1.106'), None, None)
    assert (frozen.cash, frozen.total_assets) == (5310, 21920)
    ruling = adjudicate_plan(frozen.holdings, {c: h.close for c, h in frozen.holdings.items()} | frozen.candidate_closes,
                             [Leg('sell', '515800', 3000), Leg('buy', '600995', 100, 'A通用'), Leg('buy', '515800', 100)],
                             cash=frozen.cash, total_assets=frozen.total_assets, risk_policy=PARAMETERS,
                             pool_drawdown=frozen.pool_drawdown).to_dict()
    # 600991 is already over its single-stock budget, which blocks a stock buy but not the zero-risk sleeve.
    assert [(leg['status'], leg['reason_code']) for leg in ruling['legs']] == [
        ('executable', None), ('rejected', 'position_risk_limit'), ('executable', None)]
    assert '600991' in ruling['legs'][1]['detail'] and '515800' not in ruling['reductions']

    # Policy reads (monitor, holdings check, daily brief) see stocks only; ledger performance keeps the sleeve's events.
    facts = policy_service.cycle_facts(conn, 'fixture')
    held = {row['code'] for row in policy_service.engine.evaluate_holdings_check(
        facts, {}, now=AS_OF, market_snapshot=None).checks}
    traded = {f.cycle.code for f in facts if f.events}
    assert '515800' not in held and held and '515800' in traded


def sleeve_snapshot():
    parameters = scoped_parameters(max_position_risk_pct=6.0, max_portfolio_risk_pct=18.0,
                                   drawdown_halt_amount=15000, slippage_bps=10)
    holdings = {
        '600981': capital_snapshot.PricedHolding(100, 100, Decimal('22.4'), 'A', Decimal('28.00')),
        '515800': capital_snapshot.PricedHolding(10000, 10000, None, None, Decimal('1.106')),
    }
    snapshot = capital_snapshot.Snapshot(
        as_of=AS_OF, account_scope='sleeve', cash=Decimal('1000'), total_assets=Decimal('14860'),
        holdings=holdings, candidate_closes={'000982': Decimal('14.59')},
        pool_high_water=Decimal('14860'), pool_drawdown=Decimal('0'), identity='sleeve', activation_id=1,
        evidence_refs={})
    cards = {
        '600981': {'card_status': '有效', 'expected_return': 0.04, 'conservative_return': -0.02,
                   'horizon_years': 2.41, 'add_ready': False},
        '000982': {'card_status': '有效', 'expected_return': 0.1085, 'conservative_return': 0.01,
                   'horizon_years': 2.41},
    }
    return parameters, holdings, snapshot, cards


def test_cash_buys_top_up_from_the_fewest_benchmark_lots_at_the_cash_basis():
    parameters, holdings, snapshot, cards = sleeve_snapshot()
    candidates = [dict(code='000982', ready=True, card=cards['000982'], opening=dict(framework='A通用'))]

    # A holding at its card's buy threshold becomes a host add target too; one above it never does.
    addable = capital_material._material_comparisons(snapshot, parameters, {'600981': cards['600981'] | dict(add_ready=True)},
                                                     candidates)
    assert '600981' in {plan['code'] for plan in addable['cash_buys']} | {item.get('code') for item in addable['blocked_buys']}
    material = capital_material._material_comparisons(snapshot, parameters, {'600981': cards['600981']}, candidates)
    plan, = material['cash_buys']
    sale, buy = plan['legs']
    # 300 shares is the position-risk cap; 1,000 cash plus 3,100 sleeve shares cover it, 3,000 would not.
    assert (plan['funded_by'], sale, buy) == ('cash_and_benchmark', dict(side='sell', code='515800', shares=3100),
                                              dict(side='buy', code='000982', shares=300, framework='A通用'))
    assert plan['comparable'] and plan['benchmark_delta_yuan'] == -3428.6
    assert any('515800 释放 3428.60 元' in u and '未估计 ETF 期望收益' in u for u in plan['unknowns'])
    # Funding the same buy from cash alone runs short, and a switch never sells the sleeve.
    legs = [Leg('sell', '515800', 3000), Leg('buy', '000982', 300, 'A通用')]
    assert capital_material.rule(snapshot, parameters, legs)['legs'][1]['reason_code'] == 'insufficient_cash'
    assert [p['code'] for p in material['sell_to_cash']] == ['600981']
    assert {p['sell_code'] for p in material['sell_then_buy']} == {'600981'}
    assert material['basis']['benchmark'] == '515800' and material['basis']['benchmark_annual_return'] is None

    # Proceeds alone cannot buy 100 x 34; proceeds plus cash can, but hit the risk limit.
    expensive = replace(snapshot, candidate_closes={'000982': Decimal('34')})
    limited = capital_material._material_comparisons(expensive, parameters | {'max_position_risk_pct': 1},
                                                     {'600981': cards['600981']}, candidates)
    refusal, = [p for p in limited['blocked_buys'] if p['kind'] == 'sell_then_buy']
    assert refusal['reason_code'] == 'position_risk_limit'
    assert '止损风险' in refusal['detail'] and '请' not in refusal['detail']

    # The model's own evaluate_legs call on the plan reads it as a cash buy, not a switch out of an unpriced fund.
    comparison = capital_material.rule(snapshot, parameters, [Leg(**leg) for leg in plan['legs']], cards=cards)['comparison']
    assert comparison['proposed']['kind'] == 'cash_buy' and comparison['sell_to_cash'] is None
    assert comparison['proposed']['expected_net_diff_yuan'] == plan['expected_net_diff_yuan'] > 0
    # Selling the sleeve alone costs only its minimum commission and 10 bp slippage, with no stamp duty.
    alone = capital_material.rule(snapshot, parameters, [Leg('sell', '515800', 1000)], cards=cards)['comparison']['proposed']
    assert alone['comparable'] and alone['expected_net_diff_yuan'] == -6.11
    # A switch that also releases sleeve lots is judged against selling only the stock to cash.
    switch = [Leg('sell', '600981', 100), Leg('buy', '000982', 200, 'A通用')]
    plain = capital_material.rule(snapshot, parameters, switch, cards=cards)['comparison']
    mixed = capital_material.rule(snapshot, parameters, [Leg('sell', '515800', 3100), *switch], cards=cards)['comparison']
    assert mixed['proposed']['kind'] == plain['proposed']['kind'] == 'sell_then_buy'
    assert mixed['sell_to_cash'] == plain['sell_to_cash'] is not None

    # A minimal lot paid in cash must not be tested against needless sale costs at a budget edge.
    cash_only = replace(snapshot, cash=Decimal('1500'), total_assets=Decimal('15360'))
    edge_limits = parameters | {'max_position_risk_pct': 3.649}
    lot = Leg('buy', '000982', 100, 'A通用')
    whole = Leg('sell', '515800', 10000)
    assert capital_material.rule(cash_only, edge_limits, [lot])['legs'][-1]['status'] == 'executable'
    assert capital_material.rule(cash_only, edge_limits, [whole, lot])['legs'][-1]['reason_code'] == 'position_risk_limit'
    assert capital_material.cash_buy_legs(cash_only, edge_limits, lot) == [lot]

    sleeve = holdings['515800']
    for blocked in (replace(sleeve, sellable_shares=3099), replace(sleeve, suspended=True)):
        untradeable = replace(snapshot, holdings=holdings | {'515800': blocked})
        requested = Leg('buy', '000982', 300, 'A通用')
        assert capital_material.cash_buy_legs(untradeable, parameters, requested) == [requested]


def test_benchmark_breakeven_annual_return_derivation_and_inapplicable_cases():
    parameters, _, snapshot, cards = sleeve_snapshot()
    cards = {k: {fk: fv for fk, fv in v.items() if fk != 'add_ready'} for k, v in cards.items()}

    # 1. Releasing 515800 to fund a stock buy yields an exact, self-consistent breakeven annual rate.
    funded_buy = capital_material.rule(
        snapshot, parameters, [Leg('sell', '515800', 3100), Leg('buy', '000982', 300, 'A通用')], cards=cards,
    )['comparison']['proposed']
    rate = funded_buy['benchmark_breakeven_annual_return']
    assert rate is not None and rate > 0.1085  # Zero-yield cash co-funding raises the ETF breakeven hurdle.
    released = Decimal(str(-funded_buy['benchmark_delta_yuan']))
    implied_gain = released * ((Decimal(1) + Decimal(str(rate))) ** Decimal('2.41') - Decimal(1))
    assert abs(float(implied_gain) - funded_buy['expected_net_diff_yuan']) < 1.5

    # 2. Switch releasing 515800 gives breakeven for proposed, while sell_to_cash (no benchmark move) stays None.
    mixed = capital_material.rule(
        snapshot, parameters,
        [Leg('sell', '515800', 3100), Leg('sell', '600981', 100), Leg('buy', '000982', 200, 'A通用')],
        cards=cards,
    )['comparison']
    assert mixed['proposed']['benchmark_breakeven_annual_return'] is not None
    assert mixed['sell_to_cash']['benchmark_breakeven_annual_return'] is None

    # 3. Negative expected_net_diff still above -released produces a negative breakeven rate (ETF must fall).
    low_return_cards = cards | {'000982': {'card_status': '有效', 'expected_return': -0.01, 'conservative_return': -0.05, 'horizon_years': 2.0}}
    negative = capital_material.rule(
        snapshot, parameters, [Leg('sell', '515800', 3100), Leg('buy', '000982', 300, 'A通用')], cards=low_return_cards,
    )['comparison']['proposed']
    assert negative['expected_net_diff_yuan'] < 0
    assert negative['benchmark_breakeven_annual_return'] is not None and negative['benchmark_breakeven_annual_return'] < 0

    # 4. Inapplicable cases must stay None without fabricating numbers:
    # 4a. No benchmark change
    no_bench = capital_material.rule(snapshot, parameters, [Leg('sell', '600981', 100)], cards=cards)['comparison']['proposed']
    assert no_bench['benchmark_breakeven_annual_return'] is None
    # 4b. Net benchmark purchase
    buy_bench = capital_material.rule(
        snapshot, parameters, [Leg('buy', '515800', 500), Leg('sell', '600981', 100)], cards=cards,
    )['comparison']['proposed']
    assert buy_bench['benchmark_delta_yuan'] > 0 and buy_bench['benchmark_breakeven_annual_return'] is None
    # 4c. Benchmark-only sale (no stock horizon)
    bench_only = capital_material.rule(snapshot, parameters, [Leg('sell', '515800', 1000)], cards=cards)['comparison']['proposed']
    assert bench_only['benchmark_breakeven_annual_return'] is None
    # 4d. Missing valuation (not comparable)
    unvalued = capital_material.rule(
        snapshot, parameters, [Leg('sell', '515800', 3100), Leg('buy', '000982', 300, 'A通用')],
        cards={'600981': cards['600981'], '000982': None},
    )['comparison']['proposed']
    assert not unvalued['comparable'] and unvalued['benchmark_breakeven_annual_return'] is None


def test_current_monitor_applicability_across_freeze_overview_and_holdings(account, tmp_path, monkeypatch):
    from a_share_research.account import cycle_store
    from support.account_analysis import open_alert, request as analysis_request

    conn, owner = account
    directory = tmp_path / 'account-evidence'
    sha = conn.execute('SELECT opening_evidence FROM account_books').fetchone()[0]
    if not (directory / sha).exists():
        evidence.store(directory, b'fictional cash opening and trades')

    # Initially receipt 1 matches watermarks and active policy.
    frozen0 = capital_snapshot.freeze(conn)
    assert frozen0.evidence_refs['monitor_evaluation_ids'] == [1]
    current = overview.portfolio_overview(conn)
    assert current['attention'] is not None
    assert current['policy']['path'] == '/policy/evaluations/1'
    assert current['policy']['current'] is True

    # Dividend check watermark advance ONLY must NOT invalidate monitor.
    cycle_id, = conn.execute(
        "SELECT c.value ->> '$.cycle_id' FROM account_books b, json_each(b.cost_projection, '$.cycles') c "
        "WHERE b.account_id='fixture' AND c.value ->> '$.code'='600991' AND c.value ->> '$.exit_date' IS NULL"
    ).fetchone()
    cycle_store.advance_dividend_watermark(conn, 'fixture', cycle_id, '2026-12-01',
                                           expected_version=None, actor_key_id=owner.key_id)
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == [1]
    current = overview.portfolio_overview(conn)
    assert current['attention'] is not None
    assert current['policy']['path'] == '/policy/evaluations/1'
    assert current['policy']['current'] is True

    # 1. Re-activating the SAME policy (same identity, new activation_id) invalidates monitor everywhere without fallback.
    active = registry.read_activation(conn)
    act2 = registry.activate(conn, active['identity'], expected_id=active['id'],
                             request_id='reactivate-same', reason='same-policy-reactivation')
    frozen1 = capital_snapshot.freeze(conn)
    assert frozen1.evidence_refs['monitor_evaluation_ids'] == []
    _, _, material1, _ = capital_material.prepare_session(conn)
    assert '监控缺失' in material1['monitor']['note'] and not frozen1.review_items
    assert material1['position_references']['portfolio_risk_pct'] > 0
    assert '600991' in material1['position_references']['reference_reductions']
    assert overview.portfolio_overview(conn)['attention'] is None
    assert overview.portfolio_overview(conn)['policy']['current'] is False
    assert holdings_context.freeze(conn, '600991', frozen_at=AS_OF.isoformat())['monitor'] is None
    assert overview.monitor_detail(conn, 1)['id'] == 1

    # Save fresh monitor #2 under activation 2 via real cycle_facts capture.
    monkeypatch.setattr(market, 'quote_session', lambda now: AS_OF.date().isoformat())

    def save_fresh_monitor(req_id: str, activation_id: int) -> dict:
        return policy_service.evaluate_monitor(conn, owner, tmp_path / 'app.db', req_id, activation_id)

    mon2 = save_fresh_monitor('mon-2', act2['id'])
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == [mon2['id']]
    assert holdings_context.freeze(conn, '600991', frozen_at=AS_OF.isoformat())['monitor']['evaluation_id'] == mon2['id']

    # 2. Holding thesis revision invalidates monitor #2 (and never falls back to #1).
    current_rev = cycle_store.current(conn, 'fixture', cycle_id)
    cycle_store.update(conn, 'fixture', cycle_id,
                       analysis_request((conn, owner, directory, sha), [open_alert()], version=current_rev['version']),
                       actor_key_id=owner.key_id)
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == []
    assert overview.portfolio_overview(conn)['attention'] is None
    assert holdings_context.freeze(conn, '600991', frozen_at=AS_OF.isoformat())['monitor'] is None

    # Save fresh monitor #3, then 3. Observation watermark change invalidates it.
    mon3 = save_fresh_monitor('mon-3', act2['id'])
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == [mon3['id']]
    ledger.observe(conn, owner, 'fixture',
                   ledger.Observation(observed_at='2026-12-01T17:30:00+08:00', total_assets='21925'),
                   directory, sha)
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == []
    assert overview.portfolio_overview(conn)['attention'] is None
    assert overview.company_overview(conn, '600991')['policy']['current'] is False
    assert holdings_context.freeze(conn, '600991', frozen_at=AS_OF.isoformat())['monitor'] is None

    # 4. Corrupt latest monitor receipt must raise PolicyError in freeze rather than silently passing or falling back.
    mon4 = save_fresh_monitor('mon-4', act2['id'])
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute("UPDATE policy_evaluations SET result='{}' WHERE id=?", (mon4['id'],))
    with pytest.raises(registry.PolicyError, match='损坏'):
        capital_snapshot.freeze(conn)


def _publish_blind_fixture(conn, code: str, *, close: float, support: float, horizon: float,
                           created_at: datetime, paired: bool = True, annual_return: float = 0.18,
                           verdict: str = '值得继续研究') -> None:
    """Publish a single or paired blind report carrying full valuation.at inputs."""
    probs = {'保守': 0.25, '中性': 0.5, '乐观': 0.25}
    cap = close * 10
    target = 0.04 if code == '600991' else annual_return
    exit_date = (date(2026, 12, 1) + timedelta(days=round(horizon * 365.25))).isoformat()
    scenarios = {
        name: dict(exit_cap=round(cap * ((1 + rate) ** horizon), 2), dividends=0, annual_return=rate)
        for name, rate in (('保守', target - 0.05), ('中性', target), ('乐观', target + 0.05))
    }
    body = dict(
        verdict=verdict, summary='研究依据',
        stance_calc=dict(action='等价格', price=support, valid_until='2026-12-20'),
        valuation_calc=dict(
            close=close, market_cap=cap, horizon=horizon, exit_date=exit_date, r=0.1, r_low=0.06,
            scenarios=scenarios,
            v2=dict(rule='v2', probabilities=probs, support_below=support, annual_return=target, zone='测算支持区'),
        ),
        risks=[dict(text='成本波动')], gaps=['核实下期订单'],
    )
    _publish_pair(conn, code, body, created_at=created_at, paired=paired)


def _publish_pair(conn, code, body, *, created_at=AS_OF, paired=True):
    steps = [({}, created_at)]
    if paired:
        steps.append((BlindSecondCheckRun().db_fields(), created_at + timedelta(seconds=10)))
    for idx, (extra_fields, stamp) in enumerate(steps):
        req_at = stamp.isoformat()
        fin_at = (stamp + timedelta(seconds=5)).isoformat()
        run_id = db.create_run(conn, code, status='done', created_at=req_at, **extra_fields)
        data = dict(market_date=created_at.date().isoformat(), capture=f'{code}-{idx}-{req_at}', extra={'context': []})
        db.update_run(conn, run_id, created_at=req_at, finished_at=fin_at,
                      identity=json.dumps({'contract': contract.JUDGMENT_CONTRACT}))
        db.save_material(conn, run_id, dict(version=1, data=data))
        insert_captured_report(conn, run_id, code, f'样本{code}', '2026-09-30', True, body['verdict'], body)


def prior_switch_env(conn, owner, monkeypatch, *, extra_days=(), include_600997=False):
    """Shared quote, close-history, batch, and card helpers for previous_change tests."""
    day_prior = datetime.fromisoformat('2026-11-30T15:00:00+08:00')
    day_today = datetime.fromisoformat('2026-12-01T15:00:00+08:00')
    quote_prices = {'600991': 10.0, '600993': 8.5, '600994': 6.0, '600995': 7.0,
                    '600996': 12.0, '600997': 10.0, '600998': 10.0}
    suspended: set[str] = {'600992'}
    ind_codes = {'600996': '食品', '600997': '食品'} if include_600997 else {'600996': '食品'}
    industries_map = MarketDataResult(ind_codes, 'ok', 'tushare.stock_basic', day_today.isoformat())

    all_days = list(DAYS) + [date.fromisoformat(d) for d in extra_days]
    full_history = {
        '600991': ['10.02', '15', '14', '10'],
        '600992': [None, '12', '11', '11'],
        '600993': [None, None, '9', '8.5'],
        '600994': [None, None, None, '6'],
    }
    monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {
        day: Decimal(full_history[code][min(idx, len(full_history[code]) - 1)])
        for idx, day in enumerate(all_days)
        if full_history[code][min(idx, len(full_history[code]) - 1)] is not None})

    def mock_quotes(codes, industry_cache, quote_day=None, **options):
        qday = quote_day or '2026-12-01'
        out = {c: (None if c in suspended else PriceQuote(quote_prices[c], qday, '15:00:00', 'fixture', suspended=False))
               for c in codes}
        return out, industries_map

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', mock_quotes)

    group_rows = [dict(code='600996.SH', name='候选A')]
    q5_codes = ['600996.SH']
    if include_600997:
        group_rows.append(dict(code='600997.SH', name='候选B'))
        q5_codes.append('600997.SH')
    conn.execute(
        "INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
        (day_prior.isoformat(), json.dumps(tracked_groups(group_rows, q5=q5_codes, small=[], sq3=[]))),
    )

    def set_day(dt: datetime, days_subset=None):
        monkeypatch.setattr(db, 'now', lambda: dt.isoformat())
        days = set(all_days) if days_subset is None else set(days_subset)
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: days)

    def publish_card(code: str, *, created_at: datetime, stance_calc: dict, support_below: float | None,
                     is_second_check: bool = False) -> int:
        extra = BlindSecondCheckRun().db_fields() if is_second_check else {}
        req_at = created_at.isoformat()
        fin_at = (created_at + timedelta(seconds=5)).isoformat()
        run_id = db.create_run(conn, code, status='done', created_at=req_at, **extra)
        data = dict(market_date=created_at.date().isoformat(), capture=f'{code}-{req_at}', extra={'context': []})
        db.update_run(conn, run_id, created_at=req_at, finished_at=fin_at,
                      identity=json.dumps({'contract': contract.JUDGMENT_CONTRACT}))
        db.save_material(conn, run_id, dict(version=1, data=data))
        v2 = dict(rule='v2', probabilities={'保守': 0.25, '中性': 0.5, '乐观': 0.25},
                  annual_return=0.18, zone='测算支持区', support_below=support_below)
        body = dict(
            verdict='值得继续研究', summary='研究依据', stance_calc=stance_calc,
            valuation_calc=dict(
                close=10.5, market_cap=105.0, horizon=2.0, exit_date='2028-12-01', r=0.1, r_low=0.06,
                scenarios={name: dict(exit_cap=140.0, dividends=0, annual_return=0.18) for name in ('保守', '中性', '乐观')},
                v2=v2,
            ),
            risks=[dict(text='成本波动')], gaps=['核实下期订单'],
        )
        return insert_captured_report(conn, run_id, code, f'样本{code}', '2026-09-30', True, body['verdict'], body)

    def save_switch(snap, params, legs, changes, *, close_day: str, cards=None):
        proposal = dict(decision='change', holdings={code: dict(reason='调仓') for code in snap.holdings}, changes=changes,
                        review_responses=dict.fromkeys(snap.review_ids, '减仓，降低单股风险'))
        return capital_recommendations.save(
            conn, request_id=capital_recommendations.task_key(snap.account_scope, close_day),
            created_by=owner.key_id, snapshot=snap, proposal=proposal,
            ruling=capital_material.rule(snap, params, legs, cards=cards),
            candidate_codes=snap.candidate_closes, close_day=close_day,
        )

    return dict(day_prior=day_prior, day_today=day_today, quote_prices=quote_prices, suspended=suspended,
                industries_map=industries_map, set_day=set_day, publish_card=publish_card, save_switch=save_switch)


def test_previous_change_lifecycle_and_invalidations(account, monkeypatch):
    conn, owner = account
    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T08:00:00+08:00')
    snapshot, parameters, material, _ = capital_material.prepare_session(conn)
    assert 'previous_change' not in material
    legs = [Leg('sell', '600991', 100)]
    proposal = dict(decision='change', holdings={code: dict(reason='维持') for code in snapshot.holdings},
                    review_responses=dict.fromkeys(snapshot.review_ids, '减仓，降低单股风险'),
                    changes=[dict(legs=[dict(side='sell', code='600991', shares=100)], funding_source='减持',
                                  destination='现金', reason_vs_keep='降险', invalidating_evidence='回款改善',
                                  valid_until='2026-12-03')])
    saved_prev = capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snapshot.account_scope, '2026-11-30'),
        created_by=owner.key_id, snapshot=snapshot, proposal=proposal,
        ruling=capital_material.rule(snapshot, parameters, legs),
        candidate_codes=snapshot.candidate_closes, close_day='2026-11-30',
    )
    _, _, again, _ = capital_material.prepare_session(conn)
    prev = again['previous_change']
    assert prev['recommendation_id'] == saved_prev['id']
    assert (prev['close_day'], prev['ledger_status'], prev['net_shares'], prev['valid_until']) == (
        '2026-11-30', 'no_postings', {'600991': -100}, '2026-12-03')
    assert prev['legs'] == [dict(index=0, change=0, side='sell', code='600991', shares=100, valid_until='2026-12-03')]
    assert prev['today_reevaluation']['feasible'] is True and prev['today_reevaluation']['blockers'] == []

    # Superseded same-day records must not become previous_change; book divergence also clears it.
    keep_same_day = dict(decision='keep', holdings={c: dict(reason='维持') for c in snapshot.holdings},
                         review_responses=dict.fromkeys(snapshot.review_ids, '维持，回款稳定'),
                         changes=[], keep_reason='盘后先观察')
    same_day_saved = capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snapshot.account_scope, '2026-12-01'),
        created_by=owner.key_id, snapshot=snapshot, proposal=keep_same_day,
        ruling=capital_material.rule(snapshot, parameters, []),
        candidate_codes=snapshot.candidate_closes, close_day='2026-12-01',
    )
    _, _, same_day_again, _ = capital_material.prepare_session(conn)
    assert same_day_again['previous_change']['recommendation_id'] == saved_prev['id']
    overview_prev = overview.capital_recommendation(conn, snapshot.account_scope, same_day_saved['id'])['recommendation']['versus_previous']
    assert overview_prev['recommendation_id'] == saved_prev['id']
    with monkeypatch.context() as patch:
        freeze = capital_snapshot.freeze
        patch.setattr(capital_snapshot, 'freeze', lambda *a, **k: replace(freeze(*a, **k), cash=snapshot.cash + 1))
        assert 'previous_change' not in capital_material.prepare_session(conn)[2]

    env = prior_switch_env(conn, owner, monkeypatch, extra_days=('2026-12-02', '2026-12-03', '2026-12-04'))
    _publish_blind_fixture(conn, '600996', close=12.0, support=13.0, horizon=2.0,
                           created_at=env['day_prior'], paired=True, annual_return=0.16)
    day_d2 = datetime.fromisoformat('2026-12-02T16:00:00+08:00')
    day_d3 = datetime.fromisoformat('2026-12-03T15:00:00+08:00')
    day_d4 = datetime.fromisoformat('2026-12-04T15:00:00+08:00')
    env['set_day'](day_d2, set(DAYS) | {date(2026, 12, 2)})
    # On the next close day, the intermediate keep stops looking past it to the earlier change.
    snap_d2, params_d2, after_keep, _ = capital_material.prepare_session(conn)
    assert 'previous_change' not in after_keep
    assert snap_d2.previous_decision.decision == 'keep'
    ready = next(item for item in snap_d2.citable_evidence if item.code == '600996' and '开仓资格' in item.text)

    # 1. Mixed valid_until: sell expires 2026-12-03, buy stays valid until 2026-12-10 -> whole prior plan infeasible on 2026-12-03.
    legs_prev = [Leg('sell', '600991', 100), Leg('buy', '600996', 100, 'E消费')]
    mixed_rec = env['save_switch'](snap_d2, params_d2, legs_prev, [
        dict(legs=[dict(side='sell', code='600991', shares=100)], funding_source='600991',
             destination='现金', reason_vs_keep='降险', invalidating_evidence='回款改善', valid_until='2026-12-03'),
        dict(legs=[dict(side='buy', code='600996', shares=100, framework='E消费')], funding_source='现金',
             destination='600996', evidence_ids=[ready.id], reason_vs_keep='换仓',
             invalidating_evidence='毛利率下滑', valid_until='2026-12-10'),
    ], close_day='2026-12-02')
    assert mixed_rec['close_day'] == '2026-12-02'

    env['set_day'](day_d3, set(DAYS) | {date(2026, 12, 2), date(2026, 12, 3)})
    snap_d3, params_d3, mat_mixed, _ = capital_material.prepare_session(conn)
    reeval_mixed = mat_mixed['previous_change']['today_reevaluation']
    assert reeval_mixed['feasible'] is False and reeval_mixed['plan'] is None
    assert any(b['reason_code'] == 'expired' and b['code'] == '600991' for b in reeval_mixed['blockers'])
    assert mat_mixed['comparisons']['keep']['vs_previous']['comparable'] is False
    assert all('vs_previous' not in row for key in ('sell_to_cash', 'cash_buys', 'sell_then_buy')
               for row in mat_mixed['comparisons'][key])

    # 2. Valid expiry on all legs on 2026-12-03, then on 2026-12-04 candidate 600996 rises above 13.0 -> disqualified ('ineligible').
    env['save_switch'](snap_d3, params_d3, legs_prev, [
        dict(legs=[dict(side='sell', code='600991', shares=100),
                   dict(side='buy', code='600996', shares=100, framework='E消费')],
             funding_source='600991', destination='600996', reason_vs_keep='换仓',
             invalidating_evidence='毛利率下滑', valid_until='2026-12-10'),
    ], close_day='2026-12-03')
    env['set_day'](day_d4)
    env['quote_prices']['600996'] = 14.0
    _, _, mat_disq, _ = capital_material.prepare_session(conn)
    reeval_disq = mat_disq['previous_change']['today_reevaluation']
    assert reeval_disq['feasible'] is False and reeval_disq['plan'] is None
    assert any(b['reason_code'] == 'ineligible' and b['code'] == '600996' for b in reeval_disq['blockers'])

    # 3. Funding leg failed ("筹资腿失效"): candidate price returns to 12.0, but funding leg 600991 becomes suspended -> insufficient_sellable.
    env['quote_prices']['600996'] = 12.0
    env['suspended'].add('600991')
    _, _, mat_funding_fail, _ = capital_material.prepare_session(conn)
    reeval_fund = mat_funding_fail['previous_change']['today_reevaluation']
    assert reeval_fund['feasible'] is False and reeval_fund['plan'] is None
    assert any(b['reason_code'] == 'insufficient_sellable' and b['code'] == '600991' for b in reeval_fund['blockers'])
    assert mat_funding_fail['comparisons']['keep']['vs_previous']['comparable'] is False
    assert all('vs_previous' not in row for key in ('sell_to_cash', 'cash_buys', 'sell_then_buy')
               for row in mat_funding_fail['comparisons'][key])


def test_previous_change_valuation_evidence_and_cutoffs(account, monkeypatch):
    from decimal import ROUND_HALF_UP, localcontext as dec_ctx

    conn, owner = account
    conn.execute("DELETE FROM reports WHERE body='{}'")
    env = prior_switch_env(conn, owner, monkeypatch, extra_days=('2026-12-02', '2026-12-03'), include_600997=True)
    day_prior, day_today = env['day_prior'], env['day_today']
    quote_prices = env['quote_prices']

    _publish_blind_fixture(conn, '600991', close=10.0, support=9.0, horizon=3.0, created_at=day_prior, paired=False)
    _publish_blind_fixture(conn, '600996', close=12.0, support=13.0, horizon=3.0, created_at=day_prior, paired=True)
    _publish_blind_fixture(conn, '600997', close=10.0, support=12.0, horizon=1.5, created_at=day_prior, paired=True)

    # Day 1 (2026-11-30): save a switch (sell 600991 100 + buy 600996 100) WITHOUT comparison first to test missing old valuation.
    env['set_day'](day_prior, {date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)})
    snap_prev, params_prev, _, _ = capital_material.prepare_session(conn)
    legs_prev = [Leg('sell', '600991', 100), Leg('buy', '600996', 100, 'E消费')]
    env['save_switch'](snap_prev, params_prev, legs_prev, [
        dict(legs=[dict(side='sell', code='600991', shares=100),
                   dict(side='buy', code='600996', shares=100, framework='E消费')],
             funding_source='减持600991', destination='买入600996', reason_vs_keep='预期更高',
             invalidating_evidence='毛利率下滑', valid_until='2026-12-10'),
    ], close_day='2026-11-30')

    # Day 2 (2026-12-01): price of 600996 changes without new card (12.0 -> 11.5), completed scan in between.
    quote_prices['600996'] = 11.5
    conn.execute("INSERT INTO scans(status,requested_at,started_at,finished_at,summary) VALUES ('done',?,?,?,?)",
                 (day_prior.isoformat(), '2026-12-01T10:00:00+08:00', '2026-12-01T10:05:00+08:00',
                  json.dumps({'announcements_succeeded': ['600991', '600996']})))
    env['set_day'](day_today, set(DAYS))
    snap_today, params_today, mat_today, prior_ctx = capital_material.prepare_session(conn)
    assert prior_ctx is not None and prior_ctx.feasible is True

    prev_blk = mat_today['previous_change']
    assert prev_blk['ledger_status'] == 'no_postings'
    assert prev_blk['original_day']['comparable'] is False and prev_blk['original_day']['expected_net_diff_yuan'] is None
    assert prev_blk['today_reevaluation']['feasible'] is True and prev_blk['today_reevaluation']['plan']['comparable'] is True

    # The same card at a price that moves the estimate by under 3pp is not new evidence.
    assert [item.id for item in snap_today.citable_evidence] == ['R1']

    # Identical legs via rule(..., previous=prior_ctx) must give vs_previous == 0.0 across all diff fields.
    cards_all = dict(mat_today['holding_cards']) | {c['code']: c['card'] for c in mat_today['candidates']}
    vp_zero = capital_material.rule(snap_today, params_today, legs_prev, cards=cards_all, previous=prior_ctx)['comparison']['vs_previous']
    assert vp_zero['comparable'] is True
    assert (vp_zero['expected_net_diff_yuan'], vp_zero['conservative_net_diff_yuan'],
            vp_zero['known_cost_diff_yuan'], vp_zero['drift_3pp_yuan']) == (0.0, 0.0, 0.0, 0.0)

    # Different horizons (1.5y vs 3.0y) fold both plans with shared horizon=1.5y against independent Decimal math.
    alt_15y = next(item for item in mat_today['comparisons']['sell_then_buy']
                   if item['sell_code'] == '600991' and item['buy_code'] == '600997')
    vp_alt = alt_15y['vs_previous']
    assert vp_alt['comparable'] is True and vp_alt['horizon_years'] == 1.5

    def independent_expected_and_cost(plan_legs: list[dict]) -> tuple[float, float]:
        net_mv: dict[str, Decimal] = {}
        total_cost = Decimal(0)
        for leg in plan_legs:
            code, shares, side = leg['code'], Decimal(leg['shares']), leg['side']
            close = Decimal(str(quote_prices[code]))
            mv = close * shares
            fill = close * (Decimal('1.001') if side == 'buy' else Decimal('0.999'))
            turnover = (shares * fill).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            commission = max(Decimal('5'), (turnover * Decimal('0.00025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
            transfer = (turnover * Decimal('0.00001')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            stamp = (turnover * Decimal('0.0005')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if side == 'sell' else Decimal(0)
            fees = commission + transfer + stamp
            total_cost += (turnover - mv + fees) if side == 'buy' else (mv - turnover + fees)
            net_mv[code] = net_mv.get(code, Decimal(0)) + (mv if side == 'buy' else -mv)
        gross = Decimal(0)
        with dec_ctx() as ctx:
            ctx.prec = 40
            for code, mv in net_mv.items():
                rate = Decimal(str(cards_all[code]['expected_return']))
                mult = (Decimal(1) + rate) ** Decimal('1.5') - Decimal(1)
                gross += mv * mult if mv > 0 else -((-mv) * mult)
        return float(round(gross - total_cost, 2)), float(round(total_cost, 2))

    cur_exp, cur_cost = independent_expected_and_cost(alt_15y['legs'])
    prev_exp, prev_cost = independent_expected_and_cost([dict(side='sell', code='600991', shares=100),
                                                        dict(side='buy', code='600996', shares=100)])
    assert vp_alt['current_expected_net_diff_yuan'] == cur_exp
    assert vp_alt['previous_today_expected_net_diff_yuan'] == prev_exp
    assert vp_alt['known_cost_diff_yuan'] == float(Decimal(str(cur_cost)) - Decimal(str(prev_cost)))
    assert vp_alt['expected_net_diff_yuan'] == float(Decimal(str(cur_exp)) - Decimal(str(prev_exp)))
    assert any('1.50 年' in note for note in vp_alt['notes'])

    # Card changed without price change ("换卡未换价")
    quote_prices['600996'] = 12.0
    monkeypatch.setattr(db, 'now', lambda: '2026-12-01T18:00:00+08:00')
    _publish_blind_fixture(conn, '600996', close=12.0, support=12.5, horizon=3.0,
                           created_at=datetime.fromisoformat('2026-12-01T18:00:00+08:00'), paired=True)
    snap_rerun, _, mat_rerun, _ = capital_material.prepare_session(conn)
    assert next(c for c in mat_rerun['candidates'] if c['code'] == '600996')['thresholds'] == [12.5, 12.5]
    assert [item.id for item in snap_rerun.citable_evidence] == ['R1']

    # Missing today's valid valuation -> vs_previous returns comparable=False instead of fabricating a diff.
    broken_cards = cards_all | {'600996': dict(card_status='待复核', note='触发公告核查', expected_return=None, horizon_years=None)}
    incomparable = capital_material.rule(snap_today, params_today, [Leg(**leg) for leg in alt_15y['legs']],
                                         cards=broken_cards, previous=prior_ctx)
    assert incomparable['comparison']['vs_previous']['comparable'] is False
    assert '600996' in incomparable['comparison']['vs_previous']['reason']

    # A lapsed threshold loses the opening qualification, then one cutoff covers fetch_monitor_price_quotes.
    day_d2 = datetime.fromisoformat('2026-12-02T15:00:00+08:00')
    day_d3 = datetime.fromisoformat('2026-12-03T15:00:00+08:00')
    env['set_day'](day_d2, set(DAYS) | {date(2026, 12, 2)})
    env['publish_card']('600996', created_at=day_d2,
                        stance_calc=dict(action='等价格', price=11.5, valid_until='2026-12-02'), support_below=None)
    env['publish_card']('600996', created_at=day_d2 + timedelta(seconds=10),
                        stance_calc=dict(action='等价格', price=11.0, valid_until='2026-12-20'), support_below=11.0,
                        is_second_check=True)
    quote_prices['600996'] = 10.5
    snap_d2, params_d2, mat_d2, _ = capital_material.prepare_session(conn)
    visible = capital_material.for_model(mat_d2)['candidates']
    snap_d2 = replace(snap_d2, candidate_evidence=capital_material.candidate_evidence(mat_d2, (c['code'] for c in visible)))
    cand_cards = {c['code']: c['card'] for c in mat_d2['candidates']}
    # A different size starts a new plan, so the next day compares with this snapshot instead of the first one.
    report_ev = capital_recommendations.DecisionEvidence('E1', '600996', '毛利率改善', True)
    snap_d2 = replace(snap_d2, citable_evidence=(report_ev,))
    env['save_switch'](snap_d2, params_d2, [legs_prev[0], Leg('buy', '600996', 200, 'E消费')], [
        dict(legs=[dict(side='sell', code='600991', shares=100),
                   dict(side='buy', code='600996', shares=200, framework='E消费')],
             funding_source='600991', destination='600996', evidence_ids=[report_ev.id], reason_vs_keep='预期更高',
             invalidating_evidence='毛利率下滑', valid_until='2026-12-10'),
    ], close_day='2026-12-02', cards=mat_d2['holding_cards'] | cand_cards)

    env['set_day'](day_d3)
    snap_d3, _, mat_d3, prior_d3 = capital_material.prepare_session(conn)
    assert prior_d3 is not None and prior_d3.feasible is False
    assert mat_d3['previous_change']['today_reevaluation']['feasible'] is False
    assert any(b['reason_code'] == 'ineligible' and b['code'] == '600996'
               for b in mat_d3['previous_change']['today_reevaluation']['blockers'])
    assert [(item.code, item.text) for item in snap_d3.citable_evidence if item.id.startswith('E')] == [
        ('600996', '开仓资格由就绪转为未就绪')]

    # Unified cutoff: report and scan_event arriving during fetch_monitor_price_quotes advance snapshot.as_of together.
    clock_now = [day_d3]

    def mock_quotes_publish_during_fetch(codes, industry_cache, quote_day=None, **options):
        later = datetime.fromisoformat('2026-12-03T15:02:00+08:00')
        clock_now[0] = later
        env['publish_card']('600996', created_at=later - timedelta(seconds=30),
                            stance_calc=dict(action='等价格', price=12.0, valid_until='2026-12-20'), support_below=12.0,
                            is_second_check=True)
        conn.execute(
            "INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) "
            "VALUES (1,'600996','doc-1','重大合同','2026-12-03','https://example.com','major_risk',1,?,'covered')",
            ((later - timedelta(seconds=10)).isoformat(),),
        )
        return ({c: (None if c == '600992' else PriceQuote(quote_prices[c], quote_day or '2026-12-03', '15:00:00', 'fixture', suspended=False))
                 for c in codes}, env['industries_map'])

    monkeypatch.setattr(db, 'now', lambda: clock_now[0].isoformat())
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', mock_quotes_publish_during_fetch)
    snap_cut, _, _, _ = capital_material.prepare_session(conn)
    assert snap_cut.as_of == datetime.fromisoformat('2026-12-03T15:02:00+08:00')
    assert any(item.code == '600996' and '重大合同' in item.text for item in snap_cut.citable_evidence)


@pytest.mark.parametrize('expected,conservative,drift,label', [
    (-923, 3292, 556, '代价超过误差'),
    (-861, 2623, 544, '代价超过误差'),
    (-915, None, 522, '代价超过误差'),
    (-608, 3158, 592, '代价超过误差'),
    (-592, 3158, 592, '误差范围内'),
    (592, None, 592, '误差范围内'),
    (592.01, None, 592, '改善超过误差'),
    (None, None, None, '未知'),
    (-5, -5, 0.0, '未知'),  # Only the benchmark sleeve moves.
    (0.0, 0.0, 0.0, '误差范围内'),
])
def test_capital_tradeoff(expected, conservative, drift, label):
    plan = dict(expected_net_diff_yuan=expected, conservative_net_diff_yuan=conservative, drift_3pp_yuan=drift)
    assert capital_material._classified(plan) == plan | dict(tradeoff=label)


@pytest.fixture
def evidence_days(account, monkeypatch):
    """Three holdings at their first stop, decided day after day on the same ledger; selling any costs more than drift."""
    conn, owner = account
    base = capital_snapshot.freeze(conn)
    sizes = {'601600': 900, '603606': 200, '002648': 300}
    holdings = {code: capital_recommendations.PricedHolding(
        shares, shares, Decimal(9), 'A通用', Decimal(10), stop_loss_15=Decimal('10.2'))
        for code, shares in sizes.items()}

    def publish(code, *, annual_return=0.05, at=AS_OF):
        _publish_blind_fixture(conn, code, close=10, support=8, horizon=3, annual_return=annual_return,
                               created_at=at, paired=False)

    for code in sizes:
        publish(code)

    def prepare(day, *, cash=base.cash):
        now = AS_OF.replace(day=day)
        monkeypatch.setattr(db, 'now', lambda: now.isoformat())
        frozen = replace(base, close_day=now.date(), as_of=now, cash=cash, holdings=holdings,
                         total_assets=cash + sum(h.close * h.shares for h in holdings.values()),
                         holding_names=dict.fromkeys(holdings), monitor=None,
                         review_items=capital_snapshot._review_items(holdings, None))
        monkeypatch.setattr(capital_snapshot, 'freeze', lambda *a, **kw: frozen)
        return capital_material.prepare_session(conn)

    def submit(session, code=None, ids=(), shares=None):
        snap, params, material, previous = session
        legs, changes = [], []
        if code:
            size = shares or sizes[code]
            legs = [Leg('sell', code, size)]
            changes = [dict(legs=[dict(side='sell', code=code, shares=size)], evidence_ids=list(ids),
                            funding_source=code, destination='现金', reason_vs_keep='订单风险上升',
                            invalidating_evidence='回款改善', valid_until='2026-12-25')]
        proposal = dict(decision='change' if code else 'keep', changes=changes,
                        holdings={c: dict(reason='已核对订单风险') for c in holdings},
                        review_responses=dict.fromkeys(snap.review_ids, '已核对止损风险'))
        if not code:
            proposal['keep_reason'] = '暂无新增风险'
        day = snap.close_day.isoformat()
        return capital_recommendations.save(
            conn, request_id=capital_recommendations.task_key(snap.account_scope, day), created_by=owner.key_id,
            snapshot=snap, proposal=proposal, close_day=day, candidate_codes=(),
            ruling=capital_material.rule(snap, params, legs, cards=material['holding_cards'], previous=previous))

    return SimpleNamespace(conn=conn, base=base, holdings=holdings, publish=publish, prepare=prepare, submit=submit)


def review_ids(session):
    return {item.code: item.id for item in session[0].citable_evidence if item.id.startswith('R')}


def test_sale_costing_more_than_drift_needs_evidence_about_what_it_sells(evidence_days):
    days = evidence_days
    stopped = days.holdings.copy()
    days.holdings.update({code: replace(h, stop_loss_15=None) for code, h in stopped.items()})
    no_stop = days.prepare(14)
    assert not no_stop[0].citable_evidence
    with pytest.raises(capital_recommendations.ProposalError, match='代价超过误差'):
        days.submit(no_stop, '601600')

    days.holdings.update(stopped)
    first = days.prepare(14)
    assert not first[0].ready_codes
    assert all(p['tradeoff'] == '代价超过误差' for p in first[2]['comparisons']['sell_to_cash'])
    stops = review_ids(first)
    with pytest.raises(capital_recommendations.ProposalError, match='代价超过误差'):
        days.submit(first, '601600', [stops['603606']])
    with pytest.raises(capital_recommendations.ProposalError, match='E99'):
        days.submit(first, '601600', ['E99'])
    saved = days.submit(first, '601600', [stops['601600']])
    assert saved['ruling']['comparison']['proposed']['tradeoff'] == '代价超过误差'
    assert saved['snapshot']['citable_evidence'] == first[2]['snapshot']['citable_evidence']
    assert days.submit(first, '601600', [stops['601600']]) == saved


def test_changed_verdict_keeps_the_return_counterpoint(evidence_days, monkeypatch):
    days = evidence_days
    days.submit(days.prepare(15))
    published = AS_OF.replace(day=16, hour=9)
    monkeypatch.setattr(db, 'now', published.isoformat)
    _publish_blind_fixture(days.conn, '002648', close=10, support=8, horizon=3, annual_return=.05,
                           created_at=published, paired=False, verdict='需要谨慎')
    item, = [e for e in days.prepare(16)[0].citable_evidence if e.is_new]
    assert item.code == '002648' and '需要谨慎' in item.text
    # The changed label must not hide that both reports have identical economics.
    before, after = item.text.split('期望年化 ')[1].split(' → ')
    assert before == after


def test_standing_plan_repeats_freely_but_a_different_one_needs_its_own_new_evidence(evidence_days):
    days = evidence_days
    first = days.prepare(16)
    stops = review_ids(first)
    days.submit(first, '603606', [stops['603606']])

    days.holdings['002648'] = replace(days.holdings['002648'], close=Decimal('10.01'))
    tomorrow = days.prepare(17)
    with pytest.raises(capital_recommendations.ProposalError, match='换案'):
        days.submit(tomorrow, '002648', [stops['002648']])
    with pytest.raises(capital_recommendations.ProposalError, match='换案'):
        days.submit(tomorrow, '603606', [stops['603606']], shares=100)
    days.submit(tomorrow, '603606', [stops['603606']])

    days.publish('601600', annual_return=0.15, at=AS_OF.replace(day=18, hour=10))
    unrelated = days.prepare(18)
    report_item, = [item for item in unrelated[0].citable_evidence if item.is_new]
    assert report_item.code == '601600'
    with pytest.raises(capital_recommendations.ProposalError, match='换案'):
        days.submit(unrelated, '002648', [stops['002648'], report_item.id])
    days.publish('002648', annual_return=0.15, at=AS_OF.replace(day=18, hour=11))
    last = days.prepare(18)
    report_item, = [item for item in last[0].citable_evidence if item.is_new and item.code == '002648']
    changed = days.submit(last, '002648', [report_item.id])
    assert capital_recommendations.get(days.conn, changed['id']) == changed


def test_evidence_accumulates_from_the_day_the_standing_plan_was_first_proposed(evidence_days):
    days = evidence_days
    first = days.prepare(18)
    stops = review_ids(first)
    days.submit(first, '002648', [stops['002648']])
    # Each day moves the estimate by under 3pp, but the same plan has stood since the 18th and the total does not.
    for day, close in ((19, '9.5'), (20, '9.05')):
        days.holdings['603606'] = replace(days.holdings['603606'], close=Decimal(close))
        session = days.prepare(day)
        moves = [e for e in session[0].citable_evidence if e.code == '603606' and '期望年化' in e.text]
        assert session[0].previous_decision.since_close_day == '2026-12-18'
        assert bool(moves) is (day == 20)
        if day == 19:
            days.submit(session, '002648', [stops['002648']])
    days.submit(session, '603606', [moves[0].id])


def test_deferred_second_stop_and_a_changed_ledger_reopen_the_decision(evidence_days):
    days = evidence_days
    days.holdings['601600'] = replace(days.holdings['601600'], close=Decimal('8.9'))
    days.submit(days.prepare(21))
    # Deferring a second-stop sale must not block the same sale on the next day.
    breached = days.prepare(22)
    stop, = [e for e in breached[0].citable_evidence if e.code == '601600' and e.id.startswith('R')]
    assert stop.is_new and '第二档' in stop.text
    days.submit(breached, '601600', [stop.id])
    # On a different ledger the earlier plan no longer binds, so an already seen stop is enough.
    moved = days.prepare(23, cash=days.base.cash + 1)
    days.submit(moved, '002648', [review_ids(moved)['002648']])
