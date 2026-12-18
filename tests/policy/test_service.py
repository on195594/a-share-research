"""Policy monitor, ledger capture, and derived transport/sizing/scenario tests."""
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import sqlite3
import threading

from fastapi.testclient import TestClient
import pandas as pd
import pytest

from a_share_research import api_keys, candidates, capital_snapshot, db, event_discovery, gate, market, overview, research_queries
from a_share_research.account import cycle_store, ledger
from a_share_research.core.market_data import EMPTY_RESPONSE, MarketDataResult
from a_share_research.core.providers.sina_quotes import PriceQuote as SinaPriceQuote
from a_share_research.policy import account_view, domain, monitor_engine, registry, service
from a_share_research.policy.models import MonitorSnapshot
from a_share_research.policy.portfolio_scenario import compare
from a_share_research.tools.registry import Context, ToolError, invoke
from policy.helpers import stock
from support.account_analysis import open_alert, request
from support.mcp import ORIGIN, tool_data, tool_error
from support.policy import NOW, bind_empty_ledger, observe, run_monitor as run_ledger, scoped_parameters


SIZE_PROPOSAL = dict(code='600900', price=29.5, framework='A')
SCENARIO_PROPOSAL = dict(sales={'600000': 100}, fees=5.0)


def run(setup, request_id='monitor-once', expected=None):
    path, conn, principals, _, activation, _, _ = setup
    return service.evaluate_monitor(conn, principals['assistant'], path, request_id,
                                    activation['id'] if expected is None else expected)


def _derive(kind, setup, parent, request_id='derived', **kwargs):
    path, conn, principals, _, active, _, _ = setup
    fn = service.position_size if kind == 'sizing' else service.portfolio_scenario
    default = SIZE_PROPOSAL if kind == 'sizing' else SCENARIO_PROPOSAL
    return fn(conn, principals[kwargs.pop('role', 'assistant')], path, request_id,
              kwargs.pop('expected', active['id']), kwargs.pop('reference', parent['id']),
              kwargs.pop('proposal', default))


def _account_rows(conn):
    return {row[0]: [tuple(item) for item in conn.execute('SELECT * FROM "' + row[0] + '"')]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'account_%'")}


@pytest.fixture
def parent(policy_setup):
    path, conn, principals, _, active, _, _ = policy_setup
    return service.evaluate_monitor(conn, principals['assistant'], path, 'parent-monitor', active['id'])


def test_capture_receipt_binds_identity_source_inputs_and_is_idempotent(policy_setup):
    path, conn, principals, manifest, activation, bundle, captured = policy_setup
    result = run(policy_setup)
    assert result['mode'] == 'service_monitor_capture'
    assert result['identity'] == manifest['identity'] and result['activation_id'] == activation['id']
    assert result['input'] == bundle.model_dump(mode='json')
    assert 'input_hash' not in result and 'result_hash' not in result
    context = result['capture_context']
    assert context['source']['account_id'] == 'a'
    assert context['request'] == {'action': 'policy.monitor', 'expected_activation_id': activation['id']}
    assert context['source'] == service.watermarks(conn)
    assert run(policy_setup) == result
    assert len(captured) == 1
    registry.activate(conn, manifest['identity'], expected_id=activation['id'],
                      request_id='next-after-receipt', reason='receipt lookup must precede pointer check')
    assert run(policy_setup) == result and len(captured) == 1
    with pytest.raises(registry.PolicyError) as changed:
        run(policy_setup, 'no-original-receipt')
    assert changed.value.code == 'policy_activation_changed'
    assert len(captured) == 1
    assert registry.evaluation(conn, principals['assistant'], result['id']) == result
    assert registry.inspect(conn) == []


@pytest.mark.parametrize('case', ['missing', 'wrong-pointer', 'unauthorized'])
def test_invalid_source_or_access_fails_before_collection(policy_setup, case):
    _, conn, principals, _, _, _, captured = policy_setup
    if case == 'missing':
        conn.execute('UPDATE account_books SET is_bound=0')
    if case == 'unauthorized':
        assert api_keys.revoke(conn, principals['assistant'].key_id)
    with pytest.raises(registry.PolicyError) as error:
        run(policy_setup, expected=999 if case == 'wrong-pointer' else None)
    assert error.value.code is None
    assert captured == []
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0] == 0


