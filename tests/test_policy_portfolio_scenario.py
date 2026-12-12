"""Derived scenario transport contracts; fixture scenarios are NOT financial evidence."""
from copy import deepcopy
from decimal import Decimal
import sqlite3

from fastapi.testclient import TestClient
import pytest

from a_share_research import api_keys
from a_share_research.policy import registry, service
from a_share_research.policy.portfolio_scenario import compare
from policy.helpers import stock
from support.mcp import ORIGIN, tool_data, tool_error
from a_share_research import gate

PROPOSAL = dict(sales={'600000': 100}, fees=5.0)


@pytest.fixture
def parent(policy_setup):
    setup = policy_setup
    path, conn, principals, _, active, _, _ = setup
    return service.evaluate_monitor(conn, principals['assistant'], path, 'scenario-parent', active['id'])


def run(setup, parent, request='scenario', **kwargs):
    path, conn, principals, _, active, _, _ = setup
    return service.portfolio_scenario(conn, principals['assistant'], path, request,
                                  kwargs.pop('expected', active['id']), kwargs.pop('reference', parent['id']),
                                  kwargs.pop('proposal', PROPOSAL))


def account_rows(conn):
    return {row[0]: [tuple(item) for item in conn.execute('SELECT * FROM "' + row[0] + '"')]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'account_%'")}


def test_unavailable_reference_hashes_idempotence_no_capture_or_account_write(policy_setup, parent, monkeypatch):
    setup = policy_setup
    monkeypatch.setattr(service, '_bounded_collect', lambda *a, **k: pytest.fail('scenario cannot capture inputs'))
    monkeypatch.setattr(service, '_collect', lambda *a, **k: pytest.fail('scenario cannot capture inputs'))
    _, conn, principals, _, active, _, _ = setup
    before = account_rows(conn)
    original = deepcopy(parent)
    saved = run(setup, parent)
    assert saved['mode'] == 'derived_portfolio_scenario'
    assert saved['input']['monitor_evaluation'] == dict(id=parent['id'], input_hash=gate.digest(parent['input']),
                                                       result_hash=gate.digest(parent['result']))
    assert 'snapshot' not in saved['input']
    assert saved['input']['proposal'] == service.ScenarioProposal.model_validate(PROPOSAL).model_dump(mode='json')
    assert 'input_hash' not in saved and 'result_hash' not in saved
    assert saved['result']['status'] == 'unavailable'
    assert saved['result']['error'] and saved['result']['scenario'] is None
    assert run(setup, parent) == saved
    assert registry.evaluation(conn, principals['assistant'], saved['id']) == saved
    assert registry.inspect(conn) == []
    assert parent == original and account_rows(conn) == before
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 2
    for changed in (dict(proposal=PROPOSAL | {'fees': 6.0}), dict(reference=parent['id']+1), dict(expected=active['id']+1)):
        with pytest.raises(registry.PolicyError, match='不同'):
            run(setup, parent, **changed)


def test_ready_captured_snapshot_transport_matches_pure_comparison(policy_setup):
    path, conn, principals, _, active, bundle, _ = policy_setup
    bundle.cycles = [stock('600000', shares=100, price=10, now=bundle.now)]
    bundle.ledger_cash = Decimal(99000)
    bundle.quotes = {'600000': service.domain.PriceQuote(price=10, previous_close=10, industry_change_pct=0,
                      quote_date=bundle.quote_day.isoformat(), quote_time='15:00:00', source='fixture')}
    before = account_rows(conn)
    parent = service.evaluate_monitor(conn, principals['assistant'], path, 'captured-scenario', active['id'])
    saved = run(policy_setup, parent)
    assert saved['result']['status'] == 'ready'
    expected = service.ScenarioResult(status='ready', scenario=compare(registry.evaluation(conn, principals['assistant'], parent['id']).snapshot, PROPOSAL['sales'], fees=PROPOSAL['fees']))
    assert saved['result'] == expected.model_dump(mode='json')
    assert account_rows(conn) == before and registry.inspect(conn) == []


def test_cross_operation_request_conflict_and_invalid_parent_kinds(policy_setup, parent):
    setup = policy_setup
    path, conn, principals, _, active, _, _ = setup
    sizing = service.position_size(conn, principals['assistant'], path, 'sizing-request', active['id'], parent['id'],
                                       dict(code='600900', price=29.5, framework='A'))
    with pytest.raises(registry.PolicyError, match='不同'):
        run(setup, parent, 'sizing-request')
    with pytest.raises(registry.PolicyError, match='当前账本'):
        run(setup, sizing, 'derived-parent')
    saved = run(setup, parent)
    with pytest.raises(registry.PolicyError, match='不同'):
        service.position_size(conn, principals['assistant'], path, saved['request_id'], active['id'], parent['id'],
                                  dict(code='600900', price=29.5, framework='A'))


def test_source_and_policy_drift_preserve_saved_retry(policy_setup, parent):
    setup = policy_setup
    _, conn, principals, manifest, active, _, _ = setup
    saved = run(setup, parent)
    conn.execute('UPDATE account_books SET is_bound=0')
    with pytest.raises(registry.PolicyError, match='当前账本'):
        run(setup, parent, 'new-source')
    new = registry.activate(conn, manifest['identity'], expected_id=active['id'],
                            request_id='scenario-reactivate', reason='transport fixture')
    assert run(setup, parent) == saved
    assert registry.evaluation(conn, principals['assistant'], saved['id']) == saved
    with pytest.raises(registry.PolicyError, match='生效政策'):
        run(setup, parent, 'old-activation')
    with pytest.raises(registry.PolicyError, match='当前账本'):
        run(setup, parent, 'new-activation', expected=new['id'])
    assert registry.inspect(conn) == []


def test_sql_failure_rolls_back_without_partial_receipt(policy_setup, parent):
    setup = policy_setup
    conn = setup[1]
    before = account_rows(conn)
    conn.execute("CREATE TRIGGER fail_scenario BEFORE INSERT ON policy_evaluations BEGIN SELECT RAISE(ABORT,'scenario storage fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match='storage fault'): run(setup, parent)
    assert not conn.in_transaction and account_rows(conn) == before
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 1
    conn.execute('DROP TRIGGER fail_scenario')
    assert run(setup, parent)['mode'] == 'derived_portfolio_scenario'


def test_mcp_validates_portfolio_scenario_arguments(policy_setup, parent, mcp_app):
    path, conn, _, _, active, _, _ = policy_setup
    token = api_keys.create(conn, 'portfolio_scenario-http')
    args = dict(request_id='scenario-http', expected_activation_id=active['id'], monitor_evaluation_id=parent['id'], proposal=PROPOSAL)
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        name = 'policy_portfolio_scenario'
        invalid = args | {'proposal': PROPOSAL | {'sales': {'600000': True}}}
        assert tool_error(client, token, name, invalid)['code'] == 'invalid_arguments'
        tool_data(client, token, name, args)
