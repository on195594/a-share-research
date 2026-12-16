"""Ledger collector/persistence contracts use invented structural accounts, never broker evidence."""
from contextlib import closing
from datetime import timedelta

import pandas as pd
import pytest

from a_share_research import api_keys, db, overview
from a_share_research.account import evidence
from a_share_research.core.market_data import EMPTY_RESPONSE, MarketDataResult
from a_share_research import market
from a_share_research.account import cycle_store, ledger
from a_share_research.policy import domain, monitor_engine, registry, service
from support.account_analysis import open_alert, request
from support.policy import NOW, bind_empty_ledger, observe, scoped_parameters
from support.policy import run_monitor as run


@pytest.mark.parametrize(('entry', 'extra'), [
    (service.evaluate_monitor, ()), (service.evaluate_daily_brief, ()), (service.evaluate_stop_alert, ({},)),
    (service.evaluate_holdings_check, ()),
], ids=['monitor', 'daily_brief', 'stop_alert', 'holdings_check'])
def test_hash_once_across_real_collector_then_detect_tamper_at_next_entry(tmp_path, monkeypatch, entry, extra):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'integrity-test'))
        bind_empty_ledger(conn, principal, tmp_path)
        manifest = registry.register(conn, scoped_parameters())
        active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='activate', reason='test')
        sha, = conn.execute('SELECT opening_evidence FROM account_books').fetchone()
        original = tmp_path / 'account-evidence' / sha
        metadata = original.stat()
        hash_file = evidence._hash_file
        hashed = []

        def count(fd, digest):
            hashed.append(digest)
            return hash_file(fd, digest)

        transport = service._bounded_collect

        def mutate_then_collect(*args, **kwargs):
            with original.open('r+b') as stream:
                first = stream.read(1)
                stream.seek(0)
                stream.write(bytes([first[0] ^ 1]))
            return transport(*args, **kwargs)

        monkeypatch.setattr(evidence, '_hash_file', count)
        monkeypatch.setattr(service, '_bounded_collect', mutate_then_collect)
        receipt = entry(conn, principal, path, 'first', active['id'], *extra)
        assert hashed == [sha]
        assert original.stat().st_size == metadata.st_size and original.stat().st_mode == metadata.st_mode
        if entry is service.evaluate_monitor:
            # The optional card reader can degrade on a failed holdings verification.
            assert receipt['input']['research_result']['cards'] == []
        with pytest.raises((registry.PolicyError, ledger.LedgerError), match='凭证|证据') as error:
            entry(conn, principal, path, 'second', active['id'], *extra)
        assert error.value.status == 409 and hashed == [sha, sha]
        assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0] == 1


def test_ledger_collection_binds_economic_cycles_and_source(ledger_monitor):
    book, _, _, calls = ledger_monitor
    _, conn, principal, _, _ = book
    receipt = run(ledger_monitor)
    assert len(receipt['input']['cycles']) == 1
    assert receipt['input']['cycles'][0]['cycle']['shares'] == 100
    assert receipt['result']['account']['portfolio_value'] is None
    assert receipt['capture_context']['source'] == service.watermarks(conn)
    assert run(ledger_monitor) == receipt and len(calls) == 1
    assert registry.evaluation(conn, principal, receipt['id']) == receipt
    assert registry.inspect(conn) == []


def test_total_only_observation_cannot_value_an_unpriced_holding(ledger_monitor):
    book, *_ = ledger_monitor
    observe(book)
    receipt = run(ledger_monitor)
    assert receipt['capture_context']['source']['last_observation_id'] > 0
    assert receipt['input']['ledger_cash'] == '10000'
    assert receipt['result']['account']['portfolio_value'] is None
    assert receipt['result']['account']['denominator_freshness_status'] == 'unknown'


