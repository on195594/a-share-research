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
from a_share_research.report import BlindSecondCheckRun, UserQuestionRun
from a_share_research import api_keys, capital_material, capital_recommendations, capital_snapshot, contract, db, gate, market, overview
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Event, Opening, Snapshot
from a_share_research.core.market_data import MarketDataError, MarketDataResult
from a_share_research.core.providers.tushare_fundamentals import TushareFundamentalsProvider
from a_share_research.policy import registry, service as policy_service
from a_share_research.industry import industry_cache_path
from support.batches import groups as tracked_groups
from a_share_research.core.providers.sina_quotes import PriceQuote
from a_share_research.policy.portfolio_scenario import Leg, adjudicate
from a_share_research.evidence import material_hash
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
        quotes = {code: PriceQuote(price, '2026-12-01', '15:00:00', 'fixture')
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


def test_quotes_read_the_industry_cache_beside_the_database(tmp_path, monkeypatch):
    # The container HOME ('/') is not writable, so a HOME-relative cache was never found in production.
    TushareFundamentalsProvider(cache_path=tmp_path / '.cache/a_stock_lib/tushare_industry_map.json')._write_cache(
        {'600991': '铜'})
    monkeypatch.setattr(market, 'fetch_sina_batch_quotes', lambda codes: {})
    _, industry = market.fetch_monitor_price_quotes(['600991'], industry_cache_path(tmp_path))
    assert (industry.status, industry.value) == ('ok', {'600991': '铜'})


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
    assert capital_snapshot.market_breadth(day) == dict(up=1, flat=1, down=1, median_pct=0.0,
                                                       turnover_yi=103.18, up_turnover_pct=57.46)
    halt['trade_date'] = '20261211'
    assert capital_snapshot.market_breadth(day) is None
    del halt['trade_date']
    assert capital_snapshot.market_breadth(day) is None
    halt['trade_date'] = '20261214'
    rows[0][1] = '20261211'
    assert capital_snapshot.market_breadth(day) is None
    rows[0][1] = '20261214'
    rows[0][3] = 0
    assert capital_snapshot.market_breadth(day) is None
    rows.pop(0)
    assert capital_snapshot.market_breadth(day) is None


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
    ruling = adjudicate(frozen.holdings, {c: h.close for c, h in frozen.holdings.items()},
                        [Leg('buy', '600992', 100)], cash=frozen.cash,
                        total_assets=frozen.total_assets, risk_policy=policy,
                        pool_drawdown=frozen.pool_drawdown)
    assert ruling['legs'][0]['reason_code'] == 'suspended'
    assert ruling['total_assets_after'] == 21925
    with pytest.raises(registry.PolicyError, match='drawdown_halt_amount.*slippage_bps'):
        capital_snapshot.decision_parameters(conn, capital_snapshot.freeze(conn))


def test_capital_material_retains_an_archived_monitor_reference(account):
    conn, _ = account
    assert capital_material._monitor(conn, [1316]) == {'id': 1316, 'archived': True}
    assert capital_material._monitor(conn, []) is None


def test_missing_suspended_close_prevents_freeze(account, monkeypatch):
    monkeypatch.setattr(market, 'last_close', lambda code, current, quote_day=None, **options: None)
    with pytest.raises(ValueError, match='600992.*收盘价'):
        capital_snapshot.freeze(account[0])


@pytest.mark.parametrize('fetch', ['trading_days', 'closes'])
def test_unavailable_history_preserves_retryable_snapshot_error(account, monkeypatch, fetch):
    def unavailable(*args):
        raise MarketDataError('行情暂不可用')

    monkeypatch.setattr(market.CloseHistory, fetch, unavailable)
    with pytest.raises(ledger.LedgerError, match='行情暂不可用') as exc:
        capital_snapshot.freeze(account[0])
    assert exc.value.status == 503


def test_market_reads_outside_transactions(account, monkeypatch):
    conn, _ = account
    called = set()

    def check(target, name):
        original = getattr(target, name)

        def checked(*args, **kwargs):
            assert not conn.in_transaction
            called.add(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, checked)

    check(market.CloseHistory, 'trading_days')
    check(market, 'fetch_monitor_price_quotes')
    check(market, 'last_close')
    check(market.CloseHistory, 'closes')
    capital_snapshot.freeze(conn)
    assert called == {'trading_days', 'fetch_monitor_price_quotes', 'last_close', 'closes'}


def test_freeze_reprices_after_concurrent_purchase(account, tmp_path, monkeypatch):
    conn, _ = account
    fetch = market.fetch_monitor_price_quotes
    batches = []
    with closing(db.migrate_database(tmp_path / 'app.db')) as writer:
        assistant = api_keys.authenticate(writer, api_keys.create(writer, 'concurrent ledger'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional purchase and closing balance')
        batch = ledger.Batch(expected_version=1, evidence_hashes=[sha],
            events=[Event(kind='buy', code='600995', shares=100, price=7, fees=2,
                          occurred_at='2026-12-01T14:00:00+08:00')],
            position_entries={'0': dict()},
            snapshot=Snapshot(positions={'600991': 300, '600992': 100, '600993': 100, '600994': 100, '600995': 100},
                              market_values={'600991': 3000, '600992': 1100, '600993': 850, '600994': 600, '600995': 700},
                              cash=15673, total_assets=21923))

        def fetch_and_buy(codes, industry_cache, quote_day=None):
            batches.append(codes)
            if len(batches) == 1:
                receipt = ledger.submit(writer, assistant, 'fixture', batch, directory)
                assert (receipt['status'], receipt['version']) == ('posted', 2)
                initialize_open_baselines(writer, assistant, 'fixture', sha)
            return fetch(codes, industry_cache)

        monkeypatch.setattr(market, 'fetch_monitor_price_quotes', fetch_and_buy)
        frozen = capital_snapshot.freeze(conn)

    before = ['600991', '600992', '600993', '600994']
    assert batches == [before, before + ['600995']]
    assert (frozen.holdings['600995'].shares, frozen.cash, frozen.total_assets) == (100, 15673, 21923)
    assert overview.portfolio_alerts(conn) is None
    assert frozen.evidence_refs['monitor_evaluation_ids'] == []
    assert capital_material._monitor(conn, frozen.evidence_refs['monitor_evaluation_ids']) is None
    assert overview.monitor_detail(conn, 1)['id'] == 1


@pytest.mark.parametrize('switches', [1, 2])
def test_policy_switch_during_quotes(account, tmp_path, monkeypatch, switches):
    conn, _ = account
    parameters = PARAMETERS | dict(slippage_bps=20)
    original_fetch = market.fetch_monitor_price_quotes
    calls = 0
    with closing(db.migrate_database(tmp_path / 'app.db')) as writer:
        new_policy = registry.register(writer, parameters)
        old_policy = registry._current(writer)

        def fetch_and_switch(codes, industry_cache, quote_day=None):
            nonlocal calls
            calls += 1
            if calls <= switches:
                policy = new_policy if calls == 1 else old_policy
                registry.activate(writer, policy['identity'], expected_id=calls,
                                  request_id=f'switch-{calls}', reason='fixture')
            return original_fetch(codes, industry_cache)

        monkeypatch.setattr(market, 'fetch_monitor_price_quotes', fetch_and_switch)
        if switches == 1:
            frozen = capital_snapshot.freeze(conn)
            assert (frozen.activation_id, frozen.identity) == (2, new_policy['identity'])
            assert capital_snapshot.decision_parameters(conn, frozen) == parameters
        else:
            with pytest.raises(ValueError, match='生效政策发生变化，已中止'):
                capital_snapshot.freeze(conn)
    assert calls == 2


def test_prepare_uses_report_published_after_freeze(account, tmp_path, monkeypatch):
    conn, _ = account
    freeze = capital_snapshot.freeze
    with closing(db.migrate_database(tmp_path / 'app.db')) as writer:
        def freeze_then_publish(conn, *, candidate_codes):
            frozen = freeze(conn, candidate_codes=candidate_codes)
            assert frozen.evidence_refs['report_ids'] == [2, 4]
            with db.transaction(writer):
                run = db.create_run(writer, '600991', status='done')
                insert_captured_report(writer, run, '600991', '持仓公司', '2026Q3', True, '值得继续研究',
                               dict(summary='新报告核实回款改善'))
            return frozen

        monkeypatch.setattr(capital_snapshot, 'freeze', freeze_then_publish)
        snapshot, _, material = capital_material.prepare(conn)

    assert snapshot.evidence_refs['report_ids'] == [5, 4]
    assert material['holding_cards']['600991']['summary'] == '新报告核实回款改善'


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
        return found | ({'600991': PriceQuote(close, '2026-12-01', '15:00:00', 'fixture')} if '600991' in found else {}), industry

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', quotes)
    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T08:00:00+08:00')
    snapshot, _, material = capital_material.prepare(conn)
    card = material['holding_cards']['600991']
    assert (card['add_threshold'], card['add_ready']) == (threshold, ready)
    assert snapshot.addable_codes == (('600991',) if ready else ())
    targets = {plan['code'] for plan in material['comparisons']['cash_buys']}
    targets |= {code for item in material['comparisons']['blocked_buys'] for code in (item.get('code'), item.get('buy_code'))}
    assert ('600991' in targets) is (ready and card['expected_return'] is not None)
    add = dict(decision='change', holdings={code: dict(reason='维持') for code in snapshot.holdings},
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


def test_capital_material_uses_the_frozen_close_and_only_exposes_decision_fields(account, monkeypatch):
    conn, _ = account
    # Freeze on a non-session day to distinguish the last close from the preparation date.
    body = dict(verdict='值得继续研究', summary='检验回款', stance_calc=dict(action='等价格', price=7, valid_until='2026-12-31'),
                risks=[dict(text='应收款逾期'), dict(text='second risk')], business=[dict(text='long report body')],
                gaps=['缺客户回款排期'])
    for code in ('600991', '600995', '600997'):
        run = db.create_run(conn, code, status='done', created_at=AS_OF.replace(hour=10).isoformat())
        db.update_run(conn, run, finished_at=AS_OF.isoformat())
        insert_captured_report(conn, run, code, '候选' + code, '2026Q3', True, body['verdict'], body)
    run = db.create_run(conn, '600991', status='done', **UserQuestionRun(holdings_context=True).db_fields())
    insert_captured_report(conn, run, '600991', '敏感报告', '2026Q3', True, body['verdict'], body | dict(summary='other account', gaps=['账户持仓 100 股的回款排期']))
    conn.execute("INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES (? ,?,'20261201','{}',?)",
                 ('researching', AS_OF.isoformat(), json.dumps(tracked_groups([{'code': '600991.SH', 'name': '持仓'}], small=[{'code': '600996.SH', 'name': '机械前列', 'industry': '有色金属'}]))))
    # 600998 has no cached industry: it stays a candidate but has no framework to open with.
    industries(monkeypatch, {'600995': '电气设备', '600996': '铜'})

    monkeypatch.setattr(db, 'now', lambda: AS_OF.isoformat())
    run = db.create_run(conn, '600998', status='done')
    fresh = body | dict(stance_calc=dict(action='现在分批'))
    insert_captured_report(conn, run, '600998', '分批候选', '2026Q3', True, fresh['verdict'], fresh)

    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T08:00:00+08:00')
    snapshot, _, material = capital_material.prepare(conn)
    assert material['close_day'] == '2026-12-01' and material['snapshot']['as_of'].startswith('2026-12-02')
    assert set(material['snapshot']) == {
        'as_of', 'cash', 'total_assets', 'holdings', 'candidate_closes', 'pool_high_water', 'pool_drawdown'}
    assert material['snapshot']['candidate_closes'] == {'600995': '7', '600997': '10', '600998': '10'}
    assert material['holding_cards']['600991'] == {
        'card_status': '有效', 'verdict': '值得继续研究', 'summary': '检验回款', 'risks': ['应收款逾期', 'second risk'],
        'stance_action': '等价格', 'stance_price': 7, 'stance_valid_until': '2026-12-31',
        'hurdle_price': None, 'expected_return': None, 'conservative_return': None, 'horizon_years': None,
        'gaps': ['缺客户回款排期'], 'add_threshold': 7.0, 'add_ready': False}
    assert snapshot.addable_codes == ()
    assert material['holding_cards']['600992'] is None
    openings = {c['code']: c.pop('opening') for c in material['candidates']}
    assert {c: (o['framework'], o['shares'], o.get('stop_loss_20')) for c, o in openings.items()} == {
        '600995': ('F科技', 100, 5.045), '600997': (None, 100, None), '600998': (None, 100, None)}
    assert set(openings.pop('600998')) == {'framework', 'shares', 'cash_needed'}
    assert openings.pop('600997')['framework'] is None
    for code, opening in openings.items():
        # The material quotes the ruling's own arithmetic for the smallest buy, whatever cash and budgets allow today.
        roomy = PARAMETERS | dict(max_position_risk_pct=100, max_portfolio_risk_pct=100)
        leg, = capital_material.rule(replace(snapshot, cash=Decimal(10**6)), roomy, [
            Leg('buy', code, 100, opening['framework'])])['legs']
        assert (leg['status'], -leg['cash_delta']) == ('executable', opening['cash_needed'])
        assert round(leg['position_stop_risk_pct'], 2) == opening['position_risk_pct'] > 0
    assert material['policy_constraints'] == {
        'untradable_boards': [], 'slippage_bps': 10,
        'drawdown_halt_amount': 15000, 'drawdown_halted': False,
        'max_position_risk_pct': PARAMETERS['max_position_risk_pct'],
        'max_portfolio_risk_pct': PARAMETERS['max_portfolio_risk_pct'],
        'off_account_strategy_cash': 0,
        'note': material['policy_constraints']['note'],
    }
    baseline_rule = capital_material.rule(snapshot, PARAMETERS, [])
    assert material['position_references']['portfolio_risk_pct'] == round(baseline_rule['total_stop_risk_pct'], 2)
    assert material['position_references']['reference_reductions'] == baseline_rule['reductions']
    assert 'comparisons' in material and material['comparisons']['keep']['total_assets_yuan'] == float(snapshot.total_assets)
    # Candidates carry the same card summary; the add flags belong to holdings only.
    candidate_card = {k: v for k, v in material['holding_cards']['600991'].items() if k not in ('add_threshold', 'add_ready')}
    assert material['candidates'] == [
        dict(code='600995', name='候选600995', ready=False, thresholds=[7], confirmation='单卡待二检', card=candidate_card,
             check_path='可自动二检',
             reason='收盘价 7 已不高于研究立场的等待价 7.00（有效至 2026-12-31）'),
        dict(code='600997', name='候选600997', ready=False, thresholds=[7], confirmation='单卡待二检', card=candidate_card),
        dict(code='600998', name='分批候选', ready=False, thresholds=[None], confirmation='单卡待二检', reason='研究立场为现在分批（报告 7 日内）',
             card=candidate_card | dict(stance_action='现在分批', stance_price=None, stance_valid_until=None))]
    assert snapshot.evidence_refs == dict(report_ids=[5, 4], monitor_evaluation_ids=[1], candidate_report_ids=[6, 7, 9])
    assert material['monitor'] == dict(as_of=AS_OF.isoformat(), over_budget=[dict(code='600991', risk_pct='3.00', limit_pct='2.0')],
        alerts=[dict(code='600991', level='red', category='holding_deterioration', reason_code='margin',
                     status='active', review_due='2026-12-04')])
    for private in ('account_id', 'structural-scope', 'other account', 'long report body',
                    'private broker receipt', 'private scope', 'long alert text'):
        assert private not in gate.canonical(material)


def test_opening_prices_the_real_catl_lot_of_the_2026_12_01_decision():
    # Recommendation #3 material: 300750 closed at 220.00 on 2026-12-01, total assets 99,553.53, industry 电气设备 (F科技 stops).
    assert capital_material._opening('300750', Decimal('220.0'), '电气设备', Decimal('99553.53'), dict(slippage_bps=10)) == dict(
        framework='F科技', shares=100, cash_needed=22027.73, stop_loss_20=158.558, position_risk_pct=6.17)
    # A STAR lot is 200 shares; a resource industry routes to the 25% second stop.
    star = capital_material._opening('688981', Decimal('100'), '有色金属', Decimal('99553.53'), dict(slippage_bps=10))
    assert (star['framework'], star['shares'], star['stop_loss_20']) == ('C资源', 200, 75.075)


@pytest.mark.parametrize('industry,framework', [('铜', 'C资源'), ('铝', 'C资源'), ('软件服务', 'F科技'), ('电气设备', 'F科技'), ('化工机械', 'A通用'),
                                                (None, None)])
def test_pool_and_researched_candidates_read_one_industry_map(account, monkeypatch, industry, framework):
    conn, _ = account
    monkeypatch.setattr(db, 'now', lambda: AS_OF.isoformat())
    body = dict(verdict='值得继续研究', summary='分批', stance_calc=dict(action='现在分批'), risks=[])
    run = db.create_run(conn, '600998', status='done')
    insert_captured_report(conn, run, '600998', '候选', '2026Q3', True, body['verdict'], body)
    industries(monkeypatch, {} if industry is None else {'600998': industry})

    def opening():
        candidate, = (c for c in capital_material.prepare(conn)[2]['candidates'] if c['code'] == '600998')
        return 'screen' in candidate, candidate['opening']

    outside = opening()
    # The pool's SW level-1 label would route every case to C资源; it no longer decides the framework.
    conn.execute("INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES (? ,?,'20261201','{}',?)",
                 ('frozen', AS_OF.isoformat(), json.dumps(tracked_groups([], small=[{'code': '600998.SH', 'name': '候选', 'industry': '有色金属'}]))))
    inside = opening()
    assert (outside[0], inside[0]) == (False, False)
    assert outside[1] == inside[1] and inside[1]['framework'] == framework
    assert ('position_risk_pct' in inside[1]) is (framework is not None)


def test_resource_framework_rejects_the_lot_a_default_framework_allows():
    # Real 601899 report close 29.25 (2026-11-04); Tushare stock_basic files 紫金矿业 under 铜.
    # Isolated simulation: 100,000 cash, no holdings, 10 bps slippage, 6% single and ample 50% portfolio budget.
    parameters = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=50, drawdown_halt_amount=15000, slippage_bps=10)
    snapshot = capital_snapshot.Snapshot(
        as_of=AS_OF, account_scope='fixture', cash=Decimal(100000), total_assets=Decimal(100000), holdings={},
        candidate_closes={'601899': Decimal('29.25')}, pool_high_water=Decimal(100000), pool_drawdown=Decimal(0),
        identity='fixture', activation_id=1, evidence_refs={})
    assert capital_material._opening('601899', Decimal('29.25'), None, Decimal(100000), parameters)['framework'] is None
    assert capital_material._opening('601899', Decimal('29.25'), '铜', Decimal(100000), parameters)['framework'] == 'C资源'

    def status(framework, shares, close='29.25', code='601899'):
        leg, = capital_material.rule(replace(snapshot, candidate_closes={code: Decimal(close)}), parameters,
                                     [Leg('buy', code, shares, framework)])['legs']
        return leg['status'], leg['reason_code']

    ok, over = ('executable', None), ('rejected', 'position_risk_limit')
    assert (status('A通用', 1000), status('C资源', 1000), status('C资源', 900), status('C资源', 800)) == (ok, over, over, ok)
    # Constructed counterpart: a 软件服务 candidate (real label of 002230) at a constructed 25.00 close.
    assert capital_material._opening('002230', Decimal('25'), '软件服务', Decimal(100000), parameters)['framework'] == 'F科技'
    assert [status(f, n, '25', '002230') for f, n in (('A通用', 1000), ('F科技', 1000), ('F科技', 800))] == [ok, over, ok]


# Real 601899 report: frozen at close 29.25 on 2026-11-04 with 10.81% expected / -4.29% conservative returns.
REAL_REPORT = next(r for r in json.loads((Path(__file__).parent / 'data/valuation-warning-reports-20261105.json').read_text())[
    'reports'] if r['code'] == '601899.SH')


def test_returns_roll_to_frozen_closes_and_stay_empty_without_one_or_under_review(account, monkeypatch):
    conn, _ = account
    # The real valuation is reattached to fixture codes: holdings 600991 (close 10) and 600993 (8.5, review pending),
    # mechanical 600996 (31.5) and 600999, which has no frozen close but an older subscription close.
    for code in ('600991', '600993', '600996', '600999'):
        run = db.create_run(conn, code, status='done')
        insert_captured_report(conn, run, code, '样本' + code, REAL_REPORT['period'], True, REAL_REPORT['verdict'], REAL_REPORT['body'])
    conn.execute("INSERT INTO subscriptions (code, added_at, last_close, last_close_date) VALUES (?,?,?,?)",
                 ('600999', AS_OF.isoformat(), 29.25, '2026-11-04'))
    conn.execute("INSERT INTO scans (status, requested_at, finished_at, summary) VALUES ('done', ?, ?, ?)",
                 (AS_OF.isoformat(), AS_OF.isoformat(), json.dumps(dict(failures=[dict(stage='announcements', code='600993')]))))
    conn.execute("INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES (? ,?,'20261201','{}',?)",
                 ('frozen', AS_OF.isoformat(), json.dumps(tracked_groups([{'code': '600996.SH', 'name': '有价'}, {'code': '600999.SH', 'name': '缺价'}]))))
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', lambda codes, industry_cache, quote_day=None, **options: (
        {code: PriceQuote(price, '2026-12-01', '15:00:00', 'fixture') if price else None
         for code, price in (dict.fromkeys(codes) | {'600991': 10, '600993': 8.5, '600994': 6, '600996': 31.5}).items()}, None))

    _, _, material = capital_material.prepare(conn)
    returns = lambda card: (card['expected_return'], card['conservative_return'], card['horizon_years'])
    assert returns(material['holding_cards']['600991'])[:2] == (0.7346, 0.4915)
    assert returns(material['holding_cards']['600991'])[2] > 0
    paused = material['holding_cards']['600993']
    assert (paused['card_status'], returns(paused), paused['note']) == ('待复核', (None, None, None), '公告扫描未完成，区间暂停解读')
    cards = {c['code']: c['card'] for c in material['candidates']}
    assert returns(cards['600996'])[:2] == (0.078, -0.0731)
    assert returns(cards['600996'])[2] > 0
    assert returns(cards['600999']) == (None, None, None)
    sell_paused = next(s for s in material['comparisons']['sell_to_cash'] if s['code'] == '600993')
    assert not sell_paused['comparable'] and any('待复核' in u for u in sell_paused['unknowns'])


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
    assert halted_cmp['cash_buys'] == [] and halted_cmp['sell_then_buy'] == []
    assert any(b['code'] == '000982' and b['reason_code'] == 'drawdown_halt' for b in halted_cmp['blocked_buys'])
    assert len(halted_cmp['sell_to_cash']) == 1


def test_horizon_mismatch_aligns_to_common_shorter_horizon_and_flags_unknown():
    parameters = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                                   drawdown_halt_amount=15000, slippage_bps=10)
    snapshot = capital_snapshot.Snapshot(
        as_of=AS_OF, account_scope='horizon', cash=Decimal('0'), total_assets=Decimal('50000'),
        holdings={'600981': capital_snapshot.PricedHolding(100, 100, Decimal('28.00'), 'A', Decimal('35.03'))},
        candidate_closes={'000982': Decimal('14.59')},
        pool_high_water=Decimal('50000'), pool_drawdown=Decimal('0'),
        identity='horizon', activation_id=1, evidence_refs={})
    cards = {
        '600981': {'card_status': '有效', 'expected_return': 0.04, 'conservative_return': 0.0, 'horizon_years': 2.41},
        '000982': {'card_status': '有效', 'expected_return': 0.12, 'conservative_return': 0.02, 'horizon_years': 3.41},
    }
    ruling = capital_material.rule(
        snapshot, parameters, [Leg('sell', '600981', 100), Leg('buy', '000982', 200, 'A')], cards=cards)
    comp = ruling['comparison']
    assert comp['proposed']['horizon_years'] == 2.41
    assert comp['sell_to_cash']['horizon_years'] == 2.41
    assert any('估值期限不同' in u and '2.41' in u for u in comp['proposed']['unknowns'])