def test_no_activation_never_collects(policy_setup):
    _, conn, _, _, _, _, captured = policy_setup
    conn.execute('DROP TRIGGER policy_activations_no_delete')
    conn.execute('DELETE FROM policy_activations')
    with pytest.raises(registry.PolicyError, match='登记并启用') as error:
        run(policy_setup)
    assert error.value.code is None
    assert captured == []


@pytest.mark.parametrize('change', ['policy', 'source', 'revocation', 'both'])
def test_changes_during_capture_reject_without_receipt(policy_setup, monkeypatch, change):
    path, conn, principals, manifest, activation, bundle, _ = policy_setup

    def collect(*args):
        other = db.migrate_database(path)
        try:
            if change in ('policy', 'both'):
                registry.activate(other, manifest['identity'], expected_id=activation['id'], request_id='next', reason='changed')
            if change in ('source', 'both'):
                other.execute('UPDATE account_books SET is_bound=0')
            if change == 'revocation':
                api_keys.revoke(other, principals['assistant'].key_id)
        finally:
            other.close()
        return bundle

    monkeypatch.setattr(service, '_collect', collect)
    with pytest.raises(registry.PolicyError):
        run(policy_setup)
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 0


def test_storage_fault_does_not_save_receipt(policy_setup):
    conn = policy_setup[1]
    conn.execute("CREATE TRIGGER fail_capture BEFORE INSERT ON policy_evaluations BEGIN SELECT RAISE(ABORT,'disk fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match='disk fault'):
        run(policy_setup)
    assert not conn.in_transaction
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 0


def test_internally_balanced_cash_tamper_cannot_increase_sizing_budget(policy_setup):
    path, conn, principals, _, active, _, _ = policy_setup
    saved = run(policy_setup)
    account = saved['result']['account']
    account['ledger_cash'] = account['portfolio_value'] = '1000000'
    account['denominator_components']['account_value'] = '1000000'
    MonitorSnapshot.model_validate(saved['result'])
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute('UPDATE policy_evaluations SET result=? WHERE id=?', (gate.canonical(saved['result']), saved['id']))
    with pytest.raises(registry.PolicyError, match='评估记录或采集来源损坏'):
        service.position_size(conn, principals['assistant'], path, 'cash', active['id'], saved['id'], SIZE_PROPOSAL)
    assert registry.inspect(conn)
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 1


@pytest.mark.parametrize('action,tamper', [
    ('monitor', 'action'),
    ('monitor', 'fresh'),
    ('monitor', 'quote_day'),
    ('monitor', 'now'),
    ('monitor', 'offset'),
    ('daily_brief', 'action'),
])
def test_cross_day_signal_cannot_be_promoted_on_read(policy_setup, action, tamper):
    path, conn, principals, _, active, bundle, _ = policy_setup
    bundle.now = datetime.fromisoformat('2026-12-06T10:00:00+08:00')
    if tamper == 'offset':
        bundle.now = datetime.fromisoformat('2026-12-05T08:00:00+08:00')
    bundle.quote_day = date(2026, 12, 4)
    position = stock(shares=500)
    condition, = position.analysis.l3_conditions
    condition.status, condition.action_level = 'triggered', 'exit'
    bundle.cycles = [position]
    bundle.ledger_cash = Decimal(950000)
    bundle.quotes = {'600036': domain.PriceQuote(price=100, quote_date='2026-12-04', quote_time='15:00:03',
                                                  previous_close=100, industry_change_pct=0, source='sina')}
    ctx = Context(conn, path, principals['assistant'])
    request_args = dict(request_id='weekend', expected_activation_id=active['id'])
    evaluate = service.evaluate_monitor if action == 'monitor' else service.evaluate_daily_brief
    saved = evaluate(conn, principals['assistant'], path, **request_args)
    args = dict(evaluation_id=saved['id'])
    assert invoke(ctx, 'policy_evaluation', args)['data'] == saved
    result, inputs = saved['result'], saved['input']
    snap = result if action == 'monitor' else result['snapshot']
    assert snap['action_status'] == 'review_candidate' and snap['data_status'] == 'complete'
    assert any(item['candidate'] == 'trade' for item in snap['escalations'])
    if tamper == 'offset':
        snap.update(as_of='2026-12-04T23:00:00-01:00', action_status='trade_candidate', requires_user_confirmation=True)
        snap['holdings'][0]['quote']['status'] = 'fresh'
    elif tamper == 'action':
        snap.update(action_status='trade_candidate', requires_user_confirmation=True)
    elif tamper == 'fresh':
        snap['holdings'][0]['quote']['status'] = 'fresh'
    elif tamper == 'quote_day':
        inputs['quote_day'] = '2026-12-06'
    else:
        inputs['now'] = '2026-12-06T11:00:00+08:00'
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute('UPDATE policy_evaluations SET input=?,result=? WHERE id=?',
                 (gate.canonical(inputs), gate.canonical(result), saved['id']))
    with pytest.raises(ToolError) as rejected:
        invoke(ctx, 'policy_evaluation', args)
    assert rejected.value.status == 409
    with pytest.raises(registry.PolicyError, match='评估记录或采集来源损坏'):
        evaluate(conn, principals['assistant'], path, **request_args)
    if action == 'monitor':
        with pytest.raises(research_queries.RequestError) as caught:
            overview.monitor_detail(conn, saved['id'])
        assert caught.value.status == 409
        for tool, proposal in [('position_size', SIZE_PROPOSAL),
                               ('portfolio_scenario', dict(sales={'600036': 100}, fees=5.0))]:
            with pytest.raises(registry.PolicyError, match='评估记录或采集来源损坏'):
                getattr(service, tool)(conn, principals['assistant'], path, tool, active['id'], saved['id'], proposal)
    assert registry.inspect(conn)
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 1


def test_context_tamper_is_found_in_read_and_inspection(policy_setup):
    _, conn, principals, _, _, _, _ = policy_setup
    result = run(policy_setup)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute("UPDATE policy_evaluations SET capture_context='{}'")
    with pytest.raises(registry.PolicyError, match='损坏'):
        registry.evaluation(conn, principals['assistant'], result['id'])
    assert registry.inspect(conn)


def test_concurrent_same_request_returns_one_committed_receipt(policy_setup, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path, conn, principals, _, activation, bundle, _ = policy_setup
    barrier = Barrier(2)

    def capture(*a, **k):
        barrier.wait(timeout=5)
        return deepcopy(bundle)

    monkeypatch.setattr(service, '_collect', capture)

    def invoke_other(_):
        other = sqlite3.connect(path, isolation_level=None, timeout=5)
        other.row_factory = sqlite3.Row
        other.execute('PRAGMA foreign_keys=ON')
        try:
            return service.evaluate_monitor(other, principals['assistant'], path, 'concurrent', activation['id'])
        finally:
            other.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(invoke_other, range(2)))
    assert results[0] == results[1]
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0] == 1
    assert registry.inspect(conn) == []


