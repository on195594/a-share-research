"""Host read-only verification of active policy and bound account scope during releases."""
from contextlib import closing
from datetime import datetime, timedelta
import sqlite3

import pytest

from a_share_research import api_keys, db, deploy, gate
from a_share_research.account import ledger
from support.policy import bind_empty_ledger, scoped_parameters


def test_verify_active_policy_requires_a_ready_baseline_and_v4_identity(local_policy, tmp_path):
    local = local_policy()
    verified = deploy.verify_active_policy(local.database)
    assert verified == local.summary
    assert verified['schema_version'] == 4 and local.count() == 1

    old_db = tmp_path / 'pre_cutover.db'
    with closing(sqlite3.connect(old_db)) as conn:
        conn.execute('PRAGMA user_version=31')
    before = old_db.read_bytes()
    with pytest.raises(RuntimeError, match='cutover_v32'):
        deploy.verify_active_policy(old_db)
    assert old_db.read_bytes() == before

    # Partial table structure or missing database file fails closed.
    with pytest.raises(RuntimeError, match='数据库不存在'):
        deploy.verify_active_policy(tmp_path / 'missing.db')
    partial_db = tmp_path / 'partial.db'
    with closing(sqlite3.connect(partial_db)) as conn:
        conn.execute('CREATE TABLE policy_versions (identity TEXT PRIMARY KEY)')
        conn.commit()
    with pytest.raises(RuntimeError, match='schema'):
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
    params = scoped_parameters(
        source='policy_file', account_scope='real', currency='CNY',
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

    with closing(db.open(local.database)) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'test-ledger-scope'))
        bind_empty_ledger(conn, principal, local.database.parent, account_id='paper-book', account_scope='paper')
    with pytest.raises(RuntimeError, match='作用域'):
        deploy.verify_active_policy(local.database, now=now)
    with closing(db.open(local.database)) as conn:
        ledger.bind_account(conn, 'a', 'real')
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


@pytest.mark.parametrize('previous_version', [32, 33])
def test_pre_migration_release_steps_accept_the_previous_schema(local_policy, tmp_path, previous_version):
    """Releases run the new code's idle, policy and backup checks before migrating the live database."""
    local = local_policy()
    expected = deploy.verify_active_policy(local.database)
    with closing(sqlite3.connect(local.database)) as conn:
        retired_tables = (
            "CREATE TABLE prices ("
            " id INTEGER PRIMARY KEY,"
            " run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),"
            " code TEXT NOT NULL,"
            " name TEXT,"
            " as_of TEXT NOT NULL,"
            " expires TEXT NOT NULL,"
            " body TEXT NOT NULL,"
            " created_at TEXT NOT NULL,"
            " company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL"
            ");"
            "CREATE INDEX prices_by_code ON prices(code, id);"
            "CREATE INDEX prices_by_company_id ON prices(company_key, id);"
            "CREATE TABLE subscriptions ("
            " code TEXT PRIMARY KEY,"
            " origin TEXT NOT NULL DEFAULT 'external',"
            " added_at TEXT NOT NULL,"
            " last_close REAL,"
            " last_close_date TEXT,"
            " company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL"
            ");"
            "INSERT INTO runs(request_id,kind,code,status,created_at,intent,request)"
            " VALUES ('legacy-price','price','603606.SH','done','2026-11-13T15:00:00+08:00','price','{}');"
            "INSERT INTO prices(run_id,code,name,as_of,expires,body,created_at)"
            " VALUES (last_insert_rowid(),'603606.SH','东方电缆','2026-11-13','2026-11-20','{}','2026-11-13T15:00:00+08:00');"
            "INSERT INTO subscriptions(code,added_at) VALUES ('603606.SH','2026-11-13T15:00:00+08:00');"
        )
        v32_revert = (
            "DROP INDEX capital_decision_tasks_by_scope_day; DROP INDEX capital_recommendations_by_scope_day;"
            "ALTER TABLE capital_decision_tasks DROP COLUMN scope;"
            "ALTER TABLE capital_decision_tasks DROP COLUMN close_day;"
            "ALTER TABLE capital_decision_tasks DROP COLUMN ledger_version;"
            "ALTER TABLE capital_recommendations DROP COLUMN close_day;"
            "ALTER TABLE capital_recommendations DROP COLUMN ledger_version;"
        ) if previous_version == 32 else ""
        conn.executescript(retired_tables + v32_revert + f"PRAGMA user_version = {previous_version};")

    deploy.idle(local.database)
    assert deploy.verify_active_policy(local.database) == expected
    target = tmp_path / f'backup-pre-v{previous_version}.bundle'
    deploy.create_release_backup(local.database, target)
    with closing(db.migrate_database(local.database)) as conn:
        assert db.check_ready(conn) == db.SCHEMA_VERSION
        assert conn.execute("SELECT count(*) FROM runs WHERE kind='price'").fetchone()[0] == 1
    with closing(sqlite3.connect(target / 'app.db')) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == previous_version
