"""Policy persistence/authorization contracts; empty account inputs are structural fixtures."""
import json
import shutil
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, db, gate
from a_share_research.policy import identity, registry
from a_share_research.policy.v0 import risk_budget
from support.mcp import ORIGIN, list_tools, protocol_error, rpc, tool_data


@pytest.fixture
def setup(tmp_path):
    path = tmp_path/'app.db'
    conn = db.migrate_database(path)
    tokens = {role:api_keys.create(conn,role,role=role) for role in ('owner','assistant')}
    principals = {role:api_keys.authenticate(conn,token) for role,token in tokens.items()}
    parameters = risk_budget.policy()
    manifest = registry.register(conn,parameters)
    yield path,conn,tokens,principals,manifest
    conn.close()


def activate(setup, **overrides):
    _,conn,_,_,manifest = setup
    args = dict(expected_id=0,request_id='first',reason='explicit test activation') | overrides
    return registry.activate(conn,manifest['identity'],**args)


def test_register_is_immutable_idempotent_and_does_not_activate(setup):
    _,conn,_,principals,manifest = setup
    assert registry.register(conn,manifest['parameters']) == manifest
    assert registry.current(conn,principals['assistant']) == dict(activation=None,manifest=None,installed=False)
    assert conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0] == 1
    for sql in ('UPDATE policy_versions SET policy="v1"','DELETE FROM policy_versions'):
        with pytest.raises(sqlite3.IntegrityError,match='append-only'):
            conn.execute(sql)


def test_local_activation_compare_swap_and_historical_retry(setup):
    _,conn,_,principals,manifest = setup
    first = activate(setup)
    assert first['activated_by'] == 'local:deploy'
    second = activate(setup,expected_id=first['id'],activated_by='local:test')
    assert second['activated_by'] == 'local:test'
    assert second['id'] > first['id']
    assert activate(setup) == first  # Replay must not move the pointer back.
    assert registry.current(conn,principals['assistant'])['activation'] == second
    with pytest.raises(registry.PolicyError,match='已变化'):
        activate(setup,request_id='stale')
    with pytest.raises(registry.PolicyError,match='不同政策切换'):
        activate(setup,reason='changed request')
    assert registry.inspect(conn) == []
    assert 'guides' not in registry.current(conn,principals['assistant'])['manifest']


def test_guide_comes_from_active_snapshot_and_never_opens_arbitrary_path(setup):
    _,conn,_,principals,manifest = setup
    with pytest.raises(registry.PolicyError,match='尚未启用'):
        registry.guide(conn,principals['assistant'],None)
    activate(setup)
    result = registry.guide(conn,principals['assistant'],None)
    name = result['paths'][0]
    assert registry.guide(conn,principals['assistant'],name)['content'] == manifest['guides'][name]
    with pytest.raises(registry.PolicyError):
        registry.guide(conn,principals['assistant'],'../../../../.env')


def test_rule_change_blocks_new_activation_but_keeps_saved_guide(setup, tmp_path, monkeypatch):
    _,conn,_,principals,manifest = setup
    activate(setup)
    shutil.copytree(identity.ROOT / identity.GUIDE, tmp_path / identity.GUIDE)
    (tmp_path / identity.RULES).write_bytes((identity.ROOT / identity.RULES).read_bytes() + b'\n')
    monkeypatch.setattr(identity, 'ROOT', tmp_path)
    assert registry.current(conn,principals['assistant'])['installed'] is False
    assert registry.guide(conn,principals['assistant'],None)['identity'] == manifest['identity']
    with pytest.raises(registry.PolicyError,match='不一致'):
        activate(setup,expected_id=1,request_id='drift')
    assert registry.inspect(conn)==[]


