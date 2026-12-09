"""Host read-only verification of active policy and bound account scope during releases."""
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import sqlite3

import pytest

from a_share_research import db, deploy, gate
from a_share_research.policy import identity, registry
from a_share_research.policy.v0 import risk_budget


def test_verify_active_policy_accepts_v4_archived_v3_and_pre_v19_databases(local_policy, tmp_path):
    local = local_policy()
    verified = deploy.verify_active_policy(local.database)
    assert verified == local.summary
    assert verified['schema_version'] == 4 and local.count() == 1

    # Archived v3 manifest on an upgraded or pre-migration database remains publishable.
    params = risk_budget.policy()
    guides = {'a-stock-monitor/SKILL.md': '# Guide\n'}
    gh = {identity.GUIDE + k: hashlib.sha256(v.encode('utf-8')).hexdigest() for k, v in guides.items()}
    rules = identity._rules(hashlib.sha256(b'# Rules\n').hexdigest(), gh)
    v3 = {
        'schema_version': 3, 'policy': 'v0', 'parameters': params,
        'rules_hash': gate.digest(rules), 'guide_version': gate.digest(gh),
        'files': {'rules': rules, 'guides': gh}, 'guides': guides,
    }
    v3['identity'] = 'policy:' + gate.digest(v3)
    with closing(sqlite3.connect(local.database, isolation_level=None)) as conn:
        conn.execute('INSERT INTO policy_versions VALUES (?,?,?,?,?)',
                     (v3['identity'], 'v0', db.now(), 0, gate.canonical(v3)))
        act = registry.activate(conn, v3['identity'], expected_id=local.activation['id'],
                                request_id='archived-v3', reason='v3 compatibility check')
        conn.commit()
    assert deploy.verify_active_policy(local.database) == dict(
        activation_id=act['id'], identity=v3['identity'], schema_version=3, policy='v0',
    )

    # Pre-v19 database without policy tables returns None cleanly.
    pre_v19 = tmp_path / 'pre_v19.db'
    with closing(sqlite3.connect(pre_v19)) as conn:
        conn.execute('CREATE TABLE runs (id INTEGER PRIMARY KEY)')
        conn.commit()
    assert deploy.verify_active_policy(pre_v19) is None

    # Partial table structure or missing database file fails closed.
    with pytest.raises(RuntimeError, match='数据库不存在'):
        deploy.verify_active_policy(tmp_path / 'missing.db')
    partial_db = tmp_path / 'partial.db'
    with closing(sqlite3.connect(partial_db)) as conn:
        conn.execute('CREATE TABLE policy_versions (identity TEXT PRIMARY KEY)')
        conn.commit()
    with pytest.raises(RuntimeError, match='政策表结构不完整'):
        deploy.verify_active_policy(partial_db)


def test_verify_active_policy_rejects_inactive_uninstalled_or_corrupt_records(local_policy):
    local = local_policy()

    # Tampered stored manifest fails closed.
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute('DROP TRIGGER policy_versions_no_update')
        broken = dict(local.manifest)
        broken['parameters'] = dict(local.manifest['parameters'], max_position_risk_pct=99.0)
        conn.execute('UPDATE policy_versions SET manifest=? WHERE identity=?',
                     (gate.canonical(broken), local.manifest['identity']))
        conn.commit()
    with pytest.raises(RuntimeError, match='不可发布|校验失败'):
        deploy.verify_active_policy(local.database)

    # Restore valid manifest, then point to unregistered legacy identity.
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute('UPDATE policy_versions SET manifest=? WHERE identity=?',
                     (gate.canonical(local.manifest), local.manifest['identity']))
        conn.execute('INSERT INTO policy_activations(policy,activated_at,activated_by,identity) VALUES (?,?,?,?)',
                     ('v0', db.now(), 'legacy', 'policy:unregistered'))
        conn.commit()
    with pytest.raises(RuntimeError, match='unregistered'):
        deploy.verify_active_policy(local.database)

    # Uninstalled schema_version=2 manifest fails closed.
    with closing(sqlite3.connect(local.database)) as conn:
        v2 = dict(schema_version=2, policy='v0', parameters=local.manifest['parameters'], identity='policy:v2')
        conn.execute('INSERT INTO policy_versions VALUES (?,?,?,?,?)',
                     ('policy:v2', 'v0', db.now(), 0, gate.canonical(v2)))
        conn.execute('INSERT INTO policy_activations(policy,activated_at,activated_by,identity,request_id,expected_id,reason) '
                     'VALUES (?,?,?,?,?,?,?)',
                     ('v0', db.now(), 'local:test', 'policy:v2', 'v2-ptr', 2, 'legacy schema'))
        conn.commit()
    with pytest.raises(RuntimeError, match='implementation_changed'):
        deploy.verify_active_policy(local.database)

    # Empty activations table fails closed.
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute('DROP TRIGGER policy_activations_no_delete')
        conn.execute('DELETE FROM policy_activations')
        conn.commit()
    with pytest.raises(RuntimeError, match='inactive'):
        deploy.verify_active_policy(local.database)


def test_real_expiry_and_account_scope_reject_without_altering_parameters(local_policy):
    now = datetime.now(db.SHANGHAI)
    params = risk_budget.policy() | dict(
        source='policy_file', account_scope='isolated-account', currency='CNY',
        effective_from=(now - timedelta(days=1)).isoformat(),
        effective_to=(now + timedelta(hours=1)).isoformat(),
        confirmed_at=(now - timedelta(hours=2)).isoformat(),
        confirmation_ref='isolated-owner-confirmation',
    )
    local = local_policy(parameters=params)
    assert deploy.verify_active_policy(local.database, now=now) == local.summary

    with pytest.raises(RuntimeError, match='expired'):
        deploy.verify_active_policy(local.database, now=now + timedelta(hours=2))
    with pytest.raises(RuntimeError, match='not_effective'):
        deploy.verify_active_policy(local.database, now=now - timedelta(days=2))

    # Bound ledger with mismatched account_scope or missing book fails closed.
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute('INSERT INTO account_books VALUES (?,?,?,?,?,?,?,?)',
                     ('acc', 0, db.now(), db.now(), 'ev', '0', '{}', '{}'))
        binding = dict(schema_version=1, account_id='acc', account_scope='other-account', mirror_watermark={})
        conn.execute("UPDATE account_source SET mode='ledger', watermark=?", (gate.canonical(binding),))
        conn.commit()
    with pytest.raises(RuntimeError, match='scope_mismatch'):
        deploy.verify_active_policy(local.database, now=now)

    # Matching scope passes without mutating activations.
    with closing(sqlite3.connect(local.database)) as conn:
        binding['account_scope'] = 'isolated-account'
        conn.execute("UPDATE account_source SET watermark=?", (gate.canonical(binding),))
        conn.commit()
    assert deploy.verify_active_policy(local.database, now=now) == local.summary
    assert local.count() == 1


def test_host_flock_serializes_releases(tmp_path, monkeypatch):
    (tmp_path / '.git').mkdir()
    monkeypatch.setattr(deploy, 'ROOT', tmp_path)
    with deploy.release_lock():
        with pytest.raises(RuntimeError, match='正在运行'):
            deploy.deploy('not-even-inspected', tmp_path / 'release')
    with deploy.release_lock():
        pass