def test_daily_dividend_checks_preserve_monitor_attention_and_sizing(ledger_monitor, monkeypatch):
    book, _, active, _ = ledger_monitor
    path, conn, principal, _, _ = book
    now = NOW.replace(hour=16)

    def collect(capture, action, database):
        capture.now, capture.quote_day = now, now.date()
        capture.quotes = {'600001': domain.PriceQuote(price=10, quote_date=now.date().isoformat(),
                                                     quote_time='15:00:00', source='sina')}
        if action == 'daily_brief':
            capture.histories = {'600001': monitor_engine.DividendHistory(rows=[], status='ok',
                                                                         source='tushare.dividend', fetched_at=now)}
        return capture

    monkeypatch.setattr(service, '_collect', collect)
    monitor = service.evaluate_monitor(conn, principal, path, 'monitor', active['id'])
    source = monitor['capture_context']['source']
    alerts = overview.current_attention(conn, monitor)
    assert any(alerts.values())
    assert source['analysis_versions'] == {'legacy:1': 0}
    for version in (1, 2):
        brief = service.evaluate_daily_brief(conn, principal, path, f'brief-{version}', active['id'])
        assert brief['result']['dividends']['checked_through'] == {'legacy:1': now.date().isoformat()}
        latest = cycle_store.current(conn, 'a', 'legacy:1')
        assert latest['version'] == version and latest['source'] == 'dividend_watermark'
        assert latest['snapshot']['policy_baseline']['dividend_checked_through'] == now.date().isoformat()
        repeat = service.evaluate_daily_brief(conn, principal, path, f'same-day-{version}', active['id'])
        assert repeat['result']['dividends']['checked_through'] == {}
        assert cycle_store.current(conn, 'a', 'legacy:1') == latest
        assert service.watermarks(conn) == source
        assert overview.current_attention(conn, monitor) == alerts
        now += timedelta(days=1)
    sized = service.position_size(conn, principal, path, 'size', active['id'], monitor_evaluation_id=monitor['id'],
                                  proposal=dict(code='600002', price=10, framework='A'))
    assert sized['result']['status'] == 'ready'
    cycle_store.update(conn, 'a', 'legacy:1', request(book[1:], [open_alert()], version=2), actor_key_id=principal.key_id)
    assert service.watermarks(conn)['analysis_versions'] == {'legacy:1': 3}
    assert overview.current_attention(conn, monitor) is None


@pytest.mark.parametrize('continuous',[False,True])
def test_observation_during_collection_recaptures_with_bound_watermark(ledger_monitor,monkeypatch,continuous):
    book, _, _, calls = ledger_monitor
    _, conn, principal, directory, sha = book
    original = service._collect
    def changed(*args):
        value = original(*args)
        if continuous or len(calls) == 1:
            with closing(db.migrate_database(book[0])) as other:
                ledger.observe(other,principal,'a',ledger.Observation(
                    observed_at=f'2026-11-0{len(calls)}T15:00:00+08:00',total_assets='11200'),directory,sha)
        return value
    monkeypatch.setattr(service,'_collect',changed)
    if continuous:
        with pytest.raises(registry.PolicyError, match='持续变化'):
            run(ledger_monitor)
        assert not conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0]
    else:
        saved = run(ledger_monitor)
        assert saved['capture_context']['source'] == service.watermarks(conn)
    assert len(calls) == 2


def test_wrong_bound_scope_rejects_before_collection(ledger_monitor):
    book, _, active, calls = ledger_monitor
    path, conn, principal, _, _ = book
    manifest = registry.register(conn,scoped_parameters(account_scope='paper'))
    new = registry.activate(conn,manifest['identity'],expected_id=active['id'],request_id='paper',reason='test')
    with pytest.raises(registry.PolicyError,match='账户范围'):
        service.evaluate_monitor(conn,principal,path,'wrong-book',new['id'])
    assert not calls


def test_saved_ledger_context_remains_valid_after_later_observation(ledger_monitor):
    configured = ledger_monitor
    receipt=run(configured)
    book,_,_,_=configured
    observe(book)
    assert registry.inspect(book[1])==[]
    assert run(configured)==receipt


