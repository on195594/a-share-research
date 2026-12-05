"""Holdings-check transport over structural accounts; no live financial evidence."""
from copy import deepcopy
from datetime import datetime

from fastapi.testclient import TestClient
import pytest

from a_share_research import api_keys, gate
from a_share_research.account import analysis, cycle_analysis
from a_share_research.policy import holdings_check, monitor, registry
from support.policy import policy_input_book as ledger_book
from support.policy import scoped_parameters
from support.mcp import ORIGIN, tool_data, tool_error


@pytest.fixture
def configured(policy_setup, monkeypatch):
    setup = policy_setup
    path, conn, _, _, _, bundle, _ = setup
    calls = []
    def capture(label, collect, database, parameters, *, source, verify_evidence):
        assert collect is holdings_check.collect and database == path
        assert source['mode'] == 'ledger' and verify_evidence is False and not conn.in_transaction
        calls.append(deepcopy(parameters))
        return dict(risk_policy=deepcopy(bundle['risk_policy']), now=bundle['now'], holdings=[],
                    defers=[], quotes={}, market_snapshot=None)
    monkeypatch.setattr(monitor, 'bounded_capture', capture)
    return setup, calls


def run(configured, request='holdings-check-once'):
    (path, conn, principals, _, active, _, _), _ = configured
    return holdings_check.run(conn, principals['assistant'], path, request, active['id'])


