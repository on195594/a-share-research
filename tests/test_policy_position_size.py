"""Derived-receipt transport tests; account fixtures do not constitute financial evidence."""
from copy import deepcopy
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest

from a_share_research import api_keys, gate
from a_share_research.policy import registry, service
from policy.helpers import stock
from support.mcp import ORIGIN, tool_data, tool_error

PROPOSAL = dict(code='600900', price=29.5, framework='A')


@pytest.fixture
def parent(policy_setup):
    setup = policy_setup
    path, conn, principals, _, active, _, _ = setup
    return service.evaluate_monitor(conn, principals['assistant'], path, 'parent-monitor', active['id'])


def run(setup, parent, request='derived', **kwargs):
    path, conn, principals, _, active, _, _ = setup
    return service.position_size(conn, principals[kwargs.pop('role', 'assistant')], path, request,
                               kwargs.pop('expected', active['id']), kwargs.pop('reference', parent['id']),
                               kwargs.pop('proposal', PROPOSAL))


def test_saved_reference_no_network_and_idempotence(policy_setup, parent, monkeypatch):
    setup = policy_setup
    monkeypatch.setattr(service, '_bounded_collect', lambda *a, **k: pytest.fail('sizing cannot acquire inputs'))
    monkeypatch.setattr(service, '_collect', lambda *a, **k: pytest.fail('sizing cannot acquire inputs'))
    path, conn, principals, manifest, active, _, _ = setup
    saved = run(setup, parent)
    assert saved['mode'] == 'derived_position_size'
    assert saved['input']['monitor_evaluation'] == dict(id=parent['id'], input_hash=gate.digest(parent['input']),
                                                       result_hash=gate.digest(parent['result']))
    assert 'snapshot' not in saved['input']
    assert saved['input']['proposal'] == service.PositionProposal.model_validate(PROPOSAL).model_dump(mode='json')
    assert 'input_hash' not in saved and 'result_hash' not in saved
    assert saved['result']['status'] == 'ready'
    assert saved['result']['sizing']['max_shares'] == 0
    assert run(setup, parent) == saved
    assert registry.evaluation(conn, principals['assistant'], saved['id']) == saved
    assert registry.inspect(conn) == []
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 2
    for changed in (dict(proposal=PROPOSAL | {'price': 30.}), dict(reference=parent['id']+1), dict(expected=active['id']+1)):
        with pytest.raises(registry.PolicyError, match='不同'):
            run(setup, parent, **changed)


def test_ready_using_captured_snapshot_transport_injection(policy_setup):
    path, conn, principals, _, active, bundle, _ = policy_setup
    bundle.cycles = [stock('600000', shares=100, price=10, now=bundle.now)]
    bundle.ledger_cash = Decimal(99000)
    bundle.quotes = {'600000': service.domain.PriceQuote(price=10, previous_close=10, industry_change_pct=0,
                      quote_date=bundle.quote_day.isoformat(), quote_time='15:00:00', source='fixture')}
    parent = service.evaluate_monitor(conn, principals['assistant'], path, 'captured-transport', active['id'])
    saved = run(policy_setup, parent)
    assert saved['result']['status'] == 'ready'
    assert saved['result']['sizing']['max_shares'] == 300
    assert registry.inspect(conn) == []


@pytest.mark.parametrize('field', ['input', 'result'])
def test_corrupt_parent_payload_prevents_derive_and_breaks_existing_reference(policy_setup, parent, field):
    setup = policy_setup
    _, conn, principals, _, _, _, _ = setup
    saved = run(setup, parent)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute(f'UPDATE policy_evaluations SET {field}=? WHERE id=?', ('{"tampered":true}', parent['id']))
    with pytest.raises(registry.PolicyError):
        run(setup, parent, 'corrupt-parent')
    with pytest.raises(registry.PolicyError):
        registry.evaluation(conn, principals['assistant'], saved['id'])
    assert registry.inspect(conn)
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 2


def test_mcp_validates_position_size_arguments(policy_setup, parent, mcp_app):
    path, conn, _, _, active, _, _ = policy_setup
    token = api_keys.create(conn, 'position_size-http')
    args = dict(request_id='sizing-http', expected_activation_id=active['id'], monitor_evaluation_id=parent['id'], proposal=PROPOSAL)
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        name = 'policy_position_size'
        assert tool_error(client, token, name, args | {'proposal': PROPOSAL | {'price': 0}})['code'] == 'invalid_arguments'
        tool_data(client, token, name, args)


def test_concurrent_writer_cannot_change_source_during_sizing(policy_setup, parent, monkeypatch):
    import sqlite3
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
    assert run(policy_setup, parent)['result']['status'] == 'ready'
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0] == 2


def test_missing_derived_parent_hash_is_a_readable_integrity_failure(policy_setup, parent):
    setup = policy_setup
    _, conn, principals, _, _, _, _ = setup
    saved = run(setup, parent)
    broken = deepcopy(saved['input'])
    del broken['monitor_evaluation']['result_hash']
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute('UPDATE policy_evaluations SET input=? WHERE id=?',
                 (gate.canonical(broken), saved['id']))
    with pytest.raises(registry.PolicyError, match='派生评估'):
        registry.evaluation(conn, principals['assistant'], saved['id'])
    assert registry.inspect(conn)