def test_off_account_strategy_cash_agrees_between_monitoring_and_capital_decision(tmp_path, bind_account, monkeypatch):
    # Reviewer example: 100k in account (4000 * 20 = 80k stock with 8k stop risk + 20k cash),
    # 100k off-account strategy cash -> 4.0% on both monitoring and capital decision, buyable cash stays the 20k in account (adjudication is covered in test_feasibility).
    params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                               drawdown_halt_amount=15000, slippage_bps=10,
                               off_account_strategy_cash=100000)
    params['field_sources'] |= dict(drawdown_halt_amount='policy_file', slippage_bps='policy_file',
                                    off_account_strategy_cash='policy_file')
    db_path = tmp_path / 'app.db'
    with closing(db.migrate_database(db_path)) as conn:
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fixture ledger'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'off-account denominator parity fixture')
        ledger.initialize(conn, assistant, 'fixture', Opening(positions={}, cash=100000),
                          datetime.fromisoformat('2026-11-26T09:00:00+08:00'), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fixture', [], directory, [sha])
        bind_account(conn, 'fixture')
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='off-account', reason='fixture')

        # Buy 4000 shares at 22.50 -> stop_loss_20 = 18.00 under A通用; with 110k cash funded,
        # post-trade cash is 20,000, market value at 20.00 is 80,000 -> total_assets = 100,000, stop risk = 8,000.
        batch = ledger.Batch(
            expected_version=0, evidence_hashes=[sha],
            events=[Event(kind='deposit', cash=10000, occurred_at='2026-11-26T09:30:00+08:00'),
                    Event(kind='buy', code='600991', shares=4000, price=Decimal('22.5'), fees=0,
                          occurred_at='2026-11-26T10:00:00+08:00')],
            snapshot=Snapshot(positions={'600991': 4000}, market_values={'600991': 80000}, cash=20000, total_assets=100000),
            position_entries={'1': dict(name='持仓样本')},
        )
        assert ledger.submit(conn, assistant, 'fixture', batch, directory)['status'] == 'posted'
        initialize_open_baselines(conn, assistant, 'fixture', sha)
        run = db.create_run(conn, '600995', status='done')
        insert_captured_report(conn, run, '600995', '候选', '2026Q3', True, '值得继续研究', dict(summary='核对回款'))

        monkeypatch.delenv('TUSHARE_TOKEN', raising=False)
        monkeypatch.setattr(db, 'now', lambda: AS_OF.isoformat())
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {DAYS[0], DAYS[-1]})
        monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {DAYS[0]: Decimal('20')})
        quotes = {'600991': PriceQuote(20.0, '2026-12-01', '15:00:00', 'fixture'),
                  '600995': PriceQuote(20.0, '2026-12-01', '15:00:00', 'fixture')}
        industries_result = MarketDataResult({'600995': '电气设备'}, 'ok', 'tushare.stock_basic', AS_OF.isoformat())
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None, **options: ({c: quotes[c] for c in codes}, industries_result))

        monkeypatch.setattr(market, 'quote_session', lambda now: AS_OF.date().isoformat())
        monitor = policy_service.evaluate_monitor(conn, assistant, db_path, 'off-account', 1)['result']
        assert float(monitor['account']['portfolio_value']) == 200000.0
        assert float(monitor['holdings'][0]['stop_risk']) == pytest.approx(8000.0)
        assert float(monitor['holdings'][0]['stop_risk_pct']) == pytest.approx(4.0)
        assert float(monitor['account']['total_stop_risk_pct']) == pytest.approx(4.0)
        assert not any(e['reason_code'] == 'risk_budget_exceeded' for e in monitor['escalations'])

        # 2. Real capital decision path (capital_material.prepare + opening + rule/adjudicate).
        snapshot, parameters, material = capital_material.prepare(conn)
        assert (snapshot.cash, snapshot.total_assets) == (Decimal('20000'), Decimal('100000'))
        assert material['position_references']['portfolio_risk_pct'] == 4.0
        assert material['position_references']['reference_reductions'] == {}
        assert material['policy_constraints']['off_account_strategy_cash'] == 100000

        opening = material['candidates'][0]['opening']
        bought_leg, = capital_material.rule(snapshot, parameters, [Leg('buy', '600995', 100, opening['framework'])])['legs']
        assert bought_leg['status'] == 'executable'
        assert round(bought_leg['position_stop_risk_pct'], 2) == opening['position_risk_pct']


