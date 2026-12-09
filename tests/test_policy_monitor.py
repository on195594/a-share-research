"""Persistence/transport contracts with an explicitly synthetic empty account; no market calls."""
from copy import deepcopy
import sqlite3
import threading

import pytest

from a_share_research import api_keys, db, gate
from a_share_research.policy import monitor, registry
from support.policy import bind_empty_ledger, historical_replay, scoped_parameters


def run(setup, request_id='monitor-once', expected=None):
    path,conn,principals,_,activation,_,_=setup
    return monitor.run(conn,principals['assistant'],path,request_id,activation['id'] if expected is None else expected)


def test_capture_receipt_binds_identity_source_inputs_and_is_idempotent(policy_setup):
    setup = policy_setup
    path,conn,principals,manifest,activation,bundle,captured=setup
    result=run(setup)
    assert result['mode']=='service_monitor_capture'
    assert result['identity']==manifest['identity'] and result['activation_id']==activation['id']
    assert result['input']==bundle
    assert 'input_hash' not in result and 'result_hash' not in result
    context=result['capture_context']
    assert context['source']['mode']=='ledger'
    assert context['source']['watermark']['account_id']=='a'
    assert context['request']=={'action':'policy.monitor','expected_activation_id':activation['id']}
    assert context['capture_finished_at']>=context['capture_started_at']
    assert run(setup)==result
    assert len(captured)==1
    registry.activate(conn,manifest['identity'],expected_id=activation['id'],
                      request_id='next-after-receipt',reason='receipt lookup must precede pointer check')
    assert run(setup)==result and len(captured)==1
    with pytest.raises(registry.PolicyError) as changed: run(setup, 'no-original-receipt')
    assert changed.value.code == 'policy_activation_changed'
    assert len(captured)==1
    assert registry.evaluation(conn,principals['assistant'],result['id'])==result
    assert registry.inspect(conn)==[]


def test_request_id_cannot_cross_replay_and_service_capture(policy_setup):
    setup = policy_setup
    captured = setup[-1]
    historical_replay(setup, 'replayed')
    with pytest.raises(registry.PolicyError,match='不同评估'):
        run(setup,'replayed')
    assert captured==[]
    run(setup,'captured')
    with pytest.raises(registry.PolicyError,match='不同评估'):
        run(setup,'captured',expected=999)
    assert len(captured)==1


@pytest.mark.parametrize('case',['missing','mirror','bad-binding','wrong-pointer','unauthorized'])
def test_invalid_source_or_access_fails_before_collection(policy_setup,case):
    setup = policy_setup
    path,conn,principals,_,_,_,captured=setup
    if case=='missing': conn.execute('DELETE FROM account_source')
    if case=='mirror': conn.execute("UPDATE account_source SET mode='mirror'")
    if case=='bad-binding': conn.execute("UPDATE account_source SET watermark='{}'")
    if case=='unauthorized': assert api_keys.revoke(conn, principals['assistant'].key_id)
    with pytest.raises(registry.PolicyError) as error:
        run(setup,expected=999 if case=='wrong-pointer' else None)
    assert error.value.code is None
    assert captured==[]
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0]==0


def test_no_activation_never_collects(policy_setup):
    setup = policy_setup
    _,conn,_,_,_,_,captured=setup
    conn.execute('DROP TRIGGER policy_activations_no_delete')
    conn.execute('DELETE FROM policy_activations')
    with pytest.raises(registry.PolicyError,match='尚未启用') as error:
        run(setup)
    assert error.value.code is None
    assert captured==[]


@pytest.mark.parametrize('change',['policy','source','revocation','both'])
def test_changes_during_capture_reject_without_receipt(policy_setup,monkeypatch,change):
    setup = policy_setup
    path,conn,principals,manifest,activation,bundle,_=setup
    def capture(*a, **k):
        other=sqlite3.connect(path,isolation_level=None)
        try:
            if change in ('policy', 'both'):
                registry.activate(other,manifest['identity'],expected_id=activation['id'],
                                  request_id='during-capture',reason='concurrent owner choice')
            if change in ('source', 'both'):
                other.execute("UPDATE account_source SET updated_at='2026-11-11T12:00:00+08:00'")
            elif change == 'revocation':
                api_keys.revoke(other, principals['assistant'].key_id)
        finally: other.close()
        return deepcopy(bundle)
    monkeypatch.setattr(monitor,'capture',capture)
    with pytest.raises(registry.PolicyError) as error:
        run(setup)
    assert error.value.status==(403 if change=='revocation' else 409)
    assert error.value.code == ('policy_activation_changed' if change == 'policy' else None)
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0]==0
    assert not conn.in_transaction