def test_ledger_valuation_uses_same_batch_closing_quotes(ledger_monitor, monkeypatch):
    book, *_ = ledger_monitor
    observe(book, total='11200')
    close = NOW.replace(hour=15)
    def account_at(stamp, request_id):
        def collect(inputs, action, database):
            from a_share_research.policy.domain import PriceQuote
            inputs.now = close + timedelta(hours=1)
            inputs.quote_day = close.date()
            inputs.quotes = {'600001': PriceQuote(price='120', quote_date=stamp.date().isoformat(),
                                                 quote_time=stamp.time().isoformat(), source='sina')}
            return inputs
        monkeypatch.setattr(service, '_collect', collect)
        return run(ledger_monitor, request_id)['result']['account']
    account = account_at(close, 'closing-quote')
    assert float(account['portfolio_value']) == 10000 + 100 * 120
    assert float(account['stock_weight_pct']) <= 100
    assert account['portfolio_value_as_of'] == close.isoformat()
    assert account_at(close - timedelta(days=1), 'previous-close')['portfolio_value'] is None
    assert account_at(close - timedelta(seconds=1), 'before-close')['portfolio_value'] is None


class Bars:
    """Cached daily-bar gateway stand-in: answers each requested window from a fixed result list."""

    def __init__(self, *results):
        self.results, self.windows = list(results), []

    def fetch_daily_bars(self, code, start, end):
        self.windows.append((code, start, end))
        return self.results.pop(0)


def test_suspended_holding_uses_last_daily_close_in_denominator(ledger_monitor, monkeypatch):
    frame = pd.DataFrame({'date': ['2026-09-29', '2026-09-30'], 'close': [9.0, 10.0]})
    bars = Bars(MarketDataResult(frame, 'ok', 'tushare.daily', NOW.isoformat(), source_as_of='2026-09-30'))
    monkeypatch.setattr(market, 'market_data_provider', lambda: bars)
    from a_share_research.policy.domain import PriceQuote
    def collect(inputs, action, database):
        inputs.now, inputs.quote_day = NOW, NOW.date()
        inputs.quotes = {'600001': None}
        prior = market.holding_quote('600001', None, NOW, halted_today=True)
        inputs.valuation_quotes = {'600001': PriceQuote.model_validate(prior, from_attributes=True)}
        return inputs
    monkeypatch.setattr(service, '_collect', collect)
    receipt = run(ledger_monitor)
    assert float(receipt['result']['account']['portfolio_value']) == 10000 + 100 * 10
    assert receipt['result']['account']['portfolio_value_as_of'] == '2026-09-30T15:00:00+08:00'
    assert receipt['input']['quotes']['600001'] is None
    assert bars.windows == [('600001', '2025-10-06', '2026-11-10')]


def test_missing_quote_requires_evidence_to_carry_a_prior_close(monkeypatch):
    frame = pd.DataFrame({'date': ['2026-11-10'], 'close': [10.0]})
    bar = MarketDataResult(frame, 'ok', 'tushare.daily', NOW.isoformat(), source_as_of='2026-11-10')
    monkeypatch.setattr(market, 'market_data_provider', lambda: Bars(bar))
    assert market.holding_quote('600001', None, NOW) is None
    prior = market.holding_quote('600001', None, NOW, halted_today=True)
    assert prior.price == 10 and prior.suspended is True
    same_day = market.holding_quote('600001', None, NOW, quote_day='2026-11-10')
    assert same_day.price == 10 and same_day.suspended is None


def test_last_close_falls_back_to_full_history_only_for_an_empty_window(monkeypatch):
    frame = pd.DataFrame({'date': ['2024-01-05'], 'close': [7.5]})
    empty = MarketDataResult(None, 'failed', 'tushare.daily', NOW.isoformat(), error_code=EMPTY_RESPONSE)
    bars = Bars(empty, MarketDataResult(frame, 'ok', 'tushare.daily', NOW.isoformat(), source_as_of='2024-01-05'))
    monkeypatch.setattr(market, 'market_data_provider', lambda: bars)
    quote = market.last_close('600001', NOW)
    assert (quote.price, quote.quote_as_of, quote.suspended) == (7.5, '2024-01-05T15:00:00', None)
    assert [start for _, start, _ in bars.windows] == ['2025-10-06', '1990-12-01']

    failed = Bars(MarketDataResult(None, 'failed', 'tushare.daily', NOW.isoformat(), error_code='TIMEOUT'))
    monkeypatch.setattr(market, 'market_data_provider', lambda: failed)
    assert market.last_close('600001', NOW) is None and len(failed.windows) == 1


