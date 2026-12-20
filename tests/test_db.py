"""Schema migrations and derived writes against captured production report records."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from a_share_research import db, model_profile, report, research_queries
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
        assert len(db.REQUIRED_TABLES) == 31
        load(conn)
        before = _content(conn)
    with closing(db.migrate_database(path)) as conn:
        assert _content(conn) == before
        conn.execute('CREATE TABLE unexpected(x)')
        with pytest.raises(RuntimeError, match='unexpected'):
            db.check_ready(conn)


def test_company_lookup_does_not_walk_every_finished_run(tmp_path):
    def steps(companies):
        path = tmp_path / f'{companies}.db'
        with closing(db.migrate_database(path)) as conn, db.transaction(conn):
            for i in range(1, companies * 3 + 1):
                code = f'{600000 + i % companies}'
                conn.execute("INSERT INTO runs(id,kind,code,status,created_at,intent) VALUES(?,'research',?,'done','2026-01-01','batch_screen')", (i, code))
                conn.execute("INSERT INTO reports(run_id,code,period,passed,created_at,body) VALUES(?,?,'2025-12-31',1,'2026-01-01','{}')", (i, code))
        with closing(db.migrate_database(path)) as conn:
            count = 0

            def tick():
                nonlocal count
                count += 1
            conn.set_progress_handler(tick, 1)
            assert conn.execute(research_queries.LATEST_FORMAL_REPORT_ID, ('600001',)).fetchone()
            return count

    assert steps(200) < steps(20) * 2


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


@pytest.mark.parametrize("report_id", [5, 37, 143])
def test_save_report_writes_coverage(tmp_path, report_id):
    conn = db.migrate_database(tmp_path / "app.db")
    report = next(record["report"] for record in RECORDS if record["report"]["id"] == report_id)
    changes = conn.total_changes
    run = db.create_run(conn, report["code"])
    assert conn.total_changes - changes == 1  # No derived UPDATE for a queued run without identity.
    body = {k: v for k, v in report["body"].items() if k not in (
        "material_sha256", "replay_of", "review_binding", "business", "financial", "methods")}
    if "sources" in body:
        body["sources"] = {k: v | {"read_pages": v["pages"]} for k, v in body["sources"].items()}
    db.save_report(conn, run, report["code"], report["name"], report["period"], report["passed"],
                   report["verdict"], body | {"schema_version": 3, "judgment": model_profile.judgment_identity()})
    assert_derived(conn)
    assert conn.execute("SELECT coverage FROM reports").fetchone()[0] == "2026-06-30"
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
    with closing(db.migrate_database(tmp_path / "app.db")) as conn:
        with pytest.raises(TypeError, match="run_request"):
            db.create_run(conn, doc.code, run_request={"intent": "user_question"})
        for retired in ("price", "diagnostic", "feedback"):
            with pytest.raises(ValidationError):
                adapter.validate_python({"intent": retired})
        for intent, payload in (
            ("user_question", {"holdings_context": True}), ("continuation", {"parent_report_id": 7}),
            ("capital_followup", {"question": "经营现金流是否改善？"}), ("event_review", {"events": [event]}),
            ("batch_screen", {}), ("blind_second_check", {}), ("discovery_screen", {"events": [event]}),
        ):
            request = adapter.validate_python(payload | {"intent": intent})
            run = db.create_run(conn, doc.code, **request.db_fields())
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            assert row["kind"] == "research"
            assert row["intent"] == intent and json.loads(row["request"]) == payload
            assert row["parent_report_id"] == payload.get("parent_report_id")
            assert not row["is_feedback"]
            assert report.stored_run_request(intent, json.loads(row["request"])) == request
            if intent in {"batch_screen", "blind_second_check", "discovery_screen", "event_review"}:
                for key in ("holdings_context", "holdings_snapshot", "question", "parent_report_id", "feedback"):
                    with pytest.raises(ValidationError, match="extra_forbidden"):
                        adapter.validate_python(request.model_dump() | {key: None})
            if intent in {"batch_screen", "blind_second_check", "discovery_screen"}:
                with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
                    conn.execute("UPDATE runs SET request=json_set(request,'$.holdings_context',0) WHERE id=?", (run,))
