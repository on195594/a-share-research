"""Schema migrations and derived writes against captured production report records."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest

from a_share_research import api_keys, db, research_queries, scans
from support.continuation import RECORDS, load
from support.reports import MATERIAL
from support.account_analysis import insert as insert_analysis
from support.backup import database_rows


def legacy_database(path, columns="present"):
    schema = db.SCHEMA
    if columns != "present":
        schema = schema.replace(
            ",\n    identity TEXT\n", "",
        ).replace(
            ",\n    identity TEXT,\n    material TEXT,\n    request TEXT",
            ",\n    identity TEXT" if columns == "partial" else "",
        ).replace(
            ",\n    body_sha256 TEXT  -- sha256 of body as written; NULL for reports saved before it was recorded", "",
        )
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(schema)
    for record in RECORDS:
        run, report = record["run"], record["report"]
        for table, values in (
            ("runs", run | {"code": report["code"], "created_at": report["created_at"]}),
            ("reports", report),
        ):
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            values = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v
                      for k, v in values.items() if k in existing}
            conn.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                         tuple(values.values()))
    conn.close()


def assert_derived(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    for index, table, column in (("calls_by_run", "calls", "run_id"),
                                 ("runs_by_status", "runs", "status"),
                                 ("sessions_by_expires", "sessions", "expires_at")):
        assert index in {row["name"] for row in conn.execute(f"PRAGMA index_list({table})")}
        assert [row["name"] for row in conn.execute(f"PRAGMA index_info({index})")] == [column]
    assert {"prompt_base", "prompt_block"} <= {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
    assert conn.execute("SELECT count(*) FROM runs WHERE replay_of IS NOT json_extract(identity, '$.replay_of')").fetchone()[0] == 0
    assert conn.execute(f"SELECT count(*) FROM reports r WHERE coverage IS NOT {research_queries.COVERAGE}").fetchone()[0] == 0


@pytest.mark.parametrize("read_only", [False, True])
def test_open_missing_database_does_not_create_parent(tmp_path, read_only):
    path = tmp_path / "missing" / "app.db"
    with pytest.raises(RuntimeError, match="请先执行显式迁移 python -m a_share_research.db migrate") as error:
        db.open(path, read_only=read_only)
    assert str(path) in str(error.value)
    assert not path.parent.exists()


@pytest.mark.parametrize("read_only", [False, True])
def test_open_rejects_old_version_without_changing_database(tmp_path, read_only):
    path = tmp_path / "app.db"
    legacy_database(path)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=f"数据库 schema 版本为 0，需要 {len(db.MIGRATIONS)}"):
        db.open(path, read_only=read_only)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("read_only", [False, True])
def test_open_rejects_non_wal_current_version_until_migrated(tmp_path, read_only):
    path = tmp_path / "restored.db"
    with closing(db.migrate_database(path)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() == "delete"
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="需要 wal.*python -m a_share_research.db migrate"):
        db.open(path, read_only=read_only)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    result = subprocess.run(
        [sys.executable, "-m", "a_share_research.db", "migrate", "--database", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    with closing(db.open(path, read_only=read_only)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_migrate_database_rejects_future_schema_version_before_writes(tmp_path):
    path = tmp_path / "future.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="高于当前支持版本"):
        db.migrate_database(path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_open_read_only_uses_literal_path_and_sets_connection_pragmas(tmp_path):
    path = tmp_path / "应用库#版本?%23.db"
    db.migrate_database(path).close()
    with closing(db.open(path, read_only=True)) as conn:
        assert conn.isolation_level is None
        assert conn.execute("PRAGMA busy_timeout").fetchone()["timeout"] == 30000
        assert conn.execute("PRAGMA temp_store").fetchone()["temp_store"] == 2
        assert conn.execute("PRAGMA foreign_keys").fetchone()["foreign_keys"] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM runs")


@pytest.mark.parametrize("explicit_path", [False, True])
def test_migrate_cli_upgrades_legacy_database(tmp_path, explicit_path):
    data = tmp_path / "data"
    path = tmp_path / "legacy.db" if explicit_path else data / "app.db"
    path.parent.mkdir(exist_ok=True)
    legacy_database(path)
    args = ["--database", str(path)] if explicit_path else []
    result = subprocess.run(
        [sys.executable, "-m", "a_share_research.db", "migrate", *args],
        env={**os.environ, "DATA_DIR": str(data)}, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"database": str(path), "schema_version": len(db.MIGRATIONS)}
    with closing(db.open(path)) as conn:
        assert_derived(conn)
        assert {'quote_snapshots', 'market_indicator_snapshots', 'qualitative_only_securities'} <= {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'quote_price', 'quote_as_of', 'quote_source', 'scoring_status'} <= {
            row['name'] for row in conn.execute("PRAGMA table_info(analysis_results)")}
        assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == len(RECORDS)
    if explicit_path:
        assert not data.exists()


@pytest.mark.parametrize("columns", ["missing", "partial", "present", "v2_rollback"])
def test_migrations_preserve_old_values_and_reconnect_is_idempotent(tmp_path, columns):
    path = tmp_path / "app.db"
    legacy_database(path, "present" if columns == "v2_rollback" else columns)
    if columns == "v2_rollback":
        with closing(sqlite3.connect(path, isolation_level=None)) as previous:
            db._migrate_v2(previous)
            previous.execute("PRAGMA user_version = 2")
            previous.execute("UPDATE runs SET replay_of = NULL")
            previous.execute("UPDATE reports SET coverage = NULL")
    with sqlite3.connect(path) as old:
        old.row_factory = sqlite3.Row
        before = {table: [dict(row) for row in old.execute(f"SELECT * FROM {table} ORDER BY id")]
                  for table in ("runs", "reports")}
    conn = db.migrate_database(path)
    assert_derived(conn)
    for table, rows in before.items():
        for row in rows:
            actual = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row["id"],)).fetchone()
            assert {key: actual[key] for key in row if key not in {"replay_of", "coverage", "body_sha256"}} == {
                key: value for key, value in row.items() if key not in {"replay_of", "coverage", "body_sha256"}
            }
    assert conn.execute("SELECT coverage FROM reports WHERE id = 5").fetchone()[0] == "2026-06-30"
    for index, expected in (("reports_by_code_coverage", ["code", "coverage"]), ("runs_by_replay_of", ["replay_of"])):
        assert [row["name"] for row in conn.execute(f"PRAGMA index_info({index})")] == expected
    after = list(conn.iterdump())
    conn.close()
    conn = db.migrate_database(path)
    assert_derived(conn)
    assert conn.total_changes == 0
    assert list(conn.iterdump()) == after
    conn.close()


def test_failed_migration_rolls_back_columns_backfill_and_version(tmp_path):
    path = tmp_path / "app.db"
    legacy_database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TRIGGER fail_backfill BEFORE UPDATE ON reports"
                     " BEGIN SELECT RAISE(ABORT, 'injected migration failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected migration failure"):
        db.migrate_database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert "replay_of" not in {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        assert "coverage" not in {row[1] for row in conn.execute("PRAGMA table_info(reports)")}
        conn.execute("DROP TRIGGER fail_backfill")
    conn = db.migrate_database(path)
    assert_derived(conn)
    conn.close()


def test_concurrent_connections_migrate_once(tmp_path):
    path = tmp_path / "app.db"
    legacy_database(path)

    def connect():
        conn = db.migrate_database(path)
        try:
            assert_derived(conn)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: connect(), range(4)))


def test_in_memory_connections_each_start_with_a_fresh_schema(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with closing(db.migrate_database(Path(":memory:"))) as first, closing(db.migrate_database(Path(":memory:"))) as second:
        db.create_run(first, "603606")
        assert second.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    assert not (tmp_path / ":memory:").exists()


def test_identity_updates_and_material_writes_keep_replay_in_step(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    load(conn)
    replay = next(record for record in RECORDS if record["report"]["id"] == 143)["run"]
    normal = RECORDS[0]["run"]
    for identity in (replay["identity"], normal["identity"], None, replay["identity"]):
        db.update_run(conn, replay["id"], identity=json.dumps(identity) if identity is not None else None)
        row = conn.execute("SELECT identity, replay_of FROM runs WHERE id = ?", (replay["id"],)).fetchone()
        assert row["replay_of"] == (identity or {}).get("replay_of")
    db.save_material(conn, replay["id"], MATERIAL.snapshot())
    row = conn.execute("SELECT identity, replay_of FROM runs WHERE id = ?", (replay["id"],)).fetchone()
    assert row["replay_of"] == json.loads(row["identity"])["replay_of"] == 7
    assert json.loads(row["identity"])["material_sha256"] == MATERIAL.snapshot()["sha256"]
    conn.close()


@pytest.mark.parametrize("report_id", [5, 37, 143])
def test_save_report_writes_coverage_with_the_backfill_expression(tmp_path, report_id):
    conn = db.migrate_database(tmp_path / "app.db")
    report = next(record["report"] for record in RECORDS if record["report"]["id"] == report_id)
    changes = conn.total_changes
    run = db.create_run(conn, report["code"])
    assert conn.total_changes - changes == 1  # No derived UPDATE for a queued run without identity.
    db.save_report(conn, run, report["code"], report["name"], report["period"], report["passed"],
                   report["verdict"], report["body"])
    assert_derived(conn)
    assert conn.execute("SELECT coverage FROM reports").fetchone()[0] == "2026-06-30"
    conn.close()


def test_save_report_rolls_back_insert_if_coverage_update_fails(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    report = RECORDS[0]["report"]
    run = db.create_run(conn, report["code"])
    conn.execute("CREATE TRIGGER fail_coverage BEFORE UPDATE OF coverage ON reports"
                 " BEGIN SELECT RAISE(ABORT, 'injected coverage failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected coverage failure"):
        db.save_report(conn, run, report["code"], report["name"], report["period"], report["passed"],
                       report["verdict"], report["body"])
    assert conn.execute("SELECT count(*) FROM reports").fetchone()[0] == 0
    conn.close()


def test_future_schema_is_preserved_by_migration_and_rejected_at_startup(tmp_path, capsys):
    path = tmp_path / "app.db"
    conn = db.migrate_database(path)
    future = len(db.MIGRATIONS) + 1
    conn.execute(f"PRAGMA user_version = {future}")
    conn.close()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=f"数据库 schema 版本为 {future}，高于当前支持版本 {len(db.MIGRATIONS)}"):
        db.migrate_database(path)
    assert path.read_bytes() == before
    with pytest.raises(RuntimeError, match=f"数据库 schema 版本为 {future}，需要 {len(db.MIGRATIONS)}"):
        db.open(path)
    with pytest.raises(SystemExit) as error:
        db.main(["migrate", "--database", str(path)])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert f"数据库 schema 版本为 {future}" in output.err


def test_scan_request_migration_preserves_v20_data_and_is_reentrant(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    migrations = db.MIGRATIONS
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', migrations[:20])
        conn = db.migrate_database(path)
        load(conn)
        conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,'{}')", (db.now(),))
        before = list(conn.iterdump())
        conn.close()
    monkeypatch.setattr(db, 'MIGRATIONS', migrations[:21])
    conn = db.migrate_database(path)
    after = list(conn.iterdump())
    # The additive table/index must not rewrite any captured research or scan row.
    assert all(line in after for line in before)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == len(db.MIGRATIONS)
    assert conn.execute('SELECT count(*) FROM scan_requests').fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
        conn.execute('INSERT INTO scan_requests VALUES (?,?,?,?)', ('key:'+'a'*64, 'structural', 999, db.now()))
    conn.close()
    conn = db.migrate_database(path)
    assert list(conn.iterdump()) == after and conn.total_changes == 0
    conn.close()


def test_scan_request_migration_failure_preserves_version_and_no_partial_table(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:20])
        conn = db.migrate_database(path)
        load(conn)
        # Structural naming collision makes the index statement fail after CREATE TABLE.
        conn.execute('CREATE TABLE scan_requests_by_scan(unused TEXT)')
        before = list(conn.iterdump())
        conn.close()
    with pytest.raises(sqlite3.OperationalError, match='already a table'):
        db.migrate_database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 20
        assert list(conn.iterdump()) == before


def test_legacy_sql_inserts_and_updates_maintain_derived_columns(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    load(conn)
    assert_derived(conn)
    report = RECORDS[0]["report"]
    replay = next(r["run"] for r in RECORDS if r["report"]["id"] == 143)
    conn.execute("UPDATE runs SET identity = ? WHERE id = ?",
                 (json.dumps(replay["identity"]), RECORDS[0]["run"]["id"]))
    conn.execute("UPDATE reports SET body = ?, period = ? WHERE id = 143",
                 (json.dumps(report["body"]), report["period"]))
    assert_derived(conn)
    conn.execute("UPDATE reports SET period = ? WHERE id = 143", (report["body"]["period"],))
    assert_derived(conn)
    conn.execute("UPDATE runs SET identity = NULL WHERE id = ?", (replay["id"],))
    assert_derived(conn)
    conn.close()


def test_disclosure_checks_migrations_preserve_evidence_and_rollback_compatibility(tmp_path, monkeypatch):
    from pathlib import Path
    from a_share_research import disclosure_checks

    path = tmp_path / 'v22.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:22])
        conn = db.migrate_database(path)
        load(conn)
        before = list(conn.iterdump())
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 22
        conn.close()
    with monkeypatch.context() as v23:
        v23.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:23])
        conn = db.migrate_database(path)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 23
    assert all(line in list(conn.iterdump()) for line in before)
    assert conn.execute('PRAGMA foreign_key_list(disclosure_checks)').fetchall() == []
    assert [r['name'] for r in conn.execute('PRAGMA index_info(disclosure_checks_by_company_report)')] == [
        'company_key', 'report_id']
    capture = json.loads((Path(__file__).with_name('data') / 'disclosure-checks.json').read_text())
    report = next(r for r in capture['reports'] if r['report_id'] == 156)
    # Explicit period-shift / cross-company variant tests storage, not investment performance.
    item = disclosure_checks.items(report)[0] | {'period': '2025-12-31'}
    observation = disclosure_checks.normalize_forecast(capture['tushare']['forecast']['603960.SH'], '603960')[0]
    check = disclosure_checks.judge(item, observation)
    old_report = RECORDS[0]['report']
    values = ('603960', old_report['id'], check['ref'], check['kind'], check['metric'], check['period'],
              check['source'], check['identity'], check['announced'], check['outcome'], check['direction'],
              check['reason'], report['created_at'], json.dumps(check['observed']))
    sql = ('INSERT INTO disclosure_checks(code,report_id,item_ref,kind,metric,period,source,source_identity,'
           'announced,outcome,direction,reason,checked_at,observed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
           ' ON CONFLICT DO NOTHING')
    assert conn.execute(sql, values).rowcount == 1
    assert conn.execute(sql, values).rowcount == 0
    after = list(conn.iterdump())
    with db.transaction(conn):
        db._migrate_v23(conn)
        db._migrate_v23(conn)
    assert list(conn.iterdump()) == after
    legacy = dict(conn.execute('SELECT * FROM disclosure_checks').fetchone())
    conn.close()
    conn = db.migrate_database(path)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == len(db.MIGRATIONS)
    upgraded = dict(conn.execute('SELECT * FROM disclosure_checks').fetchone())
    assert upgraded == legacy | {'version': 1, 'evidence': None}
    # Captured-bound, version-only variant: reentry must preserve multi-version evidence.
    revision = {k: v for k, v in upgraded.items() if k not in ('id', 'company_key')}
    revision.update(version=2, evidence=json.dumps({'value': observation['values'][item['metric']]}, default=str))
    conn.execute(f"INSERT INTO disclosure_checks ({','.join(revision)}) VALUES ({','.join('?' for _ in revision)})",
                 tuple(revision.values()))
    after = list(conn.iterdump())
    with db.transaction(conn):
        db._migrate_v24(conn)
        db._migrate_v24(conn)
    assert list(conn.iterdump()) == after
    conn.close()
    conn = db.migrate_database(path)
    assert conn.total_changes == 0 and list(conn.iterdump()) == after
    for statement in ('UPDATE disclosure_checks SET outcome=outcome', 'DELETE FROM disclosure_checks'):
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute(statement)
    # Legacy SQL remains compatible; this is not a semantic rollback-reader check.
    # Older A4b readers ignore version and must not read multi-version history.
    conn.execute('DELETE FROM reports WHERE id=?', (old_report['id'],))
    conn.execute('DELETE FROM runs WHERE id=?', (old_report['run_id'],))
    assert conn.execute('SELECT count(*) FROM disclosure_checks').fetchone()[0] == 2
    assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    conn.close()


@pytest.fixture
def v24(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:24])
        with closing(db.migrate_database(path)) as conn:
            load(conn)
            token = api_keys.create(conn, 'legacy assistant', role='assistant')
            key_id, token_hash = conn.execute('SELECT id,token_hash FROM api_keys').fetchone()
            requester = 'key:' + token_hash
            scan_id = scans.submit_request(conn, requester, 'pending')
            api_keys.create(conn, 'legacy owner', role='owner')
            owner_id = conn.execute("SELECT id FROM api_keys WHERE role='owner'").fetchone()[0]
            # Structural audit references in their original columns, alongside captured reports.
            insert_analysis(conn, 10, 1, actor_key_id=key_id, company_key=RECORDS[0]['report']['code'])
            conn.execute("INSERT INTO policy_versions VALUES ('audit','v0',?,?,'{}')", (db.now(), owner_id))
            conn.execute("""INSERT INTO policy_evaluations
                (identity,created_at,created_by,request_id,input_hash,result_hash,input,result)
                VALUES ('audit',?,?,'receipt','structural','structural','{}','{}')""", (db.now(), key_id))
            api_keys.create(conn, 'previously revoked')
            conn.execute("DELETE FROM api_keys WHERE name='previously revoked'")
    return path, token, key_id, requester, scan_id


def test_grant_migration_preserves_old_columns_audit_and_pending_request(v24, monkeypatch):
    path, token, key_id, requester, scan_id = v24
    monkeypatch.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:25])
    before = database_rows(path)
    assert before.pop('__user_version__') == 24
    keys = before.pop('api_keys')
    with closing(db.migrate_database(path)) as conn:
        after = database_rows(path)
        assert after['__user_version__'] == 25
        assert after['api_keys'] == [(*row, 'pat', None, None) for row in keys]
        assert {table: after[table] for table in before} == before
        assert api_keys.authenticate(conn, token) == api_keys.Principal(key_id, 'assistant')
        assert scans.submit_request(conn, requester, 'pending') == scan_id
        with pytest.raises(sqlite3.IntegrityError, match='rotate key'):
            conn.execute("UPDATE api_keys SET role='owner' WHERE id=?", (key_id,))
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            conn.execute("INSERT INTO api_keys(name,token_hash,created_at) SELECT name,token_hash,created_at FROM api_keys")
        assert api_keys.revoke(conn, key_id)
        for table, ref in (('account_analysis_history', 'actor_key_id'), ('policy_evaluations', 'created_by')):
            row = conn.execute(f'SELECT k.id,k.revoked_at FROM {table} h JOIN api_keys k ON k.id=h.{ref}').fetchone()
            assert row['id'] == key_id and row['revoked_at']
        replacement = api_keys.create(conn, 'replacement')
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='api_keys'").fetchone()[0]
        assert sequence == 4
        assert api_keys.authenticate(conn, replacement) == api_keys.Principal(sequence, 'assistant')
        migrated = list(conn.iterdump())
        with db.transaction(conn):
            db._migrate_v25(conn)
        assert list(conn.iterdump()) == migrated
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    with closing(db.migrate_database(path)) as reopened:
        assert list(reopened.iterdump()) == migrated and reopened.total_changes == 0


def test_grant_copy_hash_mismatch_rolls_back_the_entire_migration(v24, monkeypatch):
    path = v24[0]
    with closing(sqlite3.connect(path)) as conn:
        before = list(conn.iterdump())
    original = api_keys._column_hashes

    def corrupt_copy(conn):
        if 'kind' in {row[1] for row in conn.execute('PRAGMA table_info(api_keys)')}:
            conn.execute("UPDATE api_keys SET name=name || ' corrupt copy'")
        return original(conn)

    monkeypatch.setattr(api_keys, '_column_hashes', corrupt_copy)
    with pytest.raises(ValueError, match='旧列哈希不一致'):
        db.migrate_database(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 24
        assert list(conn.iterdump()) == before
        with pytest.raises(sqlite3.IntegrityError, match='rotate key'):
            conn.execute("UPDATE api_keys SET role='owner'")


def test_scheduled_runs_migration_preserves_v25_and_is_reentrant(v24, monkeypatch):
    path, _, key_id, _, scan_id = v24
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:25])
        with closing(db.migrate_database(path)) as conn:
            before = list(conn.iterdump())
            assert conn.execute('PRAGMA user_version').fetchone()[0] == 25

    monkeypatch.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:26])
    with closing(db.migrate_database(path)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 26
        assert [line for line in conn.iterdump() if 'scheduled_runs' not in line] == before
        columns = [r['name'] for r in conn.execute('PRAGMA table_xinfo(scheduled_runs)')]
        assert set(columns[-4:]) == {'state', 'text', 'result', 'error'}
        assert {r['from']: r['table'] for r in conn.execute('PRAGMA foreign_key_list(scheduled_runs)')} == {
            'principal_key_id': 'api_keys', 'scan_id': 'scans',
            'activation_id': 'policy_activations', 'evaluation_id': 'policy_evaluations'}
        assert conn.execute("SELECT partial FROM pragma_index_list('scheduled_runs') WHERE name='scheduled_runs_acked'"
                            ).fetchone()[0] == 1

        insert = 'INSERT INTO scheduled_runs(principal_key_id,job,slot,scan_id,status,created_at) VALUES (?,?,?,?,?,?)'
        entry = (key_id, 'advisor_scan', '2026-11-23', scan_id, 'running', db.now())
        conn.execute(insert, entry)
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            conn.execute(insert, entry)
        with pytest.raises(sqlite3.IntegrityError, match='CHECK'):
            conn.execute("UPDATE scheduled_runs SET status='unknown'")
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
            conn.execute("UPDATE scheduled_runs SET scan_id=-1")
        after = list(conn.iterdump())
        with db.transaction(conn):
            db._migrate_v26(conn)
        assert list(conn.iterdump()) == after
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    with closing(db.migrate_database(path)) as reopened:
        assert list(reopened.iterdump()) == after and reopened.total_changes == 0


def test_scheduled_runs_partial_migration_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:25])
        with closing(db.migrate_database(path)) as conn:
            # Make CREATE INDEX fail after the table has been created.
            conn.execute('CREATE TABLE scheduled_runs_acked(unused INTEGER)')
            before = list(conn.iterdump())
    with pytest.raises(sqlite3.OperationalError, match='already a table'):
        db.migrate_database(path)
    with closing(sqlite3.connect(path)) as conn:
        assert list(conn.iterdump()) == before
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 25


def test_two_connections_migrate_empty_database_to_v26_once(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    start = Barrier(2)
    calls = []

    def migrate(conn):
        calls.append(conn.in_transaction)
        db._migrate_v26(conn)

    monkeypatch.setattr(db, 'MIGRATIONS', (*db.MIGRATIONS[:25], migrate))

    def connect():
        start.wait()
        with closing(db.migrate_database(path)) as conn:
            assert conn.execute('PRAGMA user_version').fetchone()[0] == 26
            assert not conn.execute('SELECT * FROM scheduled_runs').fetchall()

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(connect) for _ in range(2)]
        for task in tasks:
            task.result()
    assert calls == [True]


def test_wal_startup_retries_a_concurrent_lock_upgrade(tmp_path, monkeypatch):
    path = tmp_path / 'app.db'
    with closing(sqlite3.connect(path)) as other:
        # A rollback-journal writer stops the other opener from switching to WAL.
        other.execute('BEGIN IMMEDIATE')

        def finish_writer(seconds):
            assert other.in_transaction
            other.commit()

        monkeypatch.setattr(db, 'sleep', finish_writer)
        with closing(db.migrate_database(path)) as conn:
            assert not other.in_transaction
            assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
            assert conn.execute('PRAGMA synchronous').fetchone()[0] == 2


def test_capital_recommendations_migration_preserves_v26_and_is_reentrant(v24, monkeypatch):
    path, _, key_id, _, scan_id = v24
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:26])
        with closing(db.migrate_database(path)) as conn:
            conn.execute("""INSERT INTO scheduled_runs(principal_key_id,job,slot,scan_id,status,created_at)
                            VALUES (?,'advisor_scan','2026-11-27',?,'running',?)""", (key_id, scan_id, db.now()))
            assert conn.execute('PRAGMA user_version').fetchone()[0] == 26
            before = list(conn.iterdump())
    monkeypatch.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:27])
    with closing(db.migrate_database(path)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 27
        after = list(conn.iterdump())
        assert [line for line in after if 'capital_recommendations' not in line] == before
        assert [r['name'] for r in conn.execute('PRAGMA table_xinfo(capital_recommendations)') if r['hidden']] == [
            'account_scope', 'identity', 'activation_id']
        with db.transaction(conn):
            db._migrate_v27(conn)
        assert list(conn.iterdump()) == after
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


@pytest.fixture
def v29(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    with monkeypatch.context() as old:
        old.setattr(db, "MIGRATIONS", db.MIGRATIONS[:29])
        with closing(db.migrate_database(path)) as conn:
            load(conn)
            # These tables belonged to the v29 base schema, outside its numbered migrations.
            conn.executescript("""
                CREATE TABLE research_progress (
                    id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, version TEXT NOT NULL,
                    baseline_id INTEGER NOT NULL REFERENCES reports(id), current_id INTEGER NOT NULL REFERENCES reports(id),
                    input_hashes TEXT NOT NULL, status TEXT NOT NULL, body TEXT, review TEXT, error TEXT,
                    created_at TEXT NOT NULL, finished_at TEXT);
                CREATE TABLE progress_calls (
                    id INTEGER PRIMARY KEY, progress_id INTEGER NOT NULL REFERENCES research_progress(id),
                    stage TEXT NOT NULL CHECK(stage IN ('generate', 'review')), status TEXT NOT NULL, prompt TEXT NOT NULL,
                    response TEXT, identity TEXT, usage TEXT, seconds REAL, error TEXT, created_at TEXT NOT NULL,
                    UNIQUE(progress_id, stage));
                INSERT INTO research_progress (id, fingerprint, version, baseline_id, current_id, input_hashes, status, created_at)
                    SELECT 1, 'v29-fixture', '1', 5, id, '{}', 'running', created_at FROM reports WHERE id = 8;
                INSERT INTO progress_calls (progress_id, stage, status, prompt, created_at)
                    SELECT id, 'generate', 'running', 'v29-fixture', created_at FROM research_progress;
            """)
    return path


def test_fresh_database_migrates_to_v31_in_wal_without_retired_tables_or_hash_columns(tmp_path):
    with closing(db.migrate_database(tmp_path / "app.db")) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 31
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        retired = ('progress_calls', 'research_progress', 'external_reviews', 'external_submissions',
                   'external_materials', 'external_operations', 'external_research', 'account_nav_refs')
        assert conn.execute(f"SELECT name FROM sqlite_master WHERE type='table'"
                            f" AND name IN ({','.join('?' for _ in retired)})", retired).fetchall() == []
        for table, cols in (
            ("reports", {"body_sha256"}),
            ("policy_evaluations", {"input_hash", "result_hash", "capture_context_hash"}),
            ("account_analysis_history", {"snapshot_hash"}),
            ("policy_v0_account_openings", {"source_hash"}),
            ("account_source", {"source_sha256"}),
        ):
            present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            assert not (present & cols)


def test_open_v29_requires_explicit_migration(v29):
    with pytest.raises(RuntimeError) as error:
        db.open(v29)
    assert str(error.value) == "数据库 schema 版本为 29，需要 31；请先执行显式迁移 python -m a_share_research.db migrate"


def test_v30_and_v31_migrations_preserve_rows_and_are_idempotent(v29, monkeypatch):
    expected = database_rows(v29)
    assert expected["__user_version__"] == 29
    assert expected.pop("progress_calls")
    assert expected.pop("research_progress")
    with monkeypatch.context() as v30_only:
        v30_only.setattr(db, "MIGRATIONS", db.MIGRATIONS[:30])
        expected_v30 = dict(expected, __user_version__=30)
        with closing(db.migrate_database(v29)) as conn:
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert database_rows(v29) == expected_v30
    with closing(db.migrate_database(v29)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 31
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        before_rerun = database_rows(v29)
        with db.transaction(conn):
            db._migrate_v31(conn)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.total_changes == 0
    assert database_rows(v29) == before_rerun


def test_v30_foreign_key_violation_rolls_back_table_drops_and_version(v29):
    with sqlite3.connect(v29) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("UPDATE reports SET run_id=-1 WHERE id=8")
    before = database_rows(v29)
    with pytest.raises(RuntimeError, match="v30 迁移外键校验失败"):
        db.migrate_database(v29)
    assert database_rows(v29) == before


def test_v31_drops_populated_retired_tables_and_preserves_surviving_rows(tmp_path, monkeypatch):
    from a_share_research import gate
    from a_share_research.policy import identity
    from a_share_research.policy.v0 import risk_budget

    path = tmp_path / "populated_v30.db"
    with monkeypatch.context() as v30_only:
        v30_only.setattr(db, "MIGRATIONS", db.MIGRATIONS[:30])
        with closing(db.migrate_database(path)) as conn:
            key = api_keys.authenticate(conn, api_keys.create(conn, "v30-key", role="assistant"))
            run_id = db.create_run(conn, "600519", status="done")
            db.save_report(conn, run_id, "600519", "贵州茅台", "2026Q3", True, "值得继续研究", {"code": "600519"})
            report_id = conn.execute("SELECT id FROM reports WHERE run_id=?", (run_id,)).fetchone()[0]
            conn.execute(
                "INSERT INTO external_research (id,owner_key_id,request_id,company_key,source_run_id,"
                "account_aware,status,version,created_at,material_revision,material_sha256,material)"
                " VALUES (1,?,'ext-1','600519',?,0,'submitted',1,'2026-11-01T10:00:00+08:00',1,'a','{}')",
                (key.key_id, run_id),
            )
            conn.execute(
                "INSERT INTO external_operations (id,owner_key_id,request_id,company_key,account_aware,"
                "action,external_id,base_revision,status,created_at,parameters_sha256,parameters)"
                " VALUES (1,?,'op-1','600519',0,'acquire',1,0,'done','2026-11-01T10:00:00+08:00','b','{}')",
                (key.key_id,),
            )
            conn.execute(
                "INSERT INTO external_materials (external_id,revision,parent_revision,operation_id,"
                "created_at,material_sha256,material) VALUES"
                " (1,0,NULL,NULL,'2026-11-01T10:00:00+08:00','a','{}'),"
                " (1,1,0,1,'2026-11-01T10:01:00+08:00','c','{}')"
            )
            conn.execute(
                "INSERT INTO external_submissions (id,external_id,version,created_at,accepted,"
                "material_revision,draft_sha256,material_sha256,draft,problems)"
                " VALUES (1,1,1,'2026-11-01T10:02:00+08:00',1,1,'d','c','{}','[]')"
            )
            conn.execute(
                "INSERT INTO external_reviews (submission_id,run_id,status,attempt,created_at,updated_at,report_id)"
                " VALUES (1,?,'done',1,'2026-11-01T10:03:00+08:00','2026-11-01T10:03:00+08:00',?)",
                (run_id, report_id),
            )
            conn.execute(
                "INSERT INTO account_books VALUES ('a',0,'2026-11-01T09:00:00+08:00',"
                "'2026-11-01T09:00:00+08:00','e','0','{}','{}')"
            )
            conn.execute(
                "INSERT INTO account_nav_refs VALUES ('f','a','2026-10-01','2026-11-01','H00300.CSI',"
                "'2026-11-01T10:00:00+08:00',?,'[]')",
                (key.key_id,),
            )
            conn.execute("INSERT INTO account_source VALUES (1,'mirror','0','2026-11-01T10:00:00+08:00','{}')")
            manifest = identity.build(risk_budget.policy())
            conn.execute("INSERT INTO policy_versions VALUES (?,?,?,?,?)",
                         (manifest["identity"], "v0", db.now(), 0, gate.canonical(manifest)))
            conn.execute(
                "INSERT INTO policy_evaluations (id,identity,activation_id,created_at,created_by,"
                "request_id,input_hash,result_hash,input,result,capture_context,capture_context_hash)"
                " VALUES (1,?,NULL,?,?,'req-v30','h1','h2','{}','{}',NULL,NULL)",
                (manifest["identity"], db.now(), key.key_id),
            )

    dropped_tables = ("external_reviews", "external_submissions", "external_materials",
                      "external_operations", "external_research", "account_nav_refs")
    dropped_cols = {
        "reports": {"body_sha256"},
        "policy_evaluations": {"input_hash", "result_hash", "capture_context_hash"},
        "account_analysis_history": {"snapshot_hash"},
        "policy_v0_account_openings": {"source_hash"},
        "account_source": {"source_sha256"},
    }
    expected_rows = {}
    with sqlite3.connect(path) as probe:
        tables = [r[0] for r in probe.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for table in tables:
            if table in dropped_tables:
                continue
            cols = [r[1] for r in probe.execute(f"PRAGMA table_xinfo({table})")]
            kept = [c for c in cols if c not in dropped_cols.get(table, set())]
            expected_rows[table] = sorted(
                probe.execute(f'SELECT {", ".join(kept)} FROM "{table}"').fetchall(), key=repr
            )
    expected_rows["__user_version__"] = 31

    with closing(db.migrate_database(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 31
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute(
            f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({','.join('?' for _ in dropped_tables)})",
            dropped_tables,
        ).fetchall() == []
        with db.transaction(conn):
            db._migrate_v31(conn)
        assert conn.total_changes == 0
    assert database_rows(path) == expected_rows