def test_monitor_applicability_and_derived_negative_cases(ledger_monitor, monkeypatch):
    import json
    from a_share_research.policy import account_view

    book, _, active, _ = ledger_monitor
    path, conn, principal, _, _ = book
    now = NOW.replace(hour=16)

    def collect(capture, action, database):
        capture.now, capture.quote_day = now, now.date()
        capture.quotes = {'600001': domain.PriceQuote(price=10, quote_date=now.date().isoformat(),
                                                     quote_time='15:00:00', source='sina')}
        if action == 'daily_brief':
            capture.histories = {'600001': monitor_engine.DividendHistory(rows=[], status='ok',
                                                                         source='tushare.dividend', fetched_at=now)}
        return capture

    monkeypatch.setattr(service, '_collect', collect)
    mon1 = service.evaluate_monitor(conn, principal, path, 'mon-1', active['id'])
    brief = service.evaluate_daily_brief(conn, principal, path, 'brief-1', active['id'])
    hcheck = service.evaluate_holdings_check(conn, principal, path, 'hc-1', active['id'])
    sized = service.position_size(conn, principal, path, 'size-1', active['id'],
                                  monitor_evaluation_id=mon1['id'], proposal=dict(code='600002', price=10, framework='A'))

    # Dividend check progress alone preserves current_monitor and current_attention.
    assert account_view.current_monitor(conn)['id'] == mon1['id']
    assert overview.current_attention(conn, mon1) is not None

    # 1. Non-monitor parent_id (daily_brief, holdings_check, derived_position_size) is rejected by _derived.
    for idx, non_monitor in enumerate((brief, hcheck, sized)):
        with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
            service.position_size(conn, principal, path, f'bad-parent-{idx}', active['id'],
                                  monitor_evaluation_id=non_monitor['id'],
                                  proposal=dict(code='600002', price=10, framework='A'))
        with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
            service.portfolio_scenario(conn, principal, path, f'bad-scen-{idx}', active['id'],
                                       monitor_evaluation_id=non_monitor['id'],
                                       proposal=dict(sales={'600001': 50}, fees='5'))

    # 2. Observation invalidates mon1; even after saving a fresh mon2, explicit parent_id=mon1 is still rejected!
    observe(book)
    assert account_view.current_monitor(conn) is None
    assert overview.current_attention(conn, mon1) is None
    mon2 = service.evaluate_monitor(conn, principal, path, 'mon-2', active['id'])
    assert account_view.current_monitor(conn)['id'] == mon2['id']
    with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
        service.position_size(conn, principal, path, 'stale-parent-after-obs', active['id'],
                              monitor_evaluation_id=mon1['id'], proposal=dict(code='600002', price=10, framework='A'))

    # 3. Same-policy re-activation invalidates mon2 for current_monitor, current_attention, and _derived.
    act2 = registry.activate(conn, active['identity'], expected_id=active['id'],
                             request_id='reactivate', reason='same-identity')
    assert account_view.current_monitor(conn) is None
    assert overview.current_attention(conn, mon2) is None
    with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
        service.portfolio_scenario(conn, principal, path, 'stale-after-reactivate', act2['id'],
                                   monitor_evaluation_id=mon2['id'], proposal=dict(sales={'600001': 50}, fees='5'))

    # 4. Parent risk_policy != manifest['parameters'] (internally consistent so read_snapshot passes) is rejected by _derived.
    mon3 = service.evaluate_monitor(conn, principal, path, 'mon-3', act2['id'])
    tampered_input = dict(mon3['input'])
    tampered_input['risk_policy'] = dict(tampered_input['risk_policy']) | {'confirmation_ref': 'tampered-ref'}
    tampered_result = dict(mon3['result'])
    tampered_result['account'] = dict(tampered_result['account'])
    tampered_result['account']['risk_policy'] = dict(tampered_result['account']['risk_policy']) | {'confirmation_ref': 'tampered-ref'}
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute('UPDATE policy_evaluations SET input=?, result=? WHERE id=?',
                 (json.dumps(tampered_input), json.dumps(tampered_result), mon3['id']))
    with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
        service.position_size(conn, principal, path, 'mismatch-params', act2['id'],
                              monitor_evaluation_id=mon3['id'], proposal=dict(code='600002', price=10, framework='A'))


