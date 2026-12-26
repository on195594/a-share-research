"""Freeze a fictional ledger through the same projections used by monitoring."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path

import pandas as pd
import pytest

from support.continuation import insert_captured_report
from a_share_research.report import BlindSecondCheckRun
from a_share_research import api_keys, capital_material, capital_snapshot, contract, db, holdings_context, market, overview
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Event, Opening, Snapshot
from a_share_research.core.market_data import MarketDataError, MarketDataResult
from a_share_research.policy import registry, service as policy_service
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
                            lambda codes, industry_cache, quote_day=None, **options: ({code: quotes.get(code) for code in codes}, None))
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
    assert [(item['id'], item['dedup_key']) for item in material['account']['review_items']] == [
        ('R1', ['600994', 'price_stop_2']), ('R2', ['600994', 'daily_drop']),
        ('R3', ['600994', 'relative_underperformance'])]
    assert '触及第二档' in snapshot.review_items[0].text

    # The quiet reminder still binds: how often the owner is told and whether risk may grow are separate rules.
    recorded = policy_service.cycle_facts

    def watched(*args):
        cycles = recorded(*args)
        for cycle in cycles:
            cycle.analysis.l3_conditions[:] = facts.analysis.l3_conditions
        return cycles

    monkeypatch.setattr(policy_service, 'cycle_facts', watched)
    snapshot, _, material, _ = capital_material.prepare_session(conn)
    assert material['account']['holdings']['600994']['adds_paused'] is True
    ruled = capital_material.rule(snapshot, PARAMETERS, [Leg('buy', '600994', 100)])
    assert ruled['legs'][0]['reason_code'] == 'adds_paused'


def test_missing_suspended_close_prevents_freeze(account, monkeypatch):
    monkeypatch.setattr(market, 'last_close', lambda code, current, quote_day=None, **options: None)
    with pytest.raises(ValueError, match='600992.*收盘价'):
        capital_snapshot.freeze(account[0])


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
        '600981': {'card_status': '有效', 'expected_return': 0.0435, 'conservative_return': -0.02, 'horizon_years': 2.41},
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
    # At drawdown halt (>= 15,000), even a 35%-return candidate is blocked for buy legs while sell_to_cash remains open.
    halted = replace(snapshot, pool_high_water=Decimal('65000'), pool_drawdown=Decimal('15000'))
    high_cards = cards | {'000982': {'card_status': '有效', 'expected_return': 0.35, 'conservative_return': 0.1, 'horizon_years': 2.41}}
    halted_ruling = capital_material.rule(
        halted, parameters, [Leg('sell', '600981', 100), Leg('buy', '000982', 100, 'A')], cards=high_cards)
    assert halted_ruling['legs'][0]['status'] == 'executable'
    assert (halted_ruling['legs'][1]['status'], halted_ruling['legs'][1]['reason_code']) == ('rejected', 'drawdown_halt')
    assert halted_ruling['legs'][1]['executed_shares'] == 0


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

    company, = material['companies']
    bought_leg, = capital_material.rule(snapshot, parameters, [Leg('buy', '600995', 100, company['framework'])])['legs']
    assert bought_leg['status'] == 'executable'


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
                   'horizon_years': 2.41},
        '000982': {'card_status': '有效', 'expected_return': 0.1085, 'conservative_return': 0.01,
                   'horizon_years': 2.41},
    }
    return parameters, holdings, snapshot, cards


def test_benchmark_sleeve_funds_a_buy_at_the_cash_basis():
    parameters, _, snapshot, cards = sleeve_snapshot()
    funded = [Leg('sell', '515800', 3100), Leg('buy', '000982', 300, 'A通用')]
    # Funding the same buy with one lot fewer runs short.
    short = [Leg('sell', '515800', 3000), Leg('buy', '000982', 300, 'A通用')]
    assert capital_material.rule(snapshot, parameters, short)['legs'][1]['reason_code'] == 'insufficient_cash'
    # The ruling reads it as a cash buy, not a switch out of an unpriced fund.
    comparison = capital_material.rule(snapshot, parameters, funded, cards=cards)['comparison']
    plan = comparison['proposed']
    assert plan['kind'] == 'cash_buy' and comparison['sell_to_cash'] is None
    assert plan['comparable'] and plan['benchmark_delta_yuan'] == -3428.6 and plan['expected_net_diff_yuan'] > 0
    assert any('515800 释放 3428.60 元' in u and '未估计 ETF 期望收益' in u for u in plan['unknowns'])
    # Selling the sleeve alone costs only its minimum commission and 10 bp slippage, with no stamp duty.
    alone = capital_material.rule(snapshot, parameters, [Leg('sell', '515800', 1000)], cards=cards)['comparison']['proposed']
    assert alone['comparable'] and alone['expected_net_diff_yuan'] == -6.11
    # A switch that also releases sleeve lots is judged against selling only the stock to cash.
    switch = [Leg('sell', '600981', 100), Leg('buy', '000982', 200, 'A通用')]
    plain = capital_material.rule(snapshot, parameters, switch, cards=cards)['comparison']
    mixed = capital_material.rule(snapshot, parameters, [Leg('sell', '515800', 3100), *switch], cards=cards)['comparison']
    assert mixed['proposed']['kind'] == plain['proposed']['kind'] == 'sell_then_buy'
    assert mixed['sell_to_cash'] == plain['sell_to_cash'] is not None


def test_benchmark_breakeven_annual_return_derivation_and_inapplicable_cases():
    parameters, _, snapshot, cards = sleeve_snapshot()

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

    # 4. Moving a stock into the sleeve gives the return the sleeve must beat to make up for the stock.
    into_bench = capital_material.rule(
        snapshot, parameters, [Leg('buy', '515800', 500), Leg('sell', '600981', 100)], cards=cards,
    )['comparison']['proposed']
    bought, needed = into_bench['benchmark_delta_yuan'], into_bench['benchmark_breakeven_annual_return']
    assert bought > 0 and into_bench['expected_net_diff_yuan'] < 0 < needed
    sleeve_gain = bought * ((1 + needed) ** into_bench['horizon_years'] - 1)
    assert sleeve_gain + into_bench['expected_net_diff_yuan'] == pytest.approx(0, abs=1.5)
    # At a 0% sleeve these amounts would read as a clear gain or loss against the benchmark target.
    assert {plan['tradeoff'] for plan in (funded_buy, mixed['proposed'], negative, into_bench)} == {'未知'}

    # One sleeve lot beside a stock that gains more than the lot costs: even a worthless ETF leaves the plan ahead.
    rich = replace(snapshot, cash=Decimal(10000))
    strong = cards | {'000982': cards['000982'] | {'expected_return': 0.3}}
    certain = capital_material.rule(
        rich, parameters, [Leg('buy', '000982', 300, 'A通用'), Leg('buy', '515800', 100)], cards=strong,
    )['comparison']['proposed']
    assert certain['expected_net_diff_yuan'] > certain['benchmark_delta_yuan'] > 0
    assert certain['benchmark_breakeven_annual_return'] == -1

    # 5. Inapplicable cases must stay None without fabricating numbers:
    # 5a. No benchmark change
    no_bench = capital_material.rule(snapshot, parameters, [Leg('sell', '600981', 100)], cards=cards)['comparison']['proposed']
    assert no_bench['benchmark_breakeven_annual_return'] is None
    # 5b. Benchmark-only sale (no stock horizon)
    bench_only = capital_material.rule(snapshot, parameters, [Leg('sell', '515800', 1000)], cards=cards)['comparison']['proposed']
    assert bench_only['benchmark_breakeven_annual_return'] is None
    # 5c. Missing valuation (not comparable)
    unvalued = capital_material.rule(
        snapshot, parameters, [Leg('sell', '515800', 3100), Leg('buy', '000982', 300, 'A通用')],
        cards={'600981': cards['600981'], '000982': None},
    )['comparison']['proposed']
    assert not unvalued['comparable'] and unvalued['benchmark_breakeven_annual_return'] is None


def test_each_trade_is_priced_against_the_benchmark_on_its_own():
    parameters, _, snapshot, cards = sleeve_snapshot()
    rich = replace(snapshot, cash=Decimal(10000))
    # The plan total is carried by the buy; the sale of the same plan still shows what the ETF must earn.
    plan = capital_material.rule(rich, parameters, [
        Leg('sell', '600981', 100), Leg('buy', '000982', 300, 'A通用'), Leg('buy', '515800', 100)], cards=cards,
    )['comparison']['proposed']
    moves = plan['position_changes']
    # Costs raise the bar for leaving a stock and lower it for entering one.
    assert moves['600981']['benchmark_breakeven_annual_return'] > 0.04
    assert 0.09 < moves['000982']['benchmark_breakeven_annual_return'] < 0.1085
    assert moves['515800']['benchmark_breakeven_annual_return'] is None
    unvalued = capital_material.rule(rich, parameters, [Leg('sell', '600981', 100)], cards={'600981': None})
    assert unvalued['comparison']['proposed']['position_changes']['600981']['benchmark_breakeven_annual_return'] is None


def test_moving_cash_into_the_benchmark_shows_its_market_risk():
    parameters, _, snapshot, cards = sleeve_snapshot()
    snapshot = replace(snapshot, cash=Decimal(10000), total_assets=snapshot.total_assets - snapshot.cash + 10000,
                       pool_drawdown=Decimal(500))
    parameters = parameters | {'drawdown_halt_amount': 1500}
    comparison = capital_material.rule(snapshot, parameters, [Leg('buy', '515800', 5000)], cards=cards)['comparison']
    keep, plan = comparison['keep'], comparison['proposed']
    assert plan['stop_risk_change_pp'] == pytest.approx(0, abs=0.01)  # Stop risk alone would call this free.
    assert plan['market_exposure_pct'] > keep['market_exposure_pct'] and plan['fall_to_halt_pct'] < keep['fall_to_halt_pct']
    invested = snapshot.total_assets - snapshot.cash
    assert keep['fall_to_halt_pct'] == pytest.approx(float(1000 * 100 / invested), abs=0.01)
    # A fall that cannot reach the line is unknown to it, and a halted account has no room left.
    far = capital_material.rule(snapshot, parameters | {'drawdown_halt_amount': 10**6}, [Leg('sell', '515800', 100)], cards=cards)
    halted = capital_material.rule(snapshot, parameters | {'drawdown_halt_amount': 500}, [Leg('sell', '515800', 100)], cards=cards)
    assert far['comparison']['keep']['fall_to_halt_pct'] is None and halted['comparison']['keep']['fall_to_halt_pct'] == 0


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


@pytest.mark.parametrize('expected,conservative,drift,label', [
    (-923, 3292, 556, '代价超过误差'),
    (-861, 2623, 544, '代价超过误差'),
    (-915, None, 522, '代价超过误差'),
    (-608, 3158, 592, '代价超过误差'),
    (-592, 3158, 592, '误差范围内'),
    (592, None, 592, '误差范围内'),
    (592.01, None, 592, '改善超过误差'),
    (None, None, None, '未知'),
    (0.0, 0.0, 0.0, '误差范围内'),
])
def test_capital_tradeoff(expected, conservative, drift, label):
    plan = dict(expected_net_diff_yuan=expected, conservative_net_diff_yuan=conservative, drift_3pp_yuan=drift)
    assert capital_material._classified(plan) == plan | dict(tradeoff=label)