def test_capital_material_omits_stale_monitor_after_policy_switch(tmp_path, bind_account, monkeypatch):

    params_x = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                                 drawdown_halt_amount=15000, slippage_bps=10,
                                 off_account_strategy_cash=0)
    params_x['field_sources'] |= dict(drawdown_halt_amount='policy_file', slippage_bps='policy_file',
                                      off_account_strategy_cash='policy_file')
    db_path = tmp_path / 'app.db'
    with closing(db.migrate_database(db_path)) as conn:
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fixture ledger'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'stale monitor after switch fixture')
        ledger.initialize(conn, assistant, 'fixture', Opening(positions={}, cash=100000),
                          datetime.fromisoformat('2026-11-26T09:00:00+08:00'), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fixture', [], directory, [sha])
        bind_account(conn, 'fixture')
        manifest_x = registry.register(conn, params_x)
        act_x = registry.activate(conn, manifest_x['identity'], expected_id=0, request_id='policy-x', reason='fixture')

        batch = ledger.Batch(
            expected_version=0, evidence_hashes=[sha],
            events=[Event(kind='deposit', cash=10000, occurred_at='2026-11-26T09:30:00+08:00'),
                    Event(kind='buy', code='600991', shares=4000, price=Decimal('22.5'), fees=0,
                          occurred_at='2026-11-26T10:00:00+08:00')],
            snapshot=Snapshot(positions={'600991': 4000}, market_values={'600991': 80000}, cash=20000, total_assets=100000),
            position_entries={'1': dict(name='持仓样本')},
        )
        assert ledger.submit(conn, assistant, 'fixture', batch, directory)['status'] == 'posted'
        initialize_open_baselines(conn, assistant, 'fixture', sha)

        monkeypatch.delenv('TUSHARE_TOKEN', raising=False)
        monkeypatch.setattr(db, 'now', lambda: AS_OF.isoformat())
        monkeypatch.setattr(db, 'now', lambda: AS_OF.isoformat())
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {DAYS[0], DAYS[-1]})
        monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {DAYS[0]: Decimal('20')})
        quotes = {'600991': PriceQuote(20.0, '2026-12-01', '15:00:00', 'fixture')}
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None, **options: ({c: quotes[c] for c in codes}, None))
        monkeypatch.setattr(market, 'quote_session', lambda now: AS_OF.date().isoformat())

        # 1. Save a real monitoring receipt under policy X (off_account=0 -> 8% > 6% over_budget).
        receipt_x = policy_service.evaluate_monitor(conn, assistant, db_path, 'monitor-x', act_x['id'])
        assert receipt_x['result']['account']['risk_budget_status'] == 'over_budget'
        assert any(e['reason_code'] == 'risk_budget_exceeded' for e in receipt_x['result']['escalations'])

        # 2. Switch to policy Y (off_account 0 -> 100000); material must NOT carry policy X's stale over_budget alert.
        act_y, _ = registry.adjust(conn, {'off_account_strategy_cash': 100000},
                                   expected_id=act_x['id'], request_id='switch-to-y')
        snapshot, _, material = capital_material.prepare(conn)
        assert snapshot.activation_id == act_y['id']
        assert snapshot.evidence_refs['monitor_evaluation_ids'] == []
        assert material['monitor'] is None
        assert material['position_references']['portfolio_risk_pct'] == 4.0
        assert material['position_references']['reference_reductions'] == {}

        # 3. Once a monitoring receipt is saved under policy Y, material includes it with no over_budget alert.
        receipt_y = policy_service.evaluate_monitor(conn, assistant, db_path, 'monitor-y', act_y['id'])
        assert receipt_y['result']['account']['risk_budget_status'] == 'within_budget'
        snapshot_y, _, material_y = capital_material.prepare(conn)
        assert snapshot_y.evidence_refs['monitor_evaluation_ids'] == [receipt_y['id']]
        assert material_y['monitor'] is not None and material_y['monitor']['over_budget'] == []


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
    sleeve_quote = PriceQuote(1.106, '2026-12-01', '15:00:00', 'fixture')
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', lambda codes, industry_cache, quote_day=None, **options: (
        fetch([c for c in codes if c != '515800'], industry_cache)[0] | {'515800': sleeve_quote}, None))
    monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: (
        {DAYS[-1]: Decimal('1.106')} if code == '515800' else closes(self, code, start, end)))

    frozen = capital_snapshot.freeze(conn, candidate_codes=('600995',))
    sleeve = frozen.holdings['515800']
    assert (sleeve.shares, sleeve.sellable_shares, sleeve.close, sleeve.framework, sleeve.stop_loss_20) == (
        10000, 10000, Decimal('1.106'), None, None)
    assert (frozen.cash, frozen.total_assets) == (5310, 21920)
    ruling = adjudicate(frozen.holdings, {c: h.close for c, h in frozen.holdings.items()} | frozen.candidate_closes,
                        [Leg('sell', '515800', 3000), Leg('buy', '600995', 100, 'A通用'), Leg('buy', '515800', 100)],
                        cash=frozen.cash, total_assets=frozen.total_assets, risk_policy=PARAMETERS,
                        pool_drawdown=frozen.pool_drawdown)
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