def test_expired_policy_invalidates_monitor_across_reads_derived_and_freeze(ledger_monitor, monkeypatch):
    from datetime import date, datetime
    from decimal import Decimal
    from a_share_research import capital_snapshot
    from a_share_research.core.providers.sina_quotes import PriceQuote
    from a_share_research.policy import account_view

    book, _, active, _ = ledger_monitor
    path, conn, principal, _, _ = book
    now = NOW.replace(hour=16)
    clock = [now.isoformat()]
    monkeypatch.setattr(db, 'now', lambda: clock[0])

    expiring_params = scoped_parameters(
        effective_from=(now - timedelta(days=1)).isoformat(),
        effective_to=(now + timedelta(hours=1)).isoformat(),
        confirmed_at=(now - timedelta(hours=2)).isoformat(),
        drawdown_halt_amount=15000,
        slippage_bps=10,
    )
    expiring_params['field_sources'] |= dict(drawdown_halt_amount='policy_file', slippage_bps='policy_file')
    manifest = registry.register(conn, expiring_params)
    active2 = registry.activate(conn, manifest['identity'], expected_id=active['id'],
                                request_id='expiring-policy', reason='expiry-test')

    def collect(capture, action, database):
        capture.now = datetime.fromisoformat(clock[0])
        capture.quote_day = capture.now.date()
        capture.quotes = {'600001': domain.PriceQuote(price=10, quote_date=capture.now.date().isoformat(),
                                                     quote_time='15:00:00', source='sina')}
        return capture

    monkeypatch.setattr(service, '_collect', collect)
    mon = service.evaluate_monitor(conn, principal, path, 'mon-exp', active2['id'])
    assert account_view.active_activation(conn)['id'] == active2['id']
    assert account_view.current_monitor(conn)['id'] == mon['id']
    assert overview.current_attention(conn, mon) is not None
    assert overview.portfolio_alerts(conn) is not None
    assert overview.company_overview(conn, '600001')['policy']['current'] is True
    assert overview.holdings_snapshot(conn, '600001', frozen_at=clock[0])['monitor']['evaluation_id'] == mon['id']

    # Advance clock past effective_to without modifying ledger or policy activations.
    clock[0] = (now + timedelta(hours=2)).isoformat()
    assert account_view.active_activation(conn) is None
    assert account_view.current_monitor(conn) is None
    assert overview.current_attention(conn, mon) is None
    assert overview.portfolio_alerts(conn) is None
    assert overview.company_overview(conn, '600001')['policy']['current'] is False
    assert overview.holdings_snapshot(conn, '600001', frozen_at=clock[0])['monitor'] is None
    with pytest.raises(registry.PolicyError, match='不在生效期'):
        service.position_size(conn, principal, path, 'derived-expired', active2['id'],
                              monitor_evaluation_id=mon['id'], proposal=dict(code='600002', price=10, framework='A'))

    # Reset in-window, then cross effective_to during quote collection -> freeze re-verification rejects.
    clock[0] = now.isoformat()
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date(2026, 11, 11)})
    monkeypatch.setattr(capital_snapshot, 'benchmark_returns', lambda history, days: {})
    monkeypatch.setattr(capital_snapshot, 'market_breadth', lambda close_day, halted: {})
    monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {date(2026, 11, 11): Decimal('10')})

    def expire_during_quotes(codes, industry_cache, quote_day=None):
        clock[0] = (now + timedelta(hours=2)).isoformat()
        quotes = {c: PriceQuote(10.0, '2026-11-11', '15:00:00', 'fixture') for c in codes}
        return quotes, None

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', expire_during_quotes)
    with pytest.raises(registry.PolicyError, match='不在生效期'):
        capital_snapshot.freeze(conn)
