"""Policy identity, registry persistence/authorization, and owner presentation contracts."""
from datetime import datetime
import json
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, db, gate
from a_share_research.policy import identity, presentation, registry
from support.mcp import ORIGIN, list_tools, protocol_error, rpc, tool_data
from support.policy import scoped_parameters


NOW = datetime.fromisoformat('2026-11-11T12:00:00+08:00')


def test_v4_parameter_identity_and_immutability():
    parameters = {'source': 'explicit-identity-test', 'nested': {'values': [1, True, None]}}
    manifest = identity.build(parameters)
    identity.verify(manifest)
    assert manifest['identity'].startswith('policy:')
    assert manifest['schema_version'] == 4
    assert set(manifest) == {'schema_version', 'policy', 'parameters', 'identity'}
    assert identity.installed(manifest) is True
    parameters['nested']['values'].append('later edit')
    assert manifest['parameters']['nested']['values'] == [1, True, None]
    assert identity.build(manifest['parameters']) == manifest


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    tokens = {role: api_keys.create(conn, role, role=role) for role in ('owner', 'assistant')}
    principals = {role: api_keys.authenticate(conn, token) for role, token in tokens.items()}
    parameters = scoped_parameters()
    manifest = registry.register(conn, parameters)
    yield path, conn, tokens, principals, manifest
    conn.close()


def activate(setup, **overrides):
    _, conn, _, _, manifest = setup
    args = dict(expected_id=0, request_id='first', reason='explicit test activation') | overrides
    return registry.activate(conn, manifest['identity'], **args)


def test_register_and_activations_are_append_only(setup):
    _, conn, _, principals, manifest = setup
    assert registry.register(conn, manifest['parameters']) == manifest
    assert registry.current(conn, principals['assistant']) == dict(activation=None, manifest=None, installed=False)
    assert conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0] == 1
    for sql in ('UPDATE policy_versions SET policy="v1"', 'DELETE FROM policy_versions'):
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute(sql)
    activate(setup)
    for sql in ("UPDATE policy_activations SET policy = 'v1'", "DELETE FROM policy_activations"):
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute(sql)


def test_local_activation_compare_swap_and_historical_retry(setup):
    _, conn, _, principals, _ = setup
    first = activate(setup)
    assert first['activated_by'] == 'local:deploy'
    second = activate(setup, expected_id=first['id'], activated_by='local:test')
    assert second['activated_by'] == 'local:test'
    assert second['id'] > first['id']
    assert activate(setup) == first  # Replay must not move the pointer back.
    assert registry.current(conn, principals['assistant'])['activation'] == second
    with pytest.raises(registry.PolicyError, match='已变化'):
        activate(setup, request_id='stale')
    with pytest.raises(registry.PolicyError, match='不同政策切换'):
        activate(setup, reason='changed request')
    assert registry.inspect(conn) == []
    assert 'guides' not in registry.current(conn, principals['assistant'])['manifest']


def test_guide_reads_from_disk_with_code_commit_and_blocks_traversal(setup, tmp_path, monkeypatch):
    _, conn, _, principals, manifest = setup
    with pytest.raises(registry.PolicyError, match='尚未启用'):
        registry.guide(conn, principals['assistant'], None)
    activate(setup)
    monkeypatch.setenv('GIT_COMMIT', 'abc1234')
    result = registry.guide(conn, principals['assistant'], None)
    assert result['identity'] == manifest['identity'] and result['code_commit'] == 'abc1234'
    name = result['paths'][0]
    doc = registry.guide(conn, principals['assistant'], name)
    assert doc['code_commit'] == 'abc1234'
    assert doc['content'] == (registry.ROOT / identity.GUIDE / name).read_text(encoding='utf-8')
    with pytest.raises(registry.PolicyError):
        registry.guide(conn, principals['assistant'], '../../../../.env')


def test_revoked_grant_cannot_read_policy(setup):
    _, conn, _, principals, _ = setup
    principal = principals['assistant']
    activate(setup)
    assert api_keys.revoke(conn, principal.key_id)
    for read, args in ((registry.current, ()), (registry.guide, (None,)), (registry.evaluation, (1,))):
        with pytest.raises(registry.PolicyError) as error:
            read(conn, principal, *args)
        assert error.value.status == 403


def test_local_cli_registers_activates_and_reads_current_without_credentials(tmp_path, monkeypatch, capsys):
    conn = db.migrate_database(tmp_path / 'app.db')
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.delenv('ASHARE_OWNER_TOKEN', raising=False)
    parameters = scoped_parameters()
    file = tmp_path / 'parameters.json'
    file.touch(mode=0o600)
    file.write_text(json.dumps(parameters))

    def command(*args):
        monkeypatch.setattr(sys, 'argv', ['policy', *args])
        registry.main()
        return json.loads(capsys.readouterr().out)

    assert command('current') == dict(activation=None, manifest=None, installed=False)
    manifest = identity.build(parameters)
    registered = command('register', '--parameters', str(file))
    assert registered == dict(identity=manifest['identity'], policy='v0')
    receipt = command('activate', registered['identity'], '--expected-id', '0', '--request-id', 'local-first',
                      '--reason', 'CLI regression')
    assert receipt['activated_by'] == 'local:deploy'
    assert conn.execute('SELECT created_by FROM policy_versions').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM api_keys').fetchone()[0] == 0
    assert command('current') == dict(activation=receipt, installed=True, manifest=manifest)
    conn.close()