def test_collection_failure_and_storage_fault_do_not_save_receipt(policy_setup,monkeypatch):
    setup = policy_setup
    _,conn,_,_,_,bundle,_=setup
    def failed(*a,**k): raise registry.PolicyError('structural timeout',504)
    monkeypatch.setattr(monitor,'capture',failed)
    with pytest.raises(registry.PolicyError): run(setup)
    assert not conn.in_transaction
    monkeypatch.setattr(monitor,'capture',lambda *a,**k:deepcopy(bundle))
    conn.execute("CREATE TRIGGER fail_capture BEFORE INSERT ON policy_evaluations BEGIN SELECT RAISE(ABORT,'injected capture storage fault'); END")
    with pytest.raises(sqlite3.IntegrityError,match='injected capture storage fault'): run(setup)
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0]==0
    assert not conn.in_transaction


def test_bad_collector_input_never_saves(policy_setup,monkeypatch):
    setup = policy_setup
    _,conn,_,_,_,bundle,_=setup
    monkeypatch.setattr(monitor,'capture',lambda *a,**k:bundle|{'risk_policy':scoped_parameters(max_position_risk_pct=3.,max_portfolio_risk_pct=9.)})
    with pytest.raises(registry.PolicyError) as error: run(setup)
    assert error.value.status==422
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0]==0


def test_bad_collector_input_never_echoes_private_values(policy_setup, monkeypatch):
    from a_share_research.policy import derived
    setup = policy_setup
    path, conn, principals, _, activation, bundle, _ = setup
    for malformed in (
        bundle | {'portfolio_value': 'secret-cash-999999'},
        bundle | {'quotes': {'secret-holding-600519': {'price': 'secret-quote'}}},
        bundle | {'secret-extra-key': 'secret-extra-val'},
    ):
        monkeypatch.setattr(monitor, 'capture', lambda *a, m=malformed, **k: m)
        with pytest.raises(registry.PolicyError) as error:
            run(setup)
        assert error.value.status == 422
        assert 'secret-' not in str(error.value)
    monkeypatch.setattr(monitor, 'capture', lambda *a, **k: deepcopy(bundle))
    parent = run(setup, 'parent-for-derived-no-echo')
    def broken_eval(*a, **k):
        raise ValueError('secret-eval-detail')
    with pytest.raises(registry.PolicyError) as derived_error:
        derived.run(conn, principals['assistant'], path, 'derived-no-echo', activation['id'], parent['id'],
                    {'code': '600900', 'price': 29.5, 'framework': 'A', 'cash': None},
                    action='policy.position_size', context_version=6, evaluate=broken_eval)
    assert derived_error.value.status == 422
    assert 'secret-' not in str(derived_error.value)


def test_context_tamper_is_found_in_read_and_inspection(policy_setup):
    setup = policy_setup
    _,conn,principals,_,_,_,_=setup
    result=run(setup)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute("UPDATE policy_evaluations SET capture_context='{}'")
    with pytest.raises(registry.PolicyError,match='损坏'):
        registry.evaluation(conn,principals['assistant'],result['id'])
    assert registry.inspect(conn)


def test_concurrent_same_request_returns_one_committed_receipt(policy_setup,monkeypatch):
    setup = policy_setup
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    path,conn,principals,_,activation,bundle,_=setup
    barrier=Barrier(2)
    def capture(*a,**k):
        barrier.wait(timeout=5)
        return deepcopy(bundle)
    monkeypatch.setattr(monitor,'capture',capture)
    def invoke(_):
        other=sqlite3.connect(path,isolation_level=None,timeout=5)
        other.execute('PRAGMA foreign_keys=ON')
        try: return monitor.run(other,principals['assistant'],path,'concurrent',activation['id'])
        finally: other.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(invoke,range(2)))
    assert results[0]==results[1]
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0]==1
    assert registry.inspect(conn)==[]