def test_revoked_grant_cannot_read_policy(setup):
    _,conn,_,principals,_ = setup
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
    parameters = risk_budget.policy()
    file = tmp_path / 'parameters.json'
    file.touch(mode=0o600)
    file.write_text(json.dumps(parameters))

    def command(*args):
        monkeypatch.setattr(sys, 'argv', ['policy', *args])
        registry.main()
        return json.loads(capsys.readouterr().out)

    assert command('current') == dict(activation=None, manifest=None, installed=False)
    registered = command('register', '--parameters', str(file))
    receipt = command('activate', registered['identity'], '--expected-id', '0', '--request-id', 'local-first',
                      '--reason', 'CLI regression')
    assert receipt['activated_by'] == 'local:deploy'
    assert conn.execute('SELECT created_by FROM policy_versions').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM api_keys').fetchone()[0] == 0
    manifest = identity.build(parameters)
    assert command('current') == dict(activation=receipt, installed=True,
                                      manifest={k:v for k,v in manifest.items() if k not in ('files','guides')})
    conn.close()


def test_mcp_reads_policy_but_cannot_register_or_activate_it(setup, mcp_app):
    path,_,tokens,_,_ = setup
    activate(setup)
    with TestClient(mcp_app(path),base_url=ORIGIN) as client:
        assert rpc(client,tokens['owner'],'tools/list').status_code==401
        token = tokens['assistant']
        names = set(list_tools(client, token))
        assert 'policy_activate' not in names and 'policy_register' not in names
        assert tool_data(client, token, 'policy_current')['data']['installed'] is True
        for name in ('policy_register', 'policy_activate'):
            assert protocol_error(client, token, name)['code'] == -32602


def test_migration_preserves_legacy_pointer_and_is_reentrant(tmp_path):
    path=tmp_path/'old.db'
    conn=db.migrate_database(path)
    conn.execute('DROP TABLE policy_activations')
    conn.execute('CREATE TABLE policy_activations (id INTEGER PRIMARY KEY AUTOINCREMENT, policy TEXT NOT NULL,'
                 ' activated_at TEXT NOT NULL, activated_by TEXT NOT NULL, identity TEXT NOT NULL)')
    conn.execute('INSERT INTO policy_activations(policy,activated_at,activated_by,identity) VALUES (?,?,?,?)',
                 ('v0','legacy-time','legacy-owner','legacy-profile-only'))
    before=tuple(conn.execute('SELECT * FROM policy_activations').fetchone())
    db._migrate_v19(conn)
    assert tuple(conn.execute('SELECT * FROM policy_activations').fetchone())==before+(None,None,None)
    db._migrate_v19(conn)
    assert tuple(conn.execute('SELECT * FROM policy_activations').fetchone())==before+(None,None,None)
    owner=api_keys.authenticate(conn,api_keys.create(conn,'owner',role='owner'))
    with pytest.raises(registry.PolicyError,match='未登记'):
        registry.current(conn,owner)
    assert registry.inspect(conn)==[]
    assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
    conn.close()


def test_inspection_detects_corrupt_active_manifest(setup):
    _,conn,_,_,manifest=setup
    activate(setup)
    conn.execute('DROP TRIGGER policy_versions_no_update')
    manifest['parameters']['max_position_risk_pct']=99
    conn.execute('UPDATE policy_versions SET manifest=?',(gate.canonical(manifest),))
    assert registry.inspect(conn)


def test_unapplied_parameters_can_be_archived_but_not_activated(setup):
    _,conn,_,_,_=setup
    marker='not_applied_account_scope_required'
    params=dict(policy_id='unconfirmed-scope',source=marker,status=marker,max_position_risk_pct=None,
                max_portfolio_risk_pct=None,field_sources=dict(max_position_risk_pct=marker,max_portfolio_risk_pct=marker))
    manifest=registry.register(conn,params)
    with pytest.raises(registry.PolicyError,match='不能启用'):
        registry.activate(conn,manifest['identity'],expected_id=0,request_id='unapplied',reason='test')


def test_concurrent_local_switches_allow_only_one_expected_pointer(setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    path,conn,_,_,manifest=setup
    barrier=Barrier(2)
    def switch(request_id):
        other=sqlite3.connect(path,isolation_level=None,timeout=5)
        other.execute('PRAGMA foreign_keys=ON')
        try:
            barrier.wait(timeout=5)
            try:
                return registry.activate(other,manifest['identity'],expected_id=0,
                                         request_id=request_id,reason='concurrent structural test')['id']
            except registry.PolicyError as exc:
                assert exc.status==409
                return None
        finally: other.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(switch,('first-owner-choice','competing-owner-choice')))
    assert sum(value is not None for value in results)==1
    assert conn.execute('SELECT COUNT(*) FROM policy_activations').fetchone()[0]==1