def test_capture_deadline_returns_504_without_waiting_for_the_collector(policy_setup, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(service, 'CAPTURE_TIMEOUT', 0.05)
    monkeypatch.setattr(service, '_collect', lambda *args: release.wait(5))
    try:
        with pytest.raises(registry.PolicyError) as error:
            run(policy_setup)
        assert error.value.status == 504
        assert policy_setup[1].execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 0
    finally:
        release.set()


@pytest.mark.parametrize('failure', [ValueError, OSError])
def test_collector_failure_never_echoes_details(policy_setup, monkeypatch, caplog, failure):
    def collect(*args):
        raise failure('private-provider-detail')

    monkeypatch.setattr(service, '_collect', collect)
    with pytest.raises(registry.PolicyError) as error:
        run(policy_setup)
    assert error.value.status == 503 and 'private-provider-detail' not in str(error.value)
    assert failure.__name__ in caplog.text and 'private-provider-detail' not in caplog.text


def test_real_capture_with_explicit_empty_account_needs_no_market_request(tmp_path):
    path = tmp_path / 'app.db'
    with db.migrate_database(path) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'empty-collector'))
        bind_empty_ledger(conn, principal, tmp_path)
        manifest = registry.register(conn, scoped_parameters())
        active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='start', reason='test')
        saved = service.evaluate_monitor(conn, principal, path, 'empty', active['id'])
        assert saved['input']['quotes'] == {} and saved['input']['cycles'] == []
        assert saved['input']['industry_result'] is None
        assert saved['result']['account']['portfolio_value'] == '10000'