def account_rows(conn):
    return {row[0]: [tuple(item) for item in conn.execute('SELECT * FROM "' + row[0] + '"')]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'account_%'")}


def test_saved_receipt_hashes_replay_retry_and_no_account_write(configured):
    setup, calls = configured
    path, conn, principals, manifest, active, _, _ = setup
    before = account_rows(conn)
    saved = run(configured)
    assert saved['mode'] == 'service_holdings_check_capture'
    assert saved['capture_context']['schema_version'] == 8
    assert saved['identity'] == manifest['identity'] and saved['activation_id'] == active['id']
    assert saved['input_hash'] == gate.digest(saved['input']) and saved['result_hash'] == gate.digest(saved['result'])
    assert saved['result'] == holdings_check.evaluate(saved['input'], manifest['parameters'])
    assert saved['result']['status'] == 'no_holdings' and saved['result']['exit_code'] == 0
    assert saved['result']['stderr'] == '' and saved['result']['checks'] == []
    assert run(configured) == saved and len(calls) == 1
    assert registry.evaluation(conn, principals['assistant'], saved['id']) == saved
    assert registry.inspect(conn) == [] and account_rows(conn) == before
    with pytest.raises(registry.PolicyError, match='不同'):
        monitor.run(conn, principals['assistant'], path, saved['request_id'], active['id'])


def test_mcp_validates_holdings_check_arguments(configured, mcp_app):
    path, conn, _, _, active, _, _ = configured[0]
    token = api_keys.create(conn, 'holdings_check-http')
    args = dict(request_id='holdings-check-http', expected_activation_id=active['id'])
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        name = 'policy_holdings_check'
        assert tool_error(client, token, name, args | {'expected_activation_id': True})['code'] == 'invalid_arguments'
        tool_data(client, token, name, args)


def test_tampered_holdings_check_action_is_rejected(configured):
    setup, _ = configured
    _, conn, principals, _, _, _, _ = setup
    saved = run(configured)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    context = deepcopy(saved['capture_context'])
    context['request']['action'] = 'policy.monitor'
    conn.execute('UPDATE policy_evaluations SET capture_context=?,capture_context_hash=?',
                 (gate.canonical(context), gate.digest(context)))
    with pytest.raises(registry.PolicyError, match='损坏'):
        registry.evaluation(conn, principals['assistant'], saved['id'])
    assert registry.inspect(conn)


def test_ledger_capture_scopes_open_holdings_and_defers_without_writes(tmp_path, monkeypatch):
    from a_share_research.policy import capture, daily_brief
    from a_share_research.policy.v0 import domain, market_quotes
    for path, conn, principal, directory, sha in ledger_book(tmp_path):
        cycle_analysis.update(conn, principal, 'a', 'legacy:1', analysis.Update(
            expected_version=0, evidence_hashes=[sha], reason='structural alert transport', changes=[
                analysis.AlertOpen(kind='alert_open', level='yellow', category='unverified',
                    reason_code='price_stop2_liquidity_defer', reason='structural pending check',
                    evidence='{}', review_due='2026-11-03')]), directory)
        now = datetime.fromisoformat('2026-11-02T15:35:00+08:00')
        monkeypatch.setattr(domain, 'cst_now', lambda: now)
        monkeypatch.setattr(domain, 'cst_today', lambda: now.date().isoformat())
        quote_calls, market_calls = [], []
        def quotes(codes):
            quote_calls.append(list(codes))
            return {code: None for code in codes}
        monkeypatch.setattr(market_quotes, 'fetch_current_price_quotes', quotes)
        def review(codes, quotes, current):
            market_calls.append((codes, current))
            return quotes, None
        monkeypatch.setattr(market_quotes, 'fetch_stop_review', review)
        monkeypatch.setattr(capture.monitor_research, 'fetch_cards', lambda *a, **kw: pytest.fail('no research capture'))
        monkeypatch.setattr(daily_brief, '_dividend_response', lambda *a: pytest.fail('no dividends capture'))
        source = monitor._source(conn, tmp_path)
        before = list(conn.iterdump())
        value = holdings_check.collect(path, scoped_parameters(), source=source)
        assert len(value['holdings']) == 1 and len(value['holdings'][0]) == 6
        assert value['holdings'][0][1] == '600001'
        assert len(value['defers']) == 1 and len(value['defers'][0]) == 3
        assert value['defers'][0][0] == value['holdings'][0][0]
        assert value['defers'][0][1:] == ['{}', '2026-11-03']
        assert quote_calls == [['600001']] and market_calls == [(['600001'], now)]
        assert set(value['quotes']) == {'600001'} and 'fundamentals' not in value
        result = holdings_check.evaluate(value, scoped_parameters())
        assert result['status'] == 'ready' and result['exit_code'] == 0 and len(result['checks']) == 1
        assert list(conn.iterdump()) == before


def test_actual_empty_child_does_not_request_market_data(policy_setup):
    setup = policy_setup
    path, conn, principals, _, active, _, _ = setup
    before = account_rows(conn)
    saved = holdings_check.run(conn, principals['assistant'], path, 'actual-empty-holdings-check', active['id'])
    assert saved['input']['holdings'] == [] and saved['input']['defers'] == []
    assert saved['input']['quotes'] == {} and 'fundamentals' not in saved['input']
    assert saved['input']['market_snapshot'] is None
    assert saved['result']['status'] == 'no_holdings' and account_rows(conn) == before


def test_empty_collector_skips_all_providers(policy_setup, monkeypatch):
    setup = policy_setup
    from a_share_research.policy import capture, daily_brief
    from a_share_research.policy.v0 import market_quotes
    path, conn, _, manifest, _, _, _ = setup
    def forbidden(*args, **kwargs): pytest.fail('empty holdings must not acquire provider data')
    monkeypatch.setattr(market_quotes, 'fetch_current_price_quotes', forbidden)
    monkeypatch.setattr(market_quotes, 'fetch_stop_review', forbidden)
    monkeypatch.setattr(capture.monitor_research, 'fetch_cards', forbidden)
    monkeypatch.setattr(daily_brief, '_dividend_response', forbidden)
    before = list(conn.iterdump())
    source = monitor._source(conn, path.parent)
    value = holdings_check.collect(path, manifest['parameters'], source=source)
    assert value['holdings'] == [] and value['quotes'] == {} and 'fundamentals' not in value
    assert value['market_snapshot'] is None and list(conn.iterdump()) == before


def test_stop_review_runs_only_for_a_second_stop_break(tmp_path, monkeypatch):
    from a_share_research.policy import capture
    from a_share_research.policy.v0 import domain, market_quotes
    for path, conn, _, _, _ in ledger_book(tmp_path):
        now = datetime.fromisoformat('2026-11-02T10:00:00+08:00')
        monkeypatch.setattr(domain, 'cst_now', lambda: now)
        monkeypatch.setattr(capture.monitor_research, 'fetch_cards', lambda *a, **kw: pytest.fail('no research capture'))
        reviews = []
        monkeypatch.setattr(market_quotes, 'fetch_stop_review',
                            lambda codes, quotes, current: (reviews.append(codes), (quotes, None))[1])
        source = monitor._source(conn, tmp_path)
        for price, quote_date, expected in ((1e6, '2026-11-02', []), (0.01, '2026-10-30', []),
                                            (0.01, '2026-11-02', [['600001']])):
            quote = market_quotes.PriceQuote(price, quote_date, '10:00:00', 'sina')
            monkeypatch.setattr(market_quotes, 'fetch_current_price_quotes', lambda codes: dict.fromkeys(codes, quote))
            reviews.clear()
            holdings_check.collect(path, scoped_parameters(), source=source)
            assert reviews == expected
