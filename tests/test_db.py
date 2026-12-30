"""Schema migrations and derived writes against captured production report records."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from a_share_research import db, report
from support.continuation import RECORDS, load
from support.reports import MATERIAL


def assert_derived(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    for index, table, column in (("calls_by_run", "calls", "run_id"),
                                 ("runs_by_status", "runs", "status"),
                                 ("runs_by_replay_of", "runs", "replay_of"),
                                 ("sessions_by_expires", "sessions", "expires_at")):
        assert index in {row["name"] for row in conn.execute(f"PRAGMA index_list({table})")}
        assert [row["name"] for row in conn.execute(f"PRAGMA index_info({index})")] == [column]
    assert [row[1] for row in conn.execute("PRAGMA table_info(calls)")] == [
        "id", "run_id", "step", "usage", "seconds", "error", "created_at", "identity",
    ]
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert {"prompt_blocks", "runs_replay_of_ai", "runs_replay_of_au"}.isdisjoint(names)
    for row in conn.execute("SELECT period, coverage, body FROM reports"):
        assert row["coverage"] == report.coverage(row["period"], report.load_report_body(row["body"], conn)["table"])


@pytest.mark.parametrize("read_only", [False, True])
def test_open_rejects_old_version_without_changing_database(tmp_path, read_only):
    path = tmp_path / "app.db"
    path.touch()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=f"数据库 schema 版本为 0，需要 {db.SCHEMA_VERSION}"):
        db.open(path, read_only=read_only)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_migrate_database_rejects_future_schema_version_before_writes(tmp_path):
    path = tmp_path / "future.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="高于当前支持版本"):
        db.migrate_database(path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize('version', [1, db.BASELINE_VERSION - 1])
def test_versions_before_the_baseline_are_rejected_unchanged(tmp_path, version):
    path = tmp_path / 'app.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f'PRAGMA user_version={version}')
    before = path.read_bytes()
    for operation in (db.open, db.migrate_database):
        with pytest.raises(RuntimeError, match=f'低于受支持的 v{db.BASELINE_VERSION} 基线'):
            operation(path)
        assert path.read_bytes() == before


def _content(conn):
    """Everything stored except the planner statistics each migration refreshes."""
    return [line for line in conn.iterdump() if 'sqlite_stat' not in line]


def test_baseline_inventory_and_idempotence(tmp_path):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        assert db.check_ready(conn) == db.SCHEMA_VERSION
        assert len(db.REQUIRED_TABLES) == 38
        load(conn)
        before = _content(conn)
    with closing(db.migrate_database(path)) as conn:
        assert _content(conn) == before
        conn.execute('CREATE TABLE unexpected(x)')
        with pytest.raises(RuntimeError, match='unexpected'):
            db.check_ready(conn)


@pytest.mark.parametrize("existing_current", [False, True], ids=["empty", "current"])
def test_synthetic_post_baseline_migration_matches_direct_schema(tmp_path, monkeypatch, existing_current):
    path = tmp_path / "app.db"
    if existing_current:
        db.migrate_database(path).close()

    base_version = db.SCHEMA_VERSION
    next_version = base_version + 1

    def _migrate_next(conn):
        assert conn.execute("PRAGMA user_version").fetchone()[0] == base_version
        conn.execute("CREATE INDEX runs_by_intent ON runs(intent)")

    with closing(db.migrate_database(Path(":memory:"))) as direct:
        direct.execute("CREATE INDEX runs_by_intent ON runs(intent)")
        direct.execute(f"PRAGMA user_version = {next_version}")
        expected_objects = direct.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()

    monkeypatch.setattr(db, "POST_BASELINE_MIGRATIONS", (*db.POST_BASELINE_MIGRATIONS, _migrate_next))
    monkeypatch.setattr(db, "SCHEMA_VERSION", next_version)
    with closing(db.migrate_database(path)) as migrated:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == next_version
        objects = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        assert [tuple(row) for row in migrated.execute(objects)] == [tuple(row) for row in expected_objects]
        db.migrate(migrated)  # A second pass must not attempt to create the index again.


def test_failed_migration_rolls_back_every_step(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    db.migrate_database(path).close()
    version = db.SCHEMA_VERSION

    def fail(conn):
        raise RuntimeError("inconsistent rows")

    monkeypatch.setattr(db, "POST_BASELINE_MIGRATIONS", (
        *db.POST_BASELINE_MIGRATIONS, lambda conn: conn.execute("CREATE INDEX runs_by_intent ON runs(intent)"), fail))
    monkeypatch.setattr(db, "SCHEMA_VERSION", version + 2)
    with pytest.raises(RuntimeError, match="inconsistent rows"):
        db.migrate_database(path)
    with closing(sqlite3.connect(path)) as after:
        assert after.execute("PRAGMA user_version").fetchone()[0] == version
        assert not after.execute("SELECT 1 FROM sqlite_master WHERE name='runs_by_intent'").fetchall()


def test_policy_evaluations_are_append_only(tmp_path):
    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        conn.execute("INSERT INTO policy_versions VALUES ('policy:1','v0','now',1,'{}')")
        conn.execute("INSERT INTO policy_evaluations(identity,created_at,created_by,request_id,input,result) "
                     "VALUES ('policy:1','now',1,'r','{}','{}')")
        for sql in ("UPDATE policy_evaluations SET result='{}'", 'DELETE FROM policy_evaluations',
                    'INSERT OR REPLACE INTO policy_evaluations SELECT * FROM policy_evaluations'):
            with pytest.raises(sqlite3.IntegrityError, match='append-only'):
                conn.execute(sql)


def test_concurrent_connections_migrate_once(tmp_path):
    path = tmp_path / "app.db"

    def connect():
        conn = db.migrate_database(path)
        try:
            assert_derived(conn)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: connect(), range(4)))


def test_identity_updates_and_material_writes_preserve_historical_replay_of(tmp_path):
    conn = db.migrate_database(tmp_path / "app.db")
    load(conn)
    replay = next(record for record in RECORDS if record["report"]["id"] == 143)["run"]
    normal = RECORDS[0]["run"]
    for identity in (normal["identity"], None, replay["identity"]):
        db.update_run(conn, replay["id"], identity=json.dumps(identity) if identity is not None else None)
        row = conn.execute("SELECT identity, replay_of FROM runs WHERE id = ?", (replay["id"],)).fetchone()
        assert row["replay_of"] == 7
    assert db.save_material(conn, replay["id"], MATERIAL.snapshot()) is None
    row = conn.execute("SELECT identity, replay_of, material FROM runs WHERE id = ?", (replay["id"],)).fetchone()
    assert row["replay_of"] == 7
    assert json.loads(row["identity"]) == replay["identity"]
    assert json.loads(row["material"]) == json.loads(json.dumps(MATERIAL.snapshot()))
    conn.close()


def test_future_schema_is_preserved_by_migration_and_rejected_at_startup(tmp_path, capsys):
    path = tmp_path / "app.db"
    conn = db.migrate_database(path)
    future = db.SCHEMA_VERSION + 1
    conn.execute(f"PRAGMA user_version = {future}")
    conn.close()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=f"数据库 schema 版本为 {future}，高于当前支持版本 {db.SCHEMA_VERSION}"):
        db.migrate_database(path)
    assert path.read_bytes() == before
    with pytest.raises(RuntimeError, match=f"数据库 schema 版本为 {future}，高于当前支持版本 {db.SCHEMA_VERSION}"):
        db.open(path)
    with pytest.raises(SystemExit) as error:
        db.main(["migrate", "--database", str(path)])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert f"数据库 schema 版本为 {future}" in output.err


def test_upgrade_treats_only_the_reviews_a_delivered_message_covered_as_told(tmp_path, monkeypatch):
    from a_share_research import api_keys

    path = tmp_path / 'app.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'POST_BASELINE_MIGRATIONS', db.POST_BASELINE_MIGRATIONS[:5])
        old.setattr(db, 'check_ready', lambda conn: 49)
        with closing(db.migrate_database(path)) as conn:
            key = api_keys.authenticate(conn, api_keys.create(conn, 'upgrade')).key_id
            conn.execute("INSERT INTO scans(id,status,requested_at,started_at) VALUES (1,'done','x','2026-12-28T21:00:27+08:00')")
            runs = [db.create_run(conn, '603501', f'holding-{i}', status='done') for i in range(4)]
            conn.execute("INSERT INTO scheduled_runs(principal_key_id,job,slot,status,created_at,acked_at,scan_id,state) "
                         "VALUES (?,'closing','2026-12-28','acked','x','2026-12-28T21:06:58+08:00',1,?)",
                         (key, f'{{"reviews":[{runs[1]}]}}'))
            conn.execute("UPDATE scans SET summary=json_object('notify',json_array(json_object('run_id',?)))", (runs[0],))
            # Listed by the scan; named by the message; finished but silenced; after it.
            for run, at in zip(runs, ('20:59:00', '21:05:00', '21:06:30', '21:07:30')):
                db.update_run(conn, run, finished_at=f'2026-12-28T{at}+08:00')
    with closing(db.migrate_database(path)) as conn:
        assert [r[0] for r in conn.execute('SELECT run_id FROM review_deliveries ORDER BY run_id')] == runs[:2]


@pytest.mark.parametrize('steps', range(len(db.POST_BASELINE_MIGRATIONS) + 1))
def test_the_pre_release_backup_of_any_supported_version_passes_integrity(tmp_path, monkeypatch, steps):
    from a_share_research import integrity

    path = tmp_path / 'app.db'
    with monkeypatch.context() as old:
        old.setattr(db, 'POST_BASELINE_MIGRATIONS', db.POST_BASELINE_MIGRATIONS[:steps])
        old.setattr(db, 'check_ready', lambda conn: db.BASELINE_VERSION + steps)
        db.migrate_database(path).close()
    for folder in ('pdf', 'account-evidence'):
        (tmp_path / folder).mkdir()
    assert integrity.check(path, tmp_path / 'pdf')[0] == []