def test_changed_machine_code_survives_tools_mapping_but_no_other_conflict(policy_setup):
    path, conn, principals, manifest, activation, _, _ = policy_setup
    registry.activate(conn, manifest['identity'], expected_id=activation['id'],
                      request_id='new-pointer', reason='test exact machine rejection')
    ctx = Context(conn, path, principals['assistant'])
    with pytest.raises(ToolError) as caught:
        invoke(ctx, 'policy_monitor', dict(request_id='no-receipt', expected_activation_id=activation['id']))
    assert caught.value.status == 409 and caught.value.code == 'policy_activation_changed'
    with pytest.raises(ToolError) as caught:
        invoke(ctx, 'policy_monitor', dict(request_id='unknown-pointer', expected_activation_id=999))
    assert caught.value.code == 'conflict'


# --- Derived transport (position_size & portfolio_scenario) ---


@pytest.mark.parametrize('kind', ['sizing', 'scenario'])
def test_derived_transport_uses_saved_reference_is_idempotent_and_read_only(policy_setup, parent, monkeypatch, kind):
    monkeypatch.setattr(service, '_bounded_collect', lambda *a, **k: pytest.fail('derived cannot capture inputs'))
    monkeypatch.setattr(service, '_collect', lambda *a, **k: pytest.fail('derived cannot capture inputs'))
    _, conn, principals, _, active, _, _ = policy_setup
    before_accounts = _account_rows(conn)
    original_parent = deepcopy(parent)
    saved = _derive(kind, policy_setup, parent)
    if kind == 'sizing':
        assert saved['mode'] == 'derived_position_size'
        assert saved['input']['proposal'] == service.PositionProposal.model_validate(SIZE_PROPOSAL).model_dump(mode='json')
        assert saved['result']['status'] == 'ready'
        assert saved['result']['sizing']['max_shares'] == 0
        changed_proposal = dict(proposal=SIZE_PROPOSAL | {'price': 30.0})
    else:
        assert saved['mode'] == 'derived_portfolio_scenario'
        assert saved['input']['proposal'] == service.ScenarioProposal.model_validate(SCENARIO_PROPOSAL).model_dump(mode='json')
        assert saved['result']['status'] == 'unavailable'
        assert saved['result']['error'] and saved['result']['scenario'] is None
        changed_proposal = dict(proposal=SCENARIO_PROPOSAL | {'fees': 6.0})
    assert saved['input']['monitor_evaluation'] == dict(id=parent['id'])
    assert 'snapshot' not in saved['input']
    assert 'input_hash' not in saved and 'result_hash' not in saved
    assert _derive(kind, policy_setup, parent) == saved
    assert registry.evaluation(conn, principals['assistant'], saved['id']) == saved
    assert registry.inspect(conn) == []
    assert parent == original_parent and _account_rows(conn) == before_accounts
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 2
    for changed in (changed_proposal, dict(reference=parent['id'] + 1), dict(expected=active['id'] + 1)):
        with pytest.raises(registry.PolicyError, match='不同'):
            _derive(kind, policy_setup, parent, **changed)