def test_activation_checks_current_parameter_validity(setup,monkeypatch):
    _,conn,_,_,_=setup
    monkeypatch.setattr(db,'now',lambda:'2026-11-11T12:00:00+08:00')
    # Explicit parameter-only structural variant; no trade/market evidence is invented.
    parameters=dict(policy_id='expired-structural',source='policy_file',account_scope='fixture',currency='CNY',
                    effective_from='2026-01-01T00:00:00+08:00',effective_to='2026-02-01T00:00:00+08:00',
                    confirmed_at='2026-01-01T00:00:00+08:00',confirmation_ref='structural-only',
                    max_position_risk_pct=2.,max_portfolio_risk_pct=8.,
                    field_sources=dict(max_position_risk_pct='policy_file',max_portfolio_risk_pct='policy_file'))
    manifest=registry.register(conn,parameters)
    with pytest.raises(registry.PolicyError,match='到期'):
        registry.activate(conn,manifest['identity'],expected_id=0,request_id='expired',reason='test')
    assert conn.execute('SELECT COUNT(*) FROM policy_activations').fetchone()[0]==0


def test_adjust_idempotency_cas_decision_fields_and_boards(tmp_path, monkeypatch):
    from support.policy import scoped_parameters
    conn = db.migrate_database(tmp_path / 'adjust.db')
    try:
        clock = ['2026-12-01T10:00:00+08:00']
        monkeypatch.setattr(db, 'now', lambda: clock[0])
        initial = scoped_parameters(drawdown_halt_amount=15000, slippage_bps=10, untradable_boards=['BSE', 'STAR'])
        initial['field_sources'] |= dict(drawdown_halt_amount='policy_file', slippage_bps='policy_file',
                                         untradable_boards='policy_file')
        m1 = registry.register(conn, initial)
        a1 = registry.activate(conn, m1['identity'], expected_id=0, request_id='init', reason='fixture')

        # Reordering untradable_boards is a no-op; invalid edits leave the active policy intact.
        same, diff = registry.adjust(conn, {'untradable_boards': ['STAR', 'BSE']}, expected_id=a1['id'], request_id='noop')
        assert same == a1 and diff == []
        for field in ('max_position_risk_pct', 'max_portfolio_risk_pct', 'drawdown_halt_amount', 'slippage_bps'):
            with pytest.raises(registry.PolicyError, match='须填写') as exc:
                registry.adjust(conn, {field: None}, expected_id=a1['id'], request_id='bad')
            assert exc.value.status == 422
        with pytest.raises(registry.PolicyError, match='untradable_boards') as exc:
            registry.adjust(conn, {'untradable_boards': ['STARR']}, expected_id=a1['id'], request_id='bad')
        assert exc.value.status == 422
        assert conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0] == 1

        # Request A: 2% -> 3%; Request B: 3% -> 4%.
        clock[0] = '2026-12-01T10:05:00+08:00'
        a2, diff_a = registry.adjust(conn, {'max_position_risk_pct': 3}, expected_id=a1['id'], request_id='req-a')
        clock[0] = '2026-12-01T10:10:00+08:00'
        a3, _ = registry.adjust(conn, {'max_position_risk_pct': 4}, expected_id=a2['id'], request_id='req-b')
        versions = conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0]
        assert (a2['id'], a3['id'], versions) == (2, 3, 3)

        # A resubmitted form returns the activation its request_id already made.
        replayed, _ = registry.adjust(conn, {'max_position_risk_pct': 3}, expected_id=a1['id'], request_id='req-a')
        assert replayed == a2 and registry._current(conn) == a3

        # A stale form is rejected before anything is registered.
        with pytest.raises(registry.PolicyError, match='已变化') as exc:
            registry.adjust(conn, {'max_position_risk_pct': 5}, expected_id=a1['id'], request_id='req-stale')
        assert exc.value.status == 409
        assert conn.execute('SELECT COUNT(*) FROM policy_versions').fetchone()[0] == versions
    finally:
        conn.close()