def test_cash_buys_top_up_from_the_fewest_benchmark_lots_at_the_cash_basis():
    parameters = scoped_parameters(max_position_risk_pct=6.0, max_portfolio_risk_pct=18.0,
                                   drawdown_halt_amount=15000, slippage_bps=10)
    holdings = {'600981': capital_snapshot.PricedHolding(100, 100, Decimal('22.4'), 'A', Decimal('28.00')),
                '515800': capital_snapshot.PricedHolding(10000, 10000, None, None, Decimal('1.106'))}
    snapshot = capital_snapshot.Snapshot(
        as_of=AS_OF, account_scope='sleeve', cash=Decimal('1000'), total_assets=Decimal('14860'),
        holdings=holdings, candidate_closes={'000982': Decimal('14.59')},
        pool_high_water=Decimal('14860'), pool_drawdown=Decimal('0'), identity='sleeve', activation_id=1,
        evidence_refs={})
    cards = {'600981': {'card_status': '有效', 'expected_return': 0.04, 'conservative_return': -0.02, 'horizon_years': 2.41,
                        'add_ready': False},
             '000982': {'card_status': '有效', 'expected_return': 0.1085, 'conservative_return': 0.01, 'horizon_years': 2.41}}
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
    plan = capital_material._cash_buy_plan(cash_only, edge_limits, lot.code, Decimal('14.59'), lot.framework)
    assert plan.shares == 100 and plan.legs == (lot,)

    sleeve = holdings['515800']
    for blocked in (replace(sleeve, sellable_shares=3099), replace(sleeve, suspended=True)):
        untradeable = replace(snapshot, holdings=holdings | {'515800': blocked})
        requested = Leg('buy', '000982', 300, 'A通用')
        assert capital_material.cash_buy_legs(untradeable, parameters, requested) == [requested]


def test_material_carries_only_an_unexecuted_change_on_the_same_book(account, monkeypatch):
    conn, owner = account
    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T08:00:00+08:00')
    snapshot, parameters, material = capital_material.prepare(conn)
    assert 'previous_change' not in material
    legs = [Leg('sell', '600991', 100)]
    proposal = dict(decision='change', holdings={code: dict(reason='维持') for code in snapshot.holdings},
                    changes=[dict(legs=[dict(side='sell', code='600991', shares=100)], funding_source='减持',
                                  destination='现金', reason_vs_keep='降险', invalidating_evidence='回款改善',
                                  valid_until='2026-12-03')])
    saved_prev = capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snapshot.account_scope, '2026-11-30'),
        created_by=owner.key_id, snapshot=snapshot, proposal=proposal,
        ruling=capital_material.rule(snapshot, parameters, legs),
        candidate_codes=snapshot.candidate_closes, close_day='2026-11-30',
    )
    _, _, again = capital_material.prepare(conn)
    prev = again['previous_change']
    assert prev['recommendation_id'] == saved_prev['id']
    assert prev['close_day'] == '2026-11-30'
    assert prev['ledger_status'] == 'no_postings'
    assert prev['net_shares'] == {'600991': -100}
    assert prev['valid_until'] == '2026-12-03'
    assert prev['legs'] == [dict(index=0, change=0, side='sell', code='600991', shares=100, valid_until='2026-12-03')]
    assert prev['today_reevaluation']['feasible'] is True
    assert prev['today_reevaluation']['blockers'] == []
    # Superseded same-day records must not become previous_change in either prepare() or overview.
    keep_same_day = dict(decision='keep', holdings={c: dict(reason='维持') for c in snapshot.holdings},
                         changes=[], keep_reason='盘后先观察')
    same_day_saved = capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snapshot.account_scope, '2026-12-01'),
        created_by=owner.key_id, snapshot=snapshot, proposal=keep_same_day,
        ruling=capital_material.rule(snapshot, parameters, []),
        candidate_codes=snapshot.candidate_closes, close_day='2026-12-01',
    )
    _, _, same_day_again = capital_material.prepare(conn)
    assert same_day_again['previous_change']['recommendation_id'] == saved_prev['id']
    overview_prev = overview.capital_recommendation(conn, snapshot.account_scope, same_day_saved['id'])['recommendation']['versus_previous']
    assert overview_prev['recommendation_id'] == saved_prev['id']
    # On the next close day, the intermediate keep stops looking past it to the earlier change.
    full_history = {
        '600991': ['10.02', '15', '14', '10'],
        '600992': [None, '12', '11', '11'],
        '600993': [None, None, '9', '8.5'],
        '600994': [None, None, None, '6'],
    }
    monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {
        day: Decimal(price) for day, price in zip(DAYS, full_history[code]) if price is not None})
    orig_fetch = market.fetch_monitor_price_quotes
    monkeypatch.setattr(
        market,
        'fetch_monitor_price_quotes',
        lambda codes, industry_cache, quote_day=None, **options: (
            {c: (None if q is None else replace(q, quote_date=quote_day or q.quote_date))
             for c, q in orig_fetch(codes, industry_cache, quote_day, **options)[0].items()},
            orig_fetch(codes, industry_cache, quote_day, **options)[1],
        ),
    )
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS) | {date(2026, 12, 2)})
    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T16:00:00+08:00')
    _, _, after_keep = capital_material.prepare(conn)
    assert 'previous_change' not in after_keep
    # Once the book differs the earlier change no longer describes an unexecuted choice.
    freeze = capital_snapshot.freeze
    monkeypatch.setattr(capital_snapshot, 'freeze', lambda *a, **k: replace(freeze(*a, **k), cash=snapshot.cash + 1))
    _, _, moved = capital_material.prepare(conn)
    assert 'previous_change' not in moved