@pytest.mark.parametrize('kind', ['sizing', 'scenario'])
def test_derived_tools_using_captured_snapshot_transport_injection(policy_setup, kind):
    path, conn, principals, _, active, bundle, _ = policy_setup
    bundle.cycles = [stock('600000', shares=100, price=10, now=bundle.now)]
    bundle.ledger_cash = Decimal(99000)
    bundle.quotes = {'600000': domain.PriceQuote(price=10, previous_close=10, industry_change_pct=0,
                                                  quote_date=bundle.quote_day.isoformat(), quote_time='15:00:00', source='fixture')}
    before_accounts = _account_rows(conn)
    mon = service.evaluate_monitor(conn, principals['assistant'], path, f'captured-{kind}', active['id'])
    saved = _derive(kind, policy_setup, mon, request_id=f'req-{kind}')
    assert saved['result']['status'] == 'ready'
    if kind == 'sizing':
        assert saved['result']['sizing']['max_shares'] == 300
    else:
        expected = service.ScenarioResult(
            status='ready',
            scenario=compare(registry.evaluation(conn, principals['assistant'], mon['id']).snapshot,
                             SCENARIO_PROPOSAL['sales'], fees=SCENARIO_PROPOSAL['fees']),
        )
        assert saved['result'] == expected.model_dump(mode='json')
        assert _account_rows(conn) == before_accounts
    assert registry.inspect(conn) == []


@pytest.mark.parametrize('field', ['input', 'result'])
def test_corrupt_parent_payload_prevents_derive_and_breaks_existing_reference(policy_setup, parent, field):
    _, conn, principals, _, _, _, _ = policy_setup
    saved = _derive('sizing', policy_setup, parent)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute(f'UPDATE policy_evaluations SET {field}=? WHERE id=?', ('{"tampered":true}', parent['id']))
    with pytest.raises(registry.PolicyError):
        _derive('sizing', policy_setup, parent, 'corrupt-parent')
    with pytest.raises(registry.PolicyError):
        registry.evaluation(conn, principals['assistant'], saved['id'])
    assert registry.inspect(conn)
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 2


@pytest.mark.parametrize('kind', ['sizing', 'scenario'])
def test_mcp_validates_derived_tool_arguments(policy_setup, parent, mcp_app, kind):
    path, conn, _, _, active, _, _ = policy_setup
    token = api_keys.create(conn, f'{kind}-http')
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        if kind == 'sizing':
            name = 'policy_position_size'
            args = dict(request_id='sizing-http', expected_activation_id=active['id'],
                        monitor_evaluation_id=parent['id'], proposal=SIZE_PROPOSAL)
            bad = args | {'proposal': SIZE_PROPOSAL | {'price': 0}}
        else:
            name = 'policy_portfolio_scenario'
            args = dict(request_id='scenario-http', expected_activation_id=active['id'],
                        monitor_evaluation_id=parent['id'], proposal=SCENARIO_PROPOSAL)
            bad = args | {'proposal': SCENARIO_PROPOSAL | {'sales': {'600000': True}}}
        assert tool_error(client, token, name, bad)['code'] == 'invalid_arguments'
        tool_data(client, token, name, args)