def test_v20_and_v31_migrations_preserve_prior_replay_and_rerun(policy_setup):
    setup = policy_setup
    _,conn,principals,manifest,activation,bundle,_=setup
    conn.execute('DROP TABLE policy_evaluations')
    conn.execute('''CREATE TABLE policy_evaluations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        identity TEXT NOT NULL REFERENCES policy_versions(identity),
        activation_id INTEGER REFERENCES policy_activations(id),
        created_at TEXT NOT NULL,
        created_by INTEGER NOT NULL REFERENCES api_keys(id),
        request_id TEXT NOT NULL,
        input_hash TEXT NOT NULL,
        result_hash TEXT NOT NULL,
        input TEXT NOT NULL,
        result TEXT NOT NULL,
        UNIQUE(created_by, request_id)
    )''')
    res = {'replayed': True}
    conn.execute(
        'INSERT INTO policy_evaluations '
        '(identity,activation_id,created_at,created_by,request_id,input_hash,result_hash,input,result) '
        'VALUES (?,?,?,?,?,?,?,?,?)',
        (manifest['identity'], activation['id'], db.now(), principals['assistant'].key_id,
         'before-capture-columns', gate.digest(bundle), gate.digest(res),
         gate.canonical(bundle), gate.canonical(res)),
    )
    before=tuple(conn.execute('SELECT * FROM policy_evaluations').fetchone())
    assert len(before)==10
    db._migrate_v20(conn)
    assert tuple(conn.execute('SELECT * FROM policy_evaluations').fetchone())==before+(None,None)
    db._migrate_v20(conn)
    assert tuple(conn.execute('SELECT * FROM policy_evaluations').fetchone())==before+(None,None)
    assert registry.evaluation(conn,principals['assistant'],before[0])['mode']=='supplied_input_replay'
    db._migrate_v31(conn)
    assert len(conn.execute('PRAGMA table_info(policy_evaluations)').fetchall()) == 9
    assert registry.evaluation(conn,principals['assistant'],before[0])['mode']=='supplied_input_replay'


def test_capture_deadline_returns_504_without_waiting_for_the_collector(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(monitor, 'CAPTURE_TIMEOUT', 0.05)
    try:
        with pytest.raises(registry.PolicyError) as error:
            monitor.bounded_capture('structural', lambda: release.wait(5) and {})
        assert error.value.status == 504
    finally:
        release.set()


@pytest.mark.parametrize('failure', [ValueError, OSError, sqlite3.OperationalError])
def test_collector_failure_never_echoes_details(caplog, failure):
    def collect():
        raise failure('private-provider-detail')
    with pytest.raises(registry.PolicyError) as error:
        monitor.bounded_capture('structural', collect)
    assert error.value.status == 503 and 'private' not in str(error.value)
    assert failure.__name__ in caplog.text and 'private' not in caplog.text


def test_collector_programming_error_is_not_masked():
    def collect():
        raise AssertionError('broken invariant')
    with pytest.raises(AssertionError, match='broken invariant'):
        monitor.bounded_capture('structural', collect)


@pytest.mark.parametrize('bundle', [[], {'x': float('nan')}, {'x': {1, 2}}, {'x': 'y' * (8 * 1024 * 1024)}])
def test_collector_invalid_bundle_never_returns_input(bundle):
    with pytest.raises(registry.PolicyError) as error:
        monitor.bounded_capture('structural', lambda: bundle)
    assert error.value.status == 503


def test_real_capture_with_explicit_empty_account_needs_no_market_request(tmp_path):
    # Structural transport proof only: zero securities means the shipping quote
    # function returns before any network access. It is not financial evidence.
    path=tmp_path/'app.db'
    with db.migrate_database(path) as conn:
        principal=api_keys.authenticate(conn,api_keys.create(conn,'empty-collector'))
        bind_empty_ledger(conn,principal,tmp_path)
        source=monitor._source(conn,tmp_path)
    before=path.read_bytes()
    bundle=monitor.capture(path,scoped_parameters(),source=source)
    assert bundle['local']=={'holdings':[],'closed_count':0}
    assert bundle['quotes']=={} and bundle['industry_result'] is None
    assert bundle['portfolio_value']==10000.0
    assert path.read_bytes()==before


def test_changed_machine_code_survives_tools_mapping_but_no_other_conflict(policy_setup):
    setup = policy_setup
    from a_share_research.tools.registry import Context, ToolError, invoke
    path, conn, principals, manifest, activation, _, _ = setup
    registry.activate(conn, manifest['identity'], expected_id=activation['id'],
                      request_id='new-pointer', reason='test exact machine rejection')
    ctx = Context(conn, path, principals['assistant'])
    with pytest.raises(ToolError) as caught:
        invoke(ctx, 'policy_monitor', dict(request_id='no-receipt', expected_activation_id=activation['id']))
    assert caught.value.status == 409 and caught.value.code == 'policy_activation_changed'
    with pytest.raises(ToolError) as caught:
        invoke(ctx, 'policy_monitor', dict(request_id='unknown-pointer', expected_activation_id=999))
    assert caught.value.code == 'conflict'