def test_material_preserves_frozen_add_trigger_and_reference_without_changing_hard_ruling(account, monkeypatch):
    conn, _ = account
    trigger = {'metric': 'T.op_cash', 'period': '2026-12-31', 'op': '>=', 'value': 200}
    probs = {'保守': 0.25, '中性': 0.5, '乐观': 0.25}
    holding_body = dict(
        verdict='值得继续研究', summary='现金流待下期验证',
        stance_calc=dict(action='现在分批', add_trigger=trigger),
        valuation_calc=dict(close=10, market_cap=100, horizon=3, r=0.1,
                            v2=dict(rule='v2', probabilities=probs, support_below=12, annual_return=0.15, zone='测算支持区')),
        risks=[dict(text='现金流季节性波动')], gaps=['核实四季度回款'],
    )
    candidate_body = dict(
        verdict='值得继续研究', summary='开仓分批检查点',
        stance_calc=dict(action='现在分批', add_trigger=trigger),
        valuation_calc=dict(close=7, market_cap=70, horizon=3, r=0.1,
                            v2=dict(rule='v2', probabilities=probs, support_below=9, annual_return=0.18, zone='测算支持区')),
        risks=[dict(text='产能爬坡节奏')], gaps=['核实新产线开工率'],
    )
    run_h = db.create_run(conn, '600991', status='done', created_at=AS_OF.isoformat())
    db.update_run(conn, run_h, finished_at=AS_OF.isoformat())
    insert_captured_report(conn, run_h, '600991', '持仓股', '2026-09-30', True, holding_body['verdict'], holding_body)
    report_h, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run_h,)).fetchone()
    run_c = db.create_run(conn, '600995', status='done', created_at=AS_OF.isoformat())
    db.update_run(conn, run_c, finished_at=AS_OF.isoformat())
    insert_captured_report(conn, run_c, '600995', '候选股', '2026-09-30', True, candidate_body['verdict'], candidate_body)
    industries(monkeypatch, {'600995': '电气设备'})
    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T08:00:00+08:00')

    snapshot, _, material = capital_material.prepare(conn)
    held_card = material['holding_cards']['600991']
    assert held_card['add_ready'] is True and '600991' in snapshot.addable_codes
    ref_h = held_card['add_trigger_reference']
    assert ref_h['trigger'] == trigger and ref_h['check']['status'] == 'pending'
    assert ref_h['mode'] == 'holding_add' and ref_h['held_shares'] == 300 and ref_h['report_id'] == report_h
    assert 'add_ready 仅表示收盘价达当前盲研卡价格门槛' in ref_h['note'] and '不改变现行价格资格与宿主硬裁决' in ref_h['note']

    cand = next(c for c in material['candidates'] if c['code'] == '600995')
    ref_c = cand['card']['add_trigger_reference']
    assert ref_c['trigger'] == trigger and ref_c['check']['status'] == 'pending'
    assert ref_c['mode'] == 'opening_buy' and ref_c['risk_budget_max_shares'] >= ref_c['first_tranche_shares'] >= 0
    assert ref_c['first_tranche_shares'] == (ref_c['risk_budget_max_shares'] // 3) // 100 * 100

    # A missed disclosure check is surfaced factually, but does not silently upgrade into a hard ban on add_ready.
    conn.execute("""
        INSERT INTO disclosure_checks(report_id, code, item_ref, kind, metric, period, source,
                                      source_identity, announced, observed, outcome, reason, checked_at)
        VALUES (?, '600991', 'add_trigger', 'add_trigger', 'T.op_cash', '2026-12-31', 'periodic',
                'ann-1', '2026-12-01', '{"low":"150","high":"150"}', 'missed', NULL, ?)
    """, (report_h, AS_OF.isoformat()))
    snapshot_missed, _, material_missed = capital_material.prepare(conn)
    missed_card = material_missed['holding_cards']['600991']
    check = missed_card['add_trigger_reference']['check']
    assert check['status'] == 'missed' and check['observed'] == {'low': '150', 'high': '150'}
    assert '已披露未达标' in missed_card['add_trigger_reference']['note']
    assert missed_card['add_ready'] is True and '600991' in snapshot_missed.addable_codes
    add_proposal = dict(decision='change', holdings={code: dict(reason='维持') for code in snapshot_missed.holdings},
                        changes=[dict(legs=[dict(side='buy', code='600991', shares=100)], funding_source='现金',
                                      destination='600991', reason_vs_keep='价格达门槛且已评估检查点',
                                      invalidating_evidence='现金流继续恶化', valid_until='2026-12-05')])
    capital_recommendations.validate_proposal(add_proposal, snapshot_missed, snapshot_missed.candidate_closes)

    # Conversely, a met disclosure check never overrides a close above add_threshold into add_ready=True.
    conn.execute("""
        INSERT INTO disclosure_checks(report_id, code, item_ref, kind, metric, period, source,
                                      source_identity, announced, observed, outcome, reason, checked_at)
        VALUES (?, '600991', 'add_trigger', 'add_trigger', 'T.op_cash', '2026-12-31', 'periodic',
                'ann-2', '2026-12-02', '{"low":"230","high":"230"}', 'met', NULL, ?)
    """, (report_h, '2026-12-02T07:00:00+08:00'))
    fetch = market.fetch_monitor_price_quotes
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                        lambda codes, cache, quote_day=None: (
                            fetch(codes, cache)[0] | ({'600991': PriceQuote(Decimal('13.00'), '2026-12-01', '15:00:00', 'fixture')}
                                                      if '600991' in codes else {}),
                            fetch(codes, cache)[1],
                        ))
    snapshot_met, _, material_met = capital_material.prepare(conn)
    met_card = material_met['holding_cards']['600991']
    assert met_card['add_trigger_reference']['check']['status'] == 'met'
    assert met_card['add_ready'] is False and '600991' not in snapshot_met.addable_codes
    with pytest.raises(capital_recommendations.ProposalError, match=r'600991 .*不可加仓'):
        capital_recommendations.validate_proposal(add_proposal, snapshot_met, snapshot_met.candidate_closes)


def test_benchmark_breakeven_annual_return_derivation_and_inapplicable_cases():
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
        '600981': {'card_status': '有效', 'expected_return': 0.04, 'conservative_return': -0.02, 'horizon_years': 2.41},
        '000982': {'card_status': '有效', 'expected_return': 0.1085, 'conservative_return': 0.01, 'horizon_years': 2.41},
    }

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
    # 4e. Mathematical boundary: expected_net_diff <= -released has no real annual rate
    assert capital_material._benchmark_breakeven_annual_return(Decimal('-1000'), Decimal('-1000'), Decimal('2')) is None
    assert capital_material._benchmark_breakeven_annual_return(Decimal('-1500'), Decimal('-1000'), Decimal('2')) is None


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
    assert overview.portfolio_alerts(conn)['path'] == '/policy/evaluations/1'
    assert overview.portfolio_overview(conn)['policy']['current'] is True

    # Dividend check watermark advance ONLY must NOT invalidate monitor.
    cycle_id, = conn.execute(
        "SELECT c.value ->> '$.cycle_id' FROM account_position_books b, json_each(b.projection, '$.cycles') c "
        "WHERE b.account_id='fixture' AND c.value ->> '$.code'='600991' AND c.value ->> '$.exit_date' IS NULL"
    ).fetchone()
    cycle_store.advance_dividend_watermark(conn, 'fixture', cycle_id, '2026-12-01',
                                           expected_version=None, actor_key_id=owner.key_id)
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == [1]
    assert overview.portfolio_alerts(conn)['path'] == '/policy/evaluations/1'
    assert overview.portfolio_overview(conn)['policy']['current'] is True

    # 1. Re-activating the SAME policy (same identity, new activation_id) invalidates monitor everywhere without fallback.
    active = registry._current(conn)
    act2 = registry.activate(conn, active['identity'], expected_id=active['id'],
                             request_id='reactivate-same', reason='same-policy-reactivation')
    frozen1 = capital_snapshot.freeze(conn)
    assert frozen1.evidence_refs['monitor_evaluation_ids'] == []
    _, _, material1 = capital_material.prepare(conn)
    assert material1['monitor'] is None
    assert material1['position_references']['portfolio_risk_pct'] > 0
    assert '600991' in material1['position_references']['reference_reductions']
    assert overview.portfolio_alerts(conn) is None
    assert overview.portfolio_overview(conn)['attention'] is None
    assert overview.portfolio_overview(conn)['policy']['current'] is False
    assert overview.holdings_snapshot(conn, '600991', frozen_at=AS_OF.isoformat())['monitor'] is None
    assert overview.monitor_detail(conn, 1)['id'] == 1

    # Save fresh monitor #2 under activation 2 via real cycle_facts capture.
    monkeypatch.setattr(market, 'quote_session', lambda now: AS_OF.date().isoformat())

    def save_fresh_monitor(req_id: str, activation_id: int) -> dict:
        return policy_service.evaluate_monitor(conn, owner, tmp_path / 'app.db', req_id, activation_id)

    mon2 = save_fresh_monitor('mon-2', act2['id'])
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == [mon2['id']]
    assert overview.holdings_snapshot(conn, '600991', frozen_at=AS_OF.isoformat())['monitor']['evaluation_id'] == mon2['id']

    # 2. Holding thesis revision invalidates monitor #2 (and never falls back to #1).
    current_rev = cycle_store.current(conn, 'fixture', cycle_id)
    cycle_store.update(conn, 'fixture', cycle_id,
                       analysis_request((conn, owner, directory, sha), [open_alert()], version=current_rev['version']),
                       actor_key_id=owner.key_id)
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == []
    assert overview.portfolio_alerts(conn) is None
    assert overview.holdings_snapshot(conn, '600991', frozen_at=AS_OF.isoformat())['monitor'] is None

    # Save fresh monitor #3, then 3. Observation watermark change invalidates it.
    mon3 = save_fresh_monitor('mon-3', act2['id'])
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == [mon3['id']]
    ledger.observe(conn, owner, 'fixture',
                   ledger.Observation(observed_at='2026-12-01T17:30:00+08:00', total_assets='21925'),
                   directory, sha)
    assert capital_snapshot.freeze(conn).evidence_refs['monitor_evaluation_ids'] == []
    assert overview.portfolio_alerts(conn) is None
    assert overview.company_overview(conn, '600991')['policy']['current'] is False
    assert overview.holdings_snapshot(conn, '600991', frozen_at=AS_OF.isoformat())['monitor'] is None

    # 4. Corrupt latest monitor receipt must raise PolicyError in freeze rather than silently passing or falling back.
    mon4 = save_fresh_monitor('mon-4', act2['id'])
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute("UPDATE policy_evaluations SET input='{\"tampered\":true}' WHERE id=?", (mon4['id'],))
    with pytest.raises(registry.PolicyError, match='损坏'):
        capital_snapshot.freeze(conn)