def test_concurrent_writer_cannot_change_source_during_sizing(policy_setup, parent, monkeypatch):
    path, conn, *_ = policy_setup
    original = service.size

    def calculate(*args, **kwargs):
        second = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                second.execute('UPDATE account_books SET is_bound=0')
        finally:
            second.close()
        return original(*args, **kwargs)

    monkeypatch.setattr(service, 'size', calculate)
    assert _derive('sizing', policy_setup, parent)['result']['status'] == 'ready'
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 2


def test_missing_derived_parent_id_is_a_readable_integrity_failure(policy_setup, parent):
    _, conn, principals, _, _, _, _ = policy_setup
    saved = _derive('sizing', policy_setup, parent)
    broken = deepcopy(saved['input'])
    del broken['monitor_evaluation']['id']
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute('UPDATE policy_evaluations SET input=? WHERE id=?', (gate.canonical(broken), saved['id']))
    with pytest.raises(registry.PolicyError, match='派生评估'):
        registry.evaluation(conn, principals['assistant'], saved['id'])
    assert registry.inspect(conn)


def test_cross_operation_request_conflict_and_invalid_parent_kinds(policy_setup, parent):
    path, conn, principals, _, active, _, _ = policy_setup
    sizing = service.position_size(conn, principals['assistant'], path, 'sizing-request', active['id'], parent['id'],
                                   SIZE_PROPOSAL)
    with pytest.raises(registry.PolicyError, match='不同'):
        _derive('scenario', policy_setup, parent, 'sizing-request')
    with pytest.raises(registry.PolicyError, match='当前账本'):
        _derive('scenario', policy_setup, sizing, 'derived-parent')
    saved = _derive('scenario', policy_setup, parent)
    with pytest.raises(registry.PolicyError, match='不同'):
        service.position_size(conn, principals['assistant'], path, saved['request_id'], active['id'], parent['id'],
                              SIZE_PROPOSAL)


def test_source_and_policy_drift_preserve_saved_retry(policy_setup, parent):
    _, conn, principals, manifest, active, _, _ = policy_setup
    saved = _derive('scenario', policy_setup, parent)
    conn.execute('UPDATE account_books SET is_bound=0')
    with pytest.raises(registry.PolicyError, match='当前账本'):
        _derive('scenario', policy_setup, parent, 'new-source')
    new = registry.activate(conn, manifest['identity'], expected_id=active['id'],
                            request_id='scenario-reactivate', reason='transport fixture')
    assert _derive('scenario', policy_setup, parent) == saved
    assert registry.evaluation(conn, principals['assistant'], saved['id']) == saved
    with pytest.raises(registry.PolicyError, match='生效政策'):
        _derive('scenario', policy_setup, parent, 'old-activation')
    with pytest.raises(registry.PolicyError, match='当前账本'):
        _derive('scenario', policy_setup, parent, 'new-activation', expected=new['id'])
    assert registry.inspect(conn) == []


# --- Ledger collector, valuation quotes & expiry ---


def test_ledger_collection_binds_economic_cycles_and_source(ledger_monitor):
    book, _, _, calls = ledger_monitor
    _, conn, principal, _, _ = book
    receipt = run_ledger(ledger_monitor)
    assert len(receipt['input']['cycles']) == 1
    assert receipt['input']['cycles'][0]['cycle']['shares'] == 100
    assert receipt['result']['account']['portfolio_value'] is None
    assert receipt['capture_context']['source'] == service.watermarks(conn)
    assert run_ledger(ledger_monitor) == receipt and len(calls) == 1
    assert registry.evaluation(conn, principal, receipt['id']) == receipt
    assert registry.inspect(conn) == []


def test_total_only_observation_cannot_value_an_unpriced_holding(ledger_monitor):
    book, *_ = ledger_monitor
    observe(book)
    receipt = run_ledger(ledger_monitor)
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


