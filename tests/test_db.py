"""Schema migrations and derived writes against captured production report records."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from a_share_research import db, research_queries
from support.continuation import RECORDS, load
from support.reports import MATERIAL


def assert_derived(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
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
    path.touch()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=f"数据库 schema 版本为 0，需要 {db.SCHEMA_VERSION}"):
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
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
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


@pytest.mark.parametrize('version', [1, 8, 24, 31])
def test_existing_prebaseline_versions_require_offline_cutover(tmp_path, version):
    path = tmp_path / 'app.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f'PRAGMA user_version={version}')
    before = path.read_bytes()
    for operation in (db.open, db.migrate_database):
        with pytest.raises(RuntimeError, match='cutover_v32'):
            operation(path)
        assert path.read_bytes() == before


def test_baseline_inventory_and_idempotence(tmp_path):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        assert db.check_ready(conn) == 32
        assert len(db.REQUIRED_TABLES) == 33
        load(conn)
        before = list(conn.iterdump())
    with closing(db.migrate_database(path)) as conn:
        assert list(conn.iterdump()) == before
        assert conn.total_changes == 0
        conn.execute('CREATE TABLE unexpected(x)')
        with pytest.raises(RuntimeError, match='unexpected'):
            db.check_ready(conn)


def test_baseline_schema_v32_sha256():
    assert hashlib.sha256(db.BASELINE_SCHEMA_V32.encode()).hexdigest() == (
        "88b1a6cbbf3cff49b8c8ad092a29266ea9ecec4dd443344b81dfd8a4901d45f7"
    )


@pytest.mark.parametrize("existing_v32", [False, True], ids=["empty", "v32"])
def test_synthetic_v33_matches_direct_schema(tmp_path, monkeypatch, existing_v32):
    path = tmp_path / "app.db"
    if existing_v32:
        db.migrate_database(path).close()

    def _migrate_v33(conn):
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 32
        conn.execute("CREATE INDEX runs_by_intent ON runs(intent)")

    monkeypatch.setattr(db, "POST_BASELINE_MIGRATIONS", (_migrate_v33,))
    monkeypatch.setattr(db, "SCHEMA_VERSION", 33)
    with closing(sqlite3.connect(":memory:")) as direct, closing(db.migrate_database(path)) as migrated:
        direct.executescript(db.BASELINE_SCHEMA_V32 + """
            CREATE INDEX runs_by_intent ON runs(intent);
            PRAGMA user_version = 33;
        """)
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == direct.execute("PRAGMA user_version").fetchone()[0] == 33
        objects = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        assert [tuple(row) for row in migrated.execute(objects)] == direct.execute(objects).fetchall()
        db.migrate(migrated)  # A second pass must not attempt to create the index again.


def test_account_books_scope_accepts_masked_broker_id_and_rejects_malformed_variants(book):
    conn = book[0]
    insert = """INSERT INTO account_books(account_id,account_scope,opened_at,created_at,opening_evidence,tolerance,opening,projection)
                SELECT 'broker',?,opened_at,created_at,opening_evidence,tolerance,opening,projection
                FROM account_books WHERE account_id='a'"""
    for invalid in ('', ' real '):
        with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
            conn.execute(insert, (invalid,))
    conn.execute(insert, ('31***349',))
    assert conn.execute("SELECT account_scope FROM account_books WHERE account_id='broker'").fetchone()[0] == '31***349'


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


def test_typed_run_intents_round_trip_without_redundant_json(tmp_path):
    from pydantic import TypeAdapter, ValidationError
    from a_share_research import report

    adapter = TypeAdapter(report.RunRequest)
    doc = MATERIAL.doc
    event = dict(id=1, code=doc.code, title=doc.title, announced=doc.announced, url=doc.url, kind="periodic")
    feedback = {"location": "summary", "text": "请核对原文"}
    with closing(db.migrate_database(tmp_path / "app.db")) as conn:
        with pytest.raises(TypeError, match="run_request"):
            db.create_run(conn, doc.code, run_request={"intent": "price"})
        for intent, payload in (
            ("user_question", {"holdings_context": True}), ("continuation", {"parent_report_id": 7}),
            ("feedback", {"parent_report_id": 7, "feedback": feedback}), ("price", {}), ("diagnostic", {}),
            ("capital_followup", {"question": "经营现金流是否改善？"}), ("event_review", {"events": [event]}),
            ("batch_screen", {}), ("blind_second_check", {}), ("discovery_screen", {"events": [event]}),
        ):
            request = adapter.validate_python(payload | {"intent": intent})
            run = db.create_run(conn, doc.code, **request.db_fields())
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            assert row["intent"] == intent and json.loads(row["request"]) == payload
            assert row["parent_report_id"] == payload.get("parent_report_id")
            assert bool(row["is_feedback"]) == (intent == "feedback")
            assert report.stored_run_request(intent, json.loads(row["request"])) == request
            if intent in {"batch_screen", "blind_second_check", "discovery_screen", "event_review"}:
                for key in ("holdings_context", "holdings_snapshot", "question", "parent_report_id", "feedback"):
                    with pytest.raises(ValidationError, match="extra_forbidden"):
                        adapter.validate_python(request.model_dump() | {key: None})
            if intent in {"batch_screen", "blind_second_check", "discovery_screen"}:
                with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
                    conn.execute("UPDATE runs SET request=json_set(request,'$.holdings_context',0) WHERE id=?", (run,))