def _publish_blind_fixture(conn, code: str, *, close: float, support: float, horizon: float,
                           created_at: datetime, paired: bool = True, annual_return: float = 0.18) -> None:
    """Publish a single or paired blind report carrying full valuation.at inputs and canonical material_sha256."""
    probs = {'保守': 0.25, '中性': 0.5, '乐观': 0.25}
    cap = close * 10
    target = 0.04 if code == '600991' else annual_return
    exit_date = (date(2026, 12, 1) + timedelta(days=round(horizon * 365.25))).isoformat()
    scenarios = {
        name: dict(exit_cap=round(cap * ((1 + rate) ** horizon), 2), dividends=0, annual_return=rate)
        for name, rate in (('保守', target - 0.05), ('中性', target), ('乐观', target + 0.05))
    }
    body = dict(
        verdict='值得继续研究', summary='研究依据',
        stance_calc=dict(action='等价格', price=support, valid_until='2026-12-20'),
        valuation_calc=dict(
            close=close, market_cap=cap, horizon=horizon, exit_date=exit_date, r=0.1, r_low=0.06,
            scenarios=scenarios,
            v2=dict(rule='v2', probabilities=probs, support_below=support, annual_return=target, zone='测算支持区'),
        ),
        risks=[dict(text='成本波动')], gaps=['核实下期订单'],
    )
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
        sha = db.save_material(conn, run_id, dict(version=1, data=data, sha256=material_hash(data)))
        insert_captured_report(conn, run_id, code, f'样本{code}', '2026-09-30', True,
                               body['verdict'], body | dict(material_sha256=sha))


def test_model_compacts_held_switches_without_losing_sizes_or_caveats(account, monkeypatch):
    conn, _ = account
    for code, close, support, horizon in [('600991', 10, 9, 3), ('600993', 8.5, 10, 1.5), ('600996', 12, 13, 3)]:
        _publish_blind_fixture(conn, code, close=close, support=support, horizon=horizon,
                               created_at=AS_OF - timedelta(days=1), paired=code == '600996')
    industries(monkeypatch, {'600996': '食品'})
    _, _, full = capital_material.prepare(conn)
    rows = full['comparisons']['sell_then_buy']
    held, = (p for p in rows if p['buy_code'] == '600993')
    held['vs_previous'] = dict(comparable=False, reason='缺少上次估值')
    before = gate.canonical(full)
    model = capital_material.for_model(full)
    shown = model['comparisons']['sell_then_buy']
    assert gate.canonical(full) == before
    assert [p['buy_code'] for p in shown] == [p['buy_code'] for p in rows]
    assert any(p['buy_code'] == '600996' for p in shown)
    for original, view in zip(rows, shown, strict=True):
        if original['buy_code'] == '600996':
            assert view == original  # New positions still carry the opening framework and legs.
            continue
        assert 'legs' not in view and len(gate.canonical(view)) < len(gate.canonical(original))
        for key in ('sell_code', 'sell_shares', 'buy_shares', 'funded_by', 'cash_after_yuan', 'cash_delta_yuan',
                    'known_cost_yuan', 'comparable', 'horizon_years', 'expected_net_diff_yuan',
                    'conservative_net_diff_yuan', 'drift_3pp_yuan', 'vs_previous'):
            assert view[key] == original[key]
        assert any('期限不同' in note for note in view['unknowns'])
    assert capital_material.candidate_evidence(full, model) == capital_material.candidate_evidence(full, full)

    # Neither missing valuations nor an empty matrix should be reinterpreted by the projection.
    for switches in ([], [held | dict(comparable=False, expected_net_diff_yuan=None, unknowns=['缺少估值'])]):
        comparisons = full['comparisons'] | dict(sell_then_buy=switches)
        assert capital_material.for_model(full | dict(comparisons=comparisons))['comparisons'] == comparisons