@pytest.mark.parametrize('continuous', [False, True])
def test_observation_during_collection_recaptures_with_bound_watermark(ledger_monitor, monkeypatch, continuous):
    book, _, _, calls = ledger_monitor
    _, conn, principal, directory, sha = book
    original = service._collect

    def changed(*args):
        value = original(*args)
        if continuous or len(calls) == 1:
            with closing(db.migrate_database(book[0])) as other:
                ledger.observe(other, principal, 'a', ledger.Observation(
                    observed_at=f'2026-11-0{len(calls)}T15:00:00+08:00', total_assets='11200'), directory, sha)
        return value

    monkeypatch.setattr(service, '_collect', changed)
    if continuous:
        with pytest.raises(registry.PolicyError, match='持续变化'):
            run_ledger(ledger_monitor)
        assert not conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0]
    else:
        saved = run_ledger(ledger_monitor)
        assert saved['capture_context']['source'] == service.watermarks(conn)
    assert len(calls) == 2


def test_wrong_bound_scope_rejects_before_collection(ledger_monitor):
    book, _, active, calls = ledger_monitor
    path, conn, principal, _, _ = book
    manifest = registry.register(conn, scoped_parameters(account_scope='paper'))
    new = registry.activate(conn, manifest['identity'], expected_id=active['id'], request_id='paper', reason='test')
    with pytest.raises(registry.PolicyError, match='账户范围'):
        service.evaluate_monitor(conn, principal, path, 'wrong-book', new['id'])
    assert not calls


def test_saved_ledger_context_remains_valid_after_later_observation(ledger_monitor):
    receipt = run_ledger(ledger_monitor)
    book, *_ = ledger_monitor
    observe(book)
    assert registry.inspect(book[1]) == []
    assert run_ledger(ledger_monitor) == receipt


def test_ledger_valuation_uses_same_batch_closing_quotes(ledger_monitor, monkeypatch):
    book, *_ = ledger_monitor
    observe(book, total='11200')
    close = NOW.replace(hour=15)

    def account_at(stamp, request_id):
        def collect(inputs, action, database):
            inputs.now = close + timedelta(hours=1)
            inputs.quote_day = close.date()
            inputs.quotes = {'600001': domain.PriceQuote(price='120', quote_date=stamp.date().isoformat(),
                                                          quote_time=stamp.time().isoformat(), source='sina')}
            return inputs

        monkeypatch.setattr(service, '_collect', collect)
        return run_ledger(ledger_monitor, request_id)['result']['account']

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

    def collect(inputs, action, database):
        inputs.now, inputs.quote_day = NOW, NOW.date()
        inputs.quotes = {'600001': None}
        prior = market.holding_quote('600001', None, NOW, halted_today=True)
        inputs.valuation_quotes = {'600001': domain.PriceQuote.model_validate(prior, from_attributes=True)}
        return inputs

    monkeypatch.setattr(service, '_collect', collect)
    receipt = run_ledger(ledger_monitor)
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
    stale_sina = SinaPriceQuote(9.8, '2026-11-10', '15:00:00', 'sina', suspended=True)
    assert market.holding_quote('600001', stale_sina, NOW, halted_today=True).price == 10
    assert market.holding_quote('600001', None, NOW, halted_today=True, corporate_actions=[date(2026, 11, 11)]) is None
    same_day = market.holding_quote('600001', None, NOW, quote_day='2026-11-10')
    assert same_day.price == 10 and same_day.suspended is None

    after_close = NOW.replace(hour=15, minute=30)
    today_frame = pd.DataFrame({'date': ['2026-11-11'], 'close': [11.0]})
    today_bar = MarketDataResult(today_frame, 'ok', 'tushare.daily', after_close.isoformat(), source_as_of='2026-11-11')
    monkeypatch.setattr(market, 'market_data_provider', lambda: Bars(today_bar))
    preclose_tick = SinaPriceQuote(10.5, '2026-11-11', '14:59:58', 'sina', suspended=False)
    assert market.holding_quote('600001', preclose_tick, after_close, allow_fallback=False) is None
    assert market.holding_quote('600001', preclose_tick, after_close).price == 11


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

    assert account_view.current_monitor(conn)['id'] == mon1['id']
    assert overview.current_attention(conn, mon1) is not None

    for idx, non_monitor in enumerate((brief, hcheck, sized)):
        with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
            service.position_size(conn, principal, path, f'bad-parent-{idx}', active['id'],
                                  monitor_evaluation_id=non_monitor['id'],
                                  proposal=dict(code='600002', price=10, framework='A'))
        with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
            service.portfolio_scenario(conn, principal, path, f'bad-scen-{idx}', active['id'],
                                       monitor_evaluation_id=non_monitor['id'],
                                       proposal=dict(sales={'600001': 50}, fees='5'))

    observe(book)
    assert account_view.current_monitor(conn) is None
    assert overview.current_attention(conn, mon1) is None
    mon2 = service.evaluate_monitor(conn, principal, path, 'mon-2', active['id'])
    assert account_view.current_monitor(conn)['id'] == mon2['id']
    with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
        service.position_size(conn, principal, path, 'stale-parent-after-obs', active['id'],
                              monitor_evaluation_id=mon1['id'], proposal=dict(code='600002', price=10, framework='A'))

    act2 = registry.activate(conn, active['identity'], expected_id=active['id'],
                             request_id='reactivate', reason='same-identity')
    assert account_view.current_monitor(conn) is None
    assert overview.current_attention(conn, mon2) is None
    with pytest.raises(registry.PolicyError, match='请先取得当前账本与生效政策的监控回执'):
        service.portfolio_scenario(conn, principal, path, 'stale-after-reactivate', act2['id'],
                                   monitor_evaluation_id=mon2['id'], proposal=dict(sales={'600001': 50}, fees='5'))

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