def test_mcp_reads_policy_but_cannot_register_or_activate_it(setup, mcp_app):
    path, _, tokens, _, _ = setup
    activate(setup)
    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        assert rpc(client, tokens['owner'], 'tools/list').status_code == 401
        token = tokens['assistant']
        names = set(list_tools(client, token))
        assert 'policy_activate' not in names and 'policy_register' not in names
        assert tool_data(client, token, 'policy_current')['data']['installed'] is True
        for name in ('policy_register', 'policy_activate'):
            assert protocol_error(client, token, name)['code'] == -32602


def test_inspection_detects_corrupt_active_manifest(setup):
    _, conn, _, _, manifest = setup
    activate(setup)
    conn.execute('DROP TRIGGER policy_versions_no_update')
    manifest['parameters']['max_position_risk_pct'] = 99
    conn.execute('UPDATE policy_versions SET manifest=?', (gate.canonical(manifest),))
    assert registry.inspect(conn)


def test_activation_checks_current_parameter_validity(setup, monkeypatch):
    _, conn, _, _, _ = setup
    monkeypatch.setattr(db, 'now', lambda: '2026-11-11T12:00:00+08:00')
    parameters = scoped_parameters(policy_id='expired-structural', account_scope='fixture',
                                   effective_from='2026-01-01T00:00:00+08:00', effective_to='2026-02-01T00:00:00+08:00',
                                   confirmed_at='2026-01-01T00:00:00+08:00', confirmation_ref='structural-only')
    manifest = registry.register(conn, parameters)
    with pytest.raises(registry.PolicyError, match='到期'):
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='expired', reason='test')
    assert conn.execute('SELECT COUNT(*) FROM policy_activations').fetchone()[0] == 0


def test_adjust_idempotency_cas_decision_fields_and_boards(setup, monkeypatch):
    _, conn, _, _, _ = setup
    clock = ['2026-12-01T10:00:00+08:00']
    monkeypatch.setattr(db, 'now', lambda: clock[0])
    initial = scoped_parameters(drawdown_halt_amount=15000, slippage_bps=10, untradable_boards=['BSE', 'STAR'])
    initial['field_sources'] |= dict(drawdown_halt_amount='policy_file', slippage_bps='policy_file',
                                     untradable_boards='policy_file')
    m1 = registry.register(conn, initial)
    a1 = registry.activate(conn, m1['identity'], expected_id=0, request_id='init', reason='fixture')

    same, diff = registry.adjust(conn, {'untradable_boards': ['STAR', 'BSE']}, expected_id=a1['id'], request_id='noop')
    assert same == a1 and diff == []
    for field in ('max_position_risk_pct', 'max_portfolio_risk_pct', 'drawdown_halt_amount', 'slippage_bps'):
        with pytest.raises(registry.PolicyError, match='须填写') as exc:
            registry.adjust(conn, {field: None}, expected_id=a1['id'], request_id='bad')
        assert exc.value.status == 422
    with pytest.raises(registry.PolicyError, match='untradable_boards') as exc:
        registry.adjust(conn, {'untradable_boards': ['STARR']}, expected_id=a1['id'], request_id='bad')
    assert exc.value.status == 422
    assert conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0] == 2  # setup manifest + initial

    clock[0] = '2026-12-01T10:05:00+08:00'
    a2, _ = registry.adjust(conn, {'max_position_risk_pct': 3}, expected_id=a1['id'], request_id='req-a')
    clock[0] = '2026-12-01T10:10:00+08:00'
    a3, _ = registry.adjust(conn, {'max_position_risk_pct': 4}, expected_id=a2['id'], request_id='req-b')
    versions = conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0]
    assert (a2['id'], a3['id'], versions) == (2, 3, 4)

    replayed, _ = registry.adjust(conn, {'max_position_risk_pct': 3}, expected_id=a1['id'], request_id='req-a')
    assert replayed == a2 and registry.read_activation(conn) == a3

    with pytest.raises(registry.PolicyError, match='已变化') as exc:
        registry.adjust(conn, {'max_position_risk_pct': 5}, expected_id=a1['id'], request_id='req-stale')
    assert exc.value.status == 409
    assert conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0] == versions


def test_owner_view_inactive_and_active_presentation(setup):
    path, conn, _, principals, manifest = setup
    writes = conn.total_changes
    inactive = presentation.owner_view(conn, now=NOW)
    assert inactive['status'] == 'inactive' and inactive['manifest'] is None and inactive['activation'] is None
    assert inactive['source']['status'] == 'missing'
    assert conn.total_changes == writes and not conn.in_transaction

    activate(setup)
    writes = conn.total_changes
    result = presentation.owner_view(conn, now=NOW)
    common = registry.current(conn, principals['owner'])
    assert result['status'] == 'active' and result['installed'] is True
    assert result['manifest'] == common['manifest'] and result['activation'] == common['activation']
    assert result['manifest']['identity'] == manifest['identity']
    assert not {'files', 'guides'} & result['manifest'].keys()
    assert result['source']['status'] == 'missing'
    assert conn.total_changes == writes

    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, isolation_level=None) as ro:
        assert presentation.owner_view(ro, now=NOW)['status'] == 'active'