def test_previous_change_same_plan_horizon_folding_and_evidence_changes(account, monkeypatch):
    conn, owner = account
    conn.execute("DELETE FROM reports WHERE body='{}'")
    day_prior = datetime.fromisoformat('2026-11-30T15:00:00+08:00')
    day_today = datetime.fromisoformat('2026-12-01T15:00:00+08:00')

    _publish_blind_fixture(conn, '600991', close=10.0, support=9.0, horizon=3.0, created_at=day_prior, paired=False)
    _publish_blind_fixture(conn, '600996', close=12.0, support=13.0, horizon=3.0, created_at=day_prior, paired=True)
    _publish_blind_fixture(conn, '600997', close=10.0, support=12.0, horizon=1.5, created_at=day_prior, paired=True)
    conn.execute(
        "INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
        (day_prior.isoformat(), json.dumps(tracked_groups([dict(code='600996.SH', name='候选A'),
                                                          dict(code='600997.SH', name='候选B')],
                                                         q5=['600996.SH', '600997.SH'], small=[], sq3=[]))),
    )
    quote_prices = {'600991': 10.0, '600993': 8.5, '600994': 6.0, '600995': 7.0,
                    '600996': 12.0, '600997': 10.0, '600998': 10.0}
    industries_map = MarketDataResult({'600996': '食品', '600997': '食品'}, 'ok', 'tushare.stock_basic', day_today.isoformat())

    def mock_quotes(codes, industry_cache, quote_day=None, **options):
        qday = quote_day or '2026-12-01'
        out = {c: (None if c == '600992' else PriceQuote(quote_prices[c], qday, '15:00:00', 'fixture'))
               for c in codes}
        return out, industries_map

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', mock_quotes)
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS))

    # Day 1 (2026-11-30): save a switch (sell 600991 100 + buy 600996 100) WITHOUT comparison first to test missing old valuation.
    monkeypatch.setattr(db, 'now', lambda: day_prior.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)})
    snap_prev, params_prev, _ = capital_material.prepare(conn)
    legs_prev = [Leg('sell', '600991', 100), Leg('buy', '600996', 100, 'E消费')]
    proposal_prev = dict(
        decision='change',
        holdings={code: dict(reason='调仓') for code in snap_prev.holdings},
        changes=[dict(legs=[dict(side='sell', code='600991', shares=100),
                            dict(side='buy', code='600996', shares=100, framework='E消费')],
                      funding_source='减持600991', destination='买入600996', reason_vs_keep='预期更高',
                      invalidating_evidence='毛利率下滑', valid_until='2026-12-10')],
    )
    ruling_no_cmp = capital_material.rule(snap_prev, params_prev, legs_prev)  # deliberately omit cards -> missing old comparison
    capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snap_prev.account_scope, '2026-11-30'),
        created_by=owner.key_id, snapshot=snap_prev, proposal=proposal_prev, ruling=ruling_no_cmp,
        candidate_codes=snap_prev.candidate_closes, close_day='2026-11-30',
    )

    # Day 2 (2026-12-01): price of 600996 changes without new card (12.0 -> 11.5), completed scan in between.
    quote_prices['600996'] = 11.5
    conn.execute("INSERT INTO scans(status,requested_at,started_at,finished_at,summary) VALUES ('done',?,?,?,?)",
                 (day_prior.isoformat(), '2026-12-01T10:00:00+08:00', '2026-12-01T10:05:00+08:00',
                  json.dumps({'announcements_succeeded': ['600991', '600996']})))
    monkeypatch.setattr(db, 'now', lambda: day_today.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS))
    adjudicate_calls: list[list[tuple[str, str, int]]] = []
    prev_eval_adjudicates: list[int] = []
    orig_adjudicate = capital_material._adjudicate
    orig_eval_prev = capital_material._evaluate_previous_change

    def spy_adjudicate(snap, params, legs):
        adjudicate_calls.append([(l.side, l.code, l.shares) for l in legs])
        return orig_adjudicate(snap, params, legs)

    def spy_eval_prev(*args, **kwargs):
        before = len(adjudicate_calls)
        try:
            return orig_eval_prev(*args, **kwargs)
        finally:
            prev_eval_adjudicates.append(len(adjudicate_calls) - before)

    monkeypatch.setattr(capital_material, '_adjudicate', spy_adjudicate)
    monkeypatch.setattr(capital_material, '_evaluate_previous_change', spy_eval_prev)
    snap_today, params_today, mat_today, prior_ctx = capital_material.prepare_session(conn)
    assert adjudicate_calls.count([]) == 1
    assert sum(1 for item in adjudicate_calls if item == [('sell', '600991', 100), ('buy', '600996', 100)]) == 1
    assert prev_eval_adjudicates == [1]
    assert prior_ctx is not None and prior_ctx.feasible is True
    monkeypatch.setattr(capital_material, '_evaluate_previous_change', orig_eval_prev)
    monkeypatch.setattr(capital_material, '_adjudicate', orig_adjudicate)

    prev_blk = mat_today['previous_change']
    assert prev_blk['ledger_status'] == 'no_postings'
    assert prev_blk['original_day']['comparable'] is False and prev_blk['original_day']['expected_net_diff_yuan'] is None
    assert prev_blk['today_reevaluation']['feasible'] is True
    assert prev_blk['today_reevaluation']['plan']['comparable'] is True

    ev_600996 = next(e for e in prev_blk['evidence_changes'] if e['code'] == '600996')
    assert ev_600996['close_changed'] is True and ev_600996['previous_close'] == 12.0 and ev_600996['current_close'] == 11.5
    assert ev_600996['report_changed'] is False and ev_600996['threshold_changed'] is False
    assert ev_600996['disclosure_status'] == 'no_recorded_events'

    # Identical legs via rule(..., previous=prior_ctx) must give vs_previous == 0.0 across all diff fields!
    cards_all = dict(mat_today['holding_cards']) | {c['code']: c['card'] for c in mat_today['candidates']}
    same_rule = capital_material.rule(snap_today, params_today, legs_prev, cards=cards_all, previous=prior_ctx)
    vp_zero = same_rule['comparison']['vs_previous']
    assert vp_zero['comparable'] is True
    assert vp_zero['expected_net_diff_yuan'] == 0.0
    assert vp_zero['conservative_net_diff_yuan'] == 0.0
    assert vp_zero['known_cost_diff_yuan'] == 0.0
    assert vp_zero['drift_3pp_yuan'] == 0.0

    # Different original valuation horizons: switching into 600997 (1.5y) vs prior plan buying 600996 (3.0y)
    # must fold BOTH plans with shared horizon=1.5y. Verify against an independent Decimal cost + compound calculation.
    alt_15y = next(item for item in mat_today['comparisons']['sell_then_buy']
                   if item['sell_code'] == '600991' and item['buy_code'] == '600997')
    vp_alt = alt_15y['vs_previous']
    assert vp_alt['comparable'] is True and vp_alt['horizon_years'] == 1.5

    from decimal import ROUND_HALF_UP, localcontext as dec_ctx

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
            cost = (turnover - mv + fees) if side == 'buy' else (mv - turnover + fees)
            total_cost += cost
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
    _, _, mat_card_changed = capital_material.prepare(conn)
    ev_card = next(e for e in mat_card_changed['previous_change']['evidence_changes'] if e['code'] == '600996')
    assert ev_card['close_changed'] is False
    assert ev_card['report_changed'] is True and ev_card['threshold_changed'] is True
    assert ev_card['previous_thresholds'] == [13.0, 13.0] and ev_card['current_thresholds'] == [12.5, 12.5]

    # Missing today's valid valuation -> vs_previous must return comparable=False instead of fabricating a diff.
    broken_cards = cards_all | {'600996': dict(card_status='待复核', note='触发公告核查', expected_return=None, horizon_years=None)}
    incomparable = capital_material.rule(snap_today, params_today, [Leg(**l) for l in alt_15y['legs']],
                                         cards=broken_cards, previous=prior_ctx)
    assert incomparable['comparison']['vs_previous']['comparable'] is False
    assert '600996' in incomparable['comparison']['vs_previous']['reason']


def test_previous_change_mixed_valid_until_disqualified_and_funding_failure(account, monkeypatch):
    conn, owner = account
    day_prior = datetime.fromisoformat('2026-11-30T15:00:00+08:00')
    day_today = datetime.fromisoformat('2026-12-01T15:00:00+08:00')
    _publish_blind_fixture(conn, '600996', close=12.0, support=13.0, horizon=2.0, created_at=day_prior,
                           paired=True, annual_return=0.16)
    conn.execute(
        "INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
        (day_prior.isoformat(), json.dumps(tracked_groups([dict(code='600996.SH', name='候选600996')], q5=['600996.SH'], small=[], sq3=[]))),
    )
    quote_prices = {'600991': 10.0, '600993': 8.5, '600994': 6.0, '600995': 7.0,
                    '600996': 12.0, '600997': 10.0, '600998': 10.0}
    suspended_600991 = False
    industries_map = MarketDataResult({'600996': '食品'}, 'ok', 'tushare.stock_basic', day_today.isoformat())

    def mock_quotes(codes, industry_cache, quote_day=None, **options):
        qday = quote_day or '2026-12-01'
        out = {}
        for c in codes:
            if c == '600992' or (c == '600991' and suspended_600991):
                out[c] = None
            else:
                out[c] = PriceQuote(quote_prices[c], qday, '15:00:00', 'fixture')
        return out, industries_map

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', mock_quotes)
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS))

    monkeypatch.setattr(db, 'now', lambda: day_prior.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)})
    snap_prev, params_prev, _ = capital_material.prepare(conn)
    legs_prev = [Leg('sell', '600991', 100), Leg('buy', '600996', 100, 'E消费')]
    # 1. Mixed valid_until: sell expires 2026-12-01, buy stays valid until 2026-12-10 -> whole prior plan infeasible today.
    mixed_prop = dict(
        decision='change',
        holdings={code: dict(reason='调仓') for code in snap_prev.holdings},
        changes=[
            dict(legs=[dict(side='sell', code='600991', shares=100)], funding_source='600991',
                 destination='现金', reason_vs_keep='降险', invalidating_evidence='回款改善', valid_until='2026-12-01'),
            dict(legs=[dict(side='buy', code='600996', shares=100, framework='E消费')], funding_source='现金',
                 destination='600996', reason_vs_keep='换仓', invalidating_evidence='毛利率下滑', valid_until='2026-12-10'),
        ],
    )
    mixed_rec = capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snap_prev.account_scope, '2026-11-30'),
        created_by=owner.key_id, snapshot=snap_prev, proposal=mixed_prop,
        ruling=capital_material.rule(snap_prev, params_prev, legs_prev),
        candidate_codes=snap_prev.candidate_closes, close_day='2026-11-30',
    )
    assert mixed_rec['close_day'] == '2026-11-30'

    monkeypatch.setattr(db, 'now', lambda: day_today.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS))
    _, _, mat_mixed = capital_material.prepare(conn)
    reeval_mixed = mat_mixed['previous_change']['today_reevaluation']
    assert reeval_mixed['feasible'] is False and reeval_mixed['plan'] is None
    assert any(b['reason_code'] == 'expired' and b['code'] == '600991' for b in reeval_mixed['blockers'])
    assert mat_mixed['comparisons']['keep']['vs_previous']['comparable'] is False
    assert all('vs_previous' not in row for key in ('sell_to_cash', 'cash_buys', 'sell_then_buy')
               for row in mat_mixed['comparisons'][key])

    # 2. Valid expiry on all legs on close 2026-12-01, then on 2026-12-02 candidate 600996 rises above 13.0 -> disqualified ('ineligible').
    valid_prop = dict(mixed_prop, changes=[
        dict(legs=[dict(side='sell', code='600991', shares=100),
                   dict(side='buy', code='600996', shares=100, framework='E消费')],
             funding_source='600991', destination='600996', reason_vs_keep='换仓',
             invalidating_evidence='毛利率下滑', valid_until='2026-12-10'),
    ])
    snap_d2, params_d2, _ = capital_material.prepare(conn)
    capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snap_d2.account_scope, '2026-12-01'),
        created_by=owner.key_id, snapshot=snap_d2, proposal=valid_prop,
        ruling=capital_material.rule(snap_d2, params_d2, legs_prev),
        candidate_codes=snap_d2.candidate_closes, close_day='2026-12-01',
    )
    day_d3 = datetime.fromisoformat('2026-12-02T15:00:00+08:00')
    quote_prices['600996'] = 14.0
    full_history = {
        '600991': ['10.02', '15', '14', '10'],
        '600992': [None, '12', '11', '11'],
        '600993': [None, None, '9', '8.5'],
        '600994': [None, None, None, '6'],
    }
    monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {
        day: Decimal(price) for day, price in zip(DAYS, full_history[code]) if price is not None})
    monkeypatch.setattr(db, 'now', lambda: day_d3.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS) | {date(2026, 12, 2)})
    _, _, mat_disq = capital_material.prepare(conn)
    reeval_disq = mat_disq['previous_change']['today_reevaluation']
    assert reeval_disq['feasible'] is False and reeval_disq['plan'] is None
    assert any(b['reason_code'] == 'ineligible' and b['code'] == '600996' for b in reeval_disq['blockers'])

    # 3. Funding leg failed ("筹资腿失效"): candidate price returns to 12.0, but funding leg 600991 becomes suspended -> insufficient_sellable.
    quote_prices['600996'] = 12.0
    suspended_600991 = True
    _, _, mat_funding_fail = capital_material.prepare(conn)
    reeval_fund = mat_funding_fail['previous_change']['today_reevaluation']
    assert reeval_fund['feasible'] is False and reeval_fund['plan'] is None
    assert any(b['reason_code'] == 'insufficient_sellable' and b['code'] == '600991' for b in reeval_fund['blockers'])
    assert mat_funding_fail['comparisons']['keep']['vs_previous']['comparable'] is False
    assert all('vs_previous' not in row for key in ('sell_to_cash', 'cash_buys', 'sell_then_buy')
               for row in mat_funding_fail['comparisons'][key])