def test_expired_policy_invalidates_monitor_across_reads_derived_library_pool_and_freeze(ledger_monitor, monkeypatch):
    book, _, active, _ = ledger_monitor
    path, conn, principal, _, _ = book
    now = NOW.replace(hour=16)
    clock = [now.isoformat()]
    monkeypatch.setattr(db, 'now', lambda: clock[0])

    # Minimal frozen batch so load_eligible_pool exercises the unified active_untradable_boards check.
    conn.execute(
        "INSERT INTO batches(status, created_at, as_of, rule, universe, groups) VALUES ('done', ?, '2026-11-11', '{}', ?, ?)",
        (now.isoformat(), json.dumps({'rows': []}), json.dumps({'Q20': []})),
    )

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
    assert overview.portfolio_overview(conn)['attention'] is not None
    assert overview.company_overview(conn, '600001')['policy']['current'] is True
    assert overview.holdings_snapshot(conn, '600001', frozen_at=clock[0])['monitor']['evaluation_id'] == mon['id']

    # Advance clock past effective_to without modifying ledger or policy activations.
    clock[0] = (now + timedelta(hours=2)).isoformat()
    assert account_view.active_activation(conn) is None
    assert account_view.current_monitor(conn) is None
    assert overview.current_attention(conn, mon) is None
    assert overview.portfolio_overview(conn)['attention'] is None
    assert overview.company_overview(conn, '600001')['policy']['current'] is False
    assert overview.holdings_snapshot(conn, '600001', frozen_at=clock[0])['monitor'] is None

    lib = candidates.library(conn)
    assert any('板块权限未核实' in gap and '不在生效期' in gap for gap in lib['gaps'])
    assert all(row['ready'] is False for row in lib['rows'])
    with pytest.raises(research_queries.RequestError, match='不在生效期'):
        event_discovery.load_eligible_pool(conn)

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
        quotes = {c: SinaPriceQuote(10.0, '2026-11-11', '15:00:00', 'fixture') for c in codes}
        return quotes, None

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', expire_during_quotes)
    with pytest.raises(registry.PolicyError, match='不在生效期'):
        capital_snapshot.freeze(conn)