def test_none_threshold_slot_scan_coverage_cutoff_and_single_adjudication(account, monkeypatch):
    """Cover P1-1 None threshold slots, P1-4 unified cutoff & per-company scan coverage, P2-2 non-addable unknown, and P2-5 single adjudicate."""
    conn, owner = account
    conn.execute("DELETE FROM reports WHERE body='{}'")
    day_prior = datetime.fromisoformat('2026-11-30T15:00:00+08:00')
    day_today = datetime.fromisoformat('2026-12-01T15:00:00+08:00')

    # Publish 600996 with a paired card on day_prior where older card has stance='回避' + no support_below,
    # and newer card has stance='等价格', price=11.0, valid_until='2026-12-01'.
    def publish_card(code: str, *, created_at: datetime, stance_calc: dict, support_below: float | None,
                     is_second_check: bool = False) -> int:
        extra = BlindSecondCheckRun().db_fields() if is_second_check else {}
        req_at = created_at.isoformat()
        fin_at = (created_at + timedelta(seconds=5)).isoformat()
        run_id = db.create_run(conn, code, status='done', created_at=req_at, **extra)
        data = dict(market_date=created_at.date().isoformat(), capture=f'{code}-{req_at}', extra={'context': []})
        db.update_run(conn, run_id, created_at=req_at, finished_at=fin_at,
                      identity=json.dumps({'contract': contract.JUDGMENT_CONTRACT}))
        sha = db.save_material(conn, run_id, dict(version=1, data=data, sha256=material_hash(data)))
        v2 = dict(
            rule='v2', probabilities={'保守': 0.25, '中性': 0.5, '乐观': 0.25},
            annual_return=0.18, zone='测算支持区', support_below=support_below,
        )
        body = dict(
            verdict='值得继续研究', summary='研究依据', stance_calc=stance_calc,
            valuation_calc=dict(
                close=10.5, market_cap=105.0, horizon=2.0, exit_date='2028-12-01', r=0.1, r_low=0.06,
                scenarios={name: dict(exit_cap=140.0, dividends=0, annual_return=0.18) for name in ('保守', '中性', '乐观')},
                v2=v2,
            ),
            risks=[dict(text='成本波动')], gaps=['核实下期订单'],
        )
        return insert_captured_report(conn, run_id, code, f'样本{code}', '2026-09-30', True,
                                      body['verdict'], body | dict(material_sha256=sha))

    # On day_prior, both cards of 600996 have numeric thresholds (11.0, 11.5); on day_today, older card's wait price expires with no support_below -> [11.0, None]!
    monkeypatch.setattr(db, 'now', lambda: day_prior.isoformat())
    publish_card('600996', created_at=day_prior,
                 stance_calc=dict(action='等价格', price=11.5, valid_until='2026-11-30'), support_below=None)
    publish_card('600996', created_at=day_prior + timedelta(seconds=10),
                 stance_calc=dict(action='等价格', price=11.0, valid_until='2026-12-20'), support_below=11.0,
                 is_second_check=True)
    # Held stock 600991 has stance='回避' (not addable).
    _publish_blind_fixture(conn, '600991', close=10.0, support=9.0, horizon=3.0, created_at=day_prior, paired=False)
    conn.execute(
        "INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
        (day_prior.isoformat(), json.dumps(tracked_groups([dict(code='600996.SH', name='候选600996')], q5=['600996.SH'], small=[], sq3=[]))),
    )
    quote_prices = {'600991': 10.0, '600993': 8.5, '600994': 6.0, '600995': 7.0, '600996': 10.5}
    industries_map = MarketDataResult({'600996': '食品'}, 'ok', 'tushare.stock_basic', day_today.isoformat())

    def mock_quotes(codes, industry_cache, quote_day=None, **options):
        qday = quote_day or '2026-12-01'
        return ({c: (None if c == '600992' else PriceQuote(quote_prices[c], qday, '15:00:00', 'fixture'))
                 for c in codes}, industries_map)

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', mock_quotes)
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: set(DAYS))

    snap_prev, params_prev, mat_prev = capital_material.prepare(conn)
    ev_prev = capital_material.candidate_evidence(mat_prev, capital_material.for_model(mat_prev))
    snap_prev = replace(snap_prev, candidate_evidence=ev_prev)
    legs_prev = [Leg('sell', '600991', 100), Leg('buy', '600996', 100, 'E消费')]
    proposal_prev = dict(
        decision='change',
        holdings={code: dict(reason='调仓') for code in snap_prev.holdings},
        changes=[dict(legs=[dict(side='sell', code='600991', shares=100),
                            dict(side='buy', code='600996', shares=100, framework='E消费')],
                      funding_source='600991', destination='600996', reason_vs_keep='预期更高',
                      invalidating_evidence='毛利率下滑', valid_until='2026-12-10')],
    )
    capital_recommendations.save(
        conn, request_id=capital_recommendations.task_key(snap_prev.account_scope, '2026-11-30'),
        created_by=owner.key_id, snapshot=snap_prev, proposal=proposal_prev,
        ruling=capital_material.rule(snap_prev, params_prev, legs_prev, cards=mat_prev['holding_cards'] | {'600996': mat_prev['candidates'][0]['card']}),
        candidate_codes=snap_prev.candidate_closes, close_day='2026-11-30',
    )

    # Scan on day_today covers ONLY 600999 (NOT 600991 or 600996) -> both must stay disclosure_status='unknown'!
    conn.execute(
        "INSERT INTO scans(status,requested_at,started_at,finished_at,summary) VALUES ('done',?,?,?,?)",
        (day_prior.isoformat(), '2026-12-01T10:00:00+08:00', '2026-12-01T10:05:00+08:00',
         json.dumps({'announcements_succeeded': ['600999'], 'failures': []})),
    )

    # Day 2 (2026-12-01): 600996's older card now has threshold=None ([11.0, None]). Must NOT raise TypeError!
    # Because 600996 is ineligible on day_today, _evaluate_previous_change reports ineligible blocker cleanly without failing.
    monkeypatch.setattr(db, 'now', lambda: day_today.isoformat())
    snap_today, params_today, mat_today, prior_ctx = capital_material.prepare_session(conn)
    assert prior_ctx is not None and prior_ctx.feasible is False
    assert mat_today['previous_change']['today_reevaluation']['feasible'] is False
    assert any(b['reason_code'] == 'ineligible' and b['code'] == '600996'
               for b in mat_today['previous_change']['today_reevaluation']['blockers'])

    ev_600996 = next(e for e in mat_today['previous_change']['evidence_changes'] if e['code'] == '600996')
    ev_600991 = next(e for e in mat_today['previous_change']['evidence_changes'] if e['code'] == '600991')
    assert ev_600996['previous_thresholds'] == [11.0, 11.5]
    assert ev_600996['current_thresholds'] == [11.0, None]
    assert ev_600996['threshold_changed'] is True
    assert ev_600996['disclosure_status'] == 'unknown'
    # Held 600991 was not in prior_snapshot.addable_codes -> previous_thresholds stays None (unknown).
    assert ev_600991['previous_thresholds'] is None
    assert ev_600991['threshold_changed'] is None
    assert ev_600991['disclosure_status'] == 'unknown'

    # Unified cutoff: if both a report and a scan_event arrive during fetch_monitor_price_quotes,
    # prepare_session advances snapshot.as_of and detects both together.
    clock_now = [day_today]

    def mock_quotes_publish_during_fetch(codes, industry_cache, quote_day=None, **options):
        later = datetime.fromisoformat('2026-12-01T15:02:00+08:00')
        clock_now[0] = later
        publish_card('600996', created_at=later - timedelta(seconds=30),
                     stance_calc=dict(action='等价格', price=12.0, valid_until='2026-12-20'), support_below=12.0,
                     is_second_check=True)
        conn.execute(
            "INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) "
            "VALUES (1,'600996','doc-1','重大合同','2026-12-01','https://example.com','major_risk',1,?,'covered')",
            ((later - timedelta(seconds=10)).isoformat(),),
        )
        return ({c: (None if c == '600992' else PriceQuote(quote_prices[c], quote_day or '2026-12-01', '15:00:00', 'fixture'))
                 for c in codes}, industries_map)

    monkeypatch.setattr(db, 'now', lambda: clock_now[0].isoformat())
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', mock_quotes_publish_during_fetch)
    snap_cut, _, mat_cut, _ = capital_material.prepare_session(conn)
    assert snap_cut.as_of == datetime.fromisoformat('2026-12-01T15:02:00+08:00')
    ev_cut = next(e for e in mat_cut['previous_change']['evidence_changes'] if e['code'] == '600996')
    assert ev_cut['report_changed'] is True and ev_cut['disclosure_status'] == 'changed'
