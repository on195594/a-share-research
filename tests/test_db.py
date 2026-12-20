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

from a_share_research import db, integrity, model_profile, research_queries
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
        with pytest.raises(RuntimeError, match='低于受支持的 v32 基线'):
            operation(path)
        assert path.read_bytes() == before


def _content(conn):
    """Everything stored except the planner statistics each migration refreshes."""
    return [line for line in conn.iterdump() if 'sqlite_stat' not in line]


def test_baseline_inventory_and_idempotence(tmp_path):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        assert db.check_ready(conn) == db.SCHEMA_VERSION
        assert len(db.REQUIRED_TABLES) == 30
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


def test_baseline_schema_v32_sha256():
    assert hashlib.sha256(db.BASELINE_SCHEMA_V32.encode()).hexdigest() == (
        "88b1a6cbbf3cff49b8c8ad092a29266ea9ecec4dd443344b81dfd8a4901d45f7"
    )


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


def test_v33_backfills_all_key_shapes_and_is_reentrant(tmp_path):
    from a_share_research import capital_recommendations as cap_rec

    path = tmp_path / "v32.db"
    with closing(sqlite3.connect(path)) as legacy:
        legacy.executescript(db.BASELINE_SCHEMA_V32 + "\nPRAGMA user_version = 32;\n")
        legacy.execute("INSERT INTO api_keys(id,name,token_hash,created_at,role) VALUES (1,'owner','h','2026-11-27T15:00:00+08:00','owner')")
        legacy.execute("INSERT INTO policy_versions(identity,policy,created_at,created_by,manifest) VALUES ('policy:v33','v0','2026-11-27T15:00:00+08:00',1,'{}')")
        legacy.execute("INSERT INTO policy_activations(id,policy,activated_at,activated_by,identity) VALUES (1,'v0','2026-11-27T15:00:00+08:00','local','policy:v33')")
        cases = [
            ("capital:pool:2026-11-27", "pool", "2026-11-27", None),
            ("capital-base:pool#v1:2026-11-27", "pool#v1", "2026-11-27", None),
            ("capital:pool#v1:2026-11-27", "pool", "2026-11-27", 1),
            ("capital:pool#v2:2026-11-27", "pool", "2026-11-27", 2),
            ("capital:pool:2026-11-28", "pool", "2026-11-28", None),
        ]
        for idx, (request_id, scope, _day, _version) in enumerate(cases, start=1):
            snap = json.dumps({"account_scope": scope, "identity": "policy:v33", "activation_id": 1})
            legacy.execute(
                "INSERT INTO capital_recommendations(id,request_id,created_at,created_by,content_hash,snapshot,proposal,ruling) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (idx, request_id, "2026-11-27T15:30:00+08:00", 1, f"hash-{idx}", snap, '{"decision":"keep"}', '{"legs":[]}'),
            )
            legacy.execute(
                "INSERT INTO capital_decision_tasks(id,request_id,created_by,created_at,status,recommendation_id,calls) "
                "VALUES (?,?,1,'2026-11-27T15:25:00+08:00','done',?,'[]')",
                (idx, request_id, idx),
            )
        legacy.commit()

    with closing(db.migrate_database(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert db.check_ready(conn) == db.SCHEMA_VERSION

        for table, scope_col in (("capital_decision_tasks", "scope"), ("capital_recommendations", "account_scope")):
            rows = [
                (r["request_id"], r[scope_col], r["close_day"], r["ledger_version"])
                for r in conn.execute(f"SELECT request_id, {scope_col}, close_day, ledger_version FROM {table} ORDER BY id")
            ]
            assert rows == cases

        # Column-based latest_task and LATEST_PER_CLOSE_DAY queries work across all key shapes.
        base_task = cap_rec.latest_task(conn, "pool#v1")
        assert (base_task["request_id"], base_task["scope"], base_task["close_day"], base_task["ledger_version"]) == (
            "capital-base:pool#v1:2026-11-27", "pool#v1", "2026-11-27", None,
        )
        rerun_task = cap_rec.latest_task(conn, "pool", "2026-11-27")
        assert (rerun_task["request_id"], rerun_task["scope"], rerun_task["close_day"], rerun_task["ledger_version"]) == (
            "capital:pool#v2:2026-11-27", "pool", "2026-11-27", 2,
        )
        latest_recs = [
            (r["id"], r["account_scope"], r["close_day"], r["ledger_version"])
            for r in conn.execute(
                f"SELECT r.id, r.account_scope, r.close_day, r.ledger_version FROM capital_recommendations r "
                f"WHERE {cap_rec.LATEST_PER_CLOSE_DAY} ORDER BY r.id"
            )
        ]
        assert latest_recs == [
            (2, "pool#v1", "2026-11-27", None),
            (4, "pool", "2026-11-27", 2),
            (5, "pool", "2026-11-28", None),
        ]

        # Schema objects match a fresh empty DB migrated directly to current schema (including append-only trigger SQL).
        with closing(db.migrate_database(Path(":memory:"))) as fresh:
            objects = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            assert [tuple(r) for r in conn.execute(objects)] == [tuple(r) for r in fresh.execute(objects)]

        # Append-only trigger on capital_recommendations remains enforced after backfill.
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE capital_recommendations SET close_day='2026-11-29' WHERE id=1")

        # Re-entrancy: both migrate() and direct invocation of v33 migration are no-ops.
        before = list(conn.iterdump())
        changes_before = conn.total_changes
        db.POST_BASELINE_MIGRATIONS[0](conn)
        assert conn.total_changes == changes_before
        assert list(conn.iterdump()) == before

        conn.execute("PRAGMA user_version = 32")
        db.migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert conn.total_changes == changes_before
        assert list(conn.iterdump()) == before

    with closing(db.migrate_database(path)) as reopened:
        assert reopened.total_changes == 0
        assert list(reopened.iterdump()) == before


@pytest.mark.parametrize("table", ["capital_decision_tasks", "capital_recommendations"])
def test_v33_rejects_unparseable_legacy_request_id(tmp_path, table):
    path = tmp_path / "broken_v32.db"
    with closing(sqlite3.connect(path)) as legacy:
        legacy.executescript(db.BASELINE_SCHEMA_V32 + "\nPRAGMA user_version = 32;\n")
        legacy.execute("INSERT INTO api_keys(id,name,token_hash,created_at,role) VALUES (1,'owner','h','2026-11-27T15:00:00+08:00','owner')")
        if table == "capital_decision_tasks":
            legacy.execute(
                "INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls) "
                "VALUES ('invalid-key',1,'2026-11-27T15:25:00+08:00','queued','[]')"
            )
        else:
            legacy.execute("INSERT INTO policy_versions(identity,policy,created_at,created_by,manifest) VALUES ('policy:v33','v0','2026-11-27T15:00:00+08:00',1,'{}')")
            legacy.execute("INSERT INTO policy_activations(id,policy,activated_at,activated_by,identity) VALUES (1,'v0','2026-11-27T15:00:00+08:00','local','policy:v33')")
            snap = json.dumps({"account_scope": "pool", "identity": "policy:v33", "activation_id": 1})
            legacy.execute(
                "INSERT INTO capital_recommendations(request_id,created_at,created_by,content_hash,snapshot,proposal,ruling) "
                "VALUES ('invalid-key','2026-11-27T15:30:00+08:00',1,'h',?,?,?)",
                (snap, '{"decision":"keep"}', '{"legs":[]}'),
            )
        legacy.commit()
    with pytest.raises(RuntimeError, match="v33 迁移无法解析"):
        db.migrate_database(path)
    with closing(sqlite3.connect(path)) as after:
        assert after.execute("PRAGMA user_version").fetchone()[0] == 32


def test_v34_drops_prices_and_subscriptions_preserving_price_runs(tmp_path):
    path = tmp_path / "v33.db"
    with closing(sqlite3.connect(path)) as legacy:
        legacy.executescript(db.BASELINE_SCHEMA_V32)
        db._migrate_v33(legacy)
        legacy.execute("PRAGMA user_version = 33")
        run_id = legacy.execute(
            "INSERT INTO runs(request_id,kind,code,name,status,created_at,intent,request)"
            " VALUES ('legacy-price-1','price','603606.SH','东方电缆','done','2026-11-13T15:00:00+08:00','price','{}')"
        ).lastrowid
        legacy.execute(
            "INSERT INTO prices(run_id,code,name,as_of,expires,body,created_at)"
            " VALUES (?,'603606.SH','东方电缆','2026-11-13','2026-11-20','{}','2026-11-13T15:00:00+08:00')",
            (run_id,),
        )
        legacy.execute(
            "INSERT INTO subscriptions(code,added_at) VALUES ('603606.SH','2026-11-13T15:00:00+08:00')"
        )
        legacy.commit()

    with closing(db.migrate_database(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert db.check_ready(conn) == db.SCHEMA_VERSION

        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert {"prices", "subscriptions", "prices_by_code", "prices_by_company_id"}.isdisjoint(names)

        preserved = conn.execute("SELECT id, kind, intent, code, status FROM runs WHERE id=?", (run_id,)).fetchone()
        assert tuple(preserved) == (run_id, "price", "price", "603606.SH", "done")

        # Schema objects match a fresh empty DB migrated directly to current schema.
        with closing(db.migrate_database(Path(":memory:"))) as fresh:
            objects = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            assert [tuple(r) for r in conn.execute(objects)] == [tuple(r) for r in fresh.execute(objects)]

        # Re-entrancy: both migrate() and direct invocation of v34 migration are no-ops.
        before = list(conn.iterdump())
        changes_before = conn.total_changes
        db.POST_BASELINE_MIGRATIONS[1](conn)
        assert conn.total_changes == changes_before
        assert list(conn.iterdump()) == before

        conn.execute("PRAGMA user_version = 33")
        db.migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert conn.total_changes == changes_before
        assert list(conn.iterdump()) == before

    problems, _ = integrity.check(path, tmp_path / "pdf")
    assert problems == []


def _seed_v34_database(path: Path) -> tuple[list[tuple], list[tuple]]:
    with closing(sqlite3.connect(path)) as legacy:
        legacy.execute("PRAGMA journal_mode=WAL")
        legacy.executescript(db.BASELINE_SCHEMA_V32)
        db._migrate_v33(legacy)
        db._migrate_v34(legacy)
        legacy.execute("PRAGMA user_version = 34")
        normal_run = legacy.execute(
            "INSERT INTO runs(id,request_id,kind,code,name,status,created_at,intent,identity,request)"
            " VALUES (1,'normal-1','research','603606.SH','东方电缆','done','2026-11-13T15:00:00+08:00',"
            " 'user_question','{\"replay_of\":null}','{}')"
        ).lastrowid
        replay_run = legacy.execute(
            "INSERT INTO runs(id,request_id,kind,code,name,status,created_at,intent,identity,request)"
            " VALUES (7,'replay-7','research','603606.SH','东方电缆','done','2026-11-14T15:00:00+08:00',"
            " 'continuation','{\"replay_of\":1}','{}')"
        ).lastrowid
        assert legacy.execute("SELECT replay_of FROM runs WHERE id=?", (replay_run,)).fetchone()[0] == 1

        block_sha = "a" * 64
        legacy.execute("INSERT INTO prompt_blocks(sha256,text) VALUES (?,?)", (block_sha, "B" * 300_000))
        calls_rows = [
            (10, normal_run, "explore", '{"input":100,"output":20}', 12.5, None,
             "2026-11-13T15:01:00+08:00", '{"actual":{"model":"m1"}}'),
            (25, normal_run, "review", '{"input":50,"output":10}', 3.25, "timeout",
             "2026-11-13T15:02:00+08:00", '{"stop_reason":"error"}'),
            (40, replay_run, "author", None, 0.5, None,
             "2026-11-14T15:01:00+08:00", None),
        ]
        legacy.execute(
            "INSERT INTO calls(id,run_id,step,usage,seconds,error,created_at,identity,prompt_base,prompt_block,response,prompt)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (*calls_rows[0], None, block_sha, "R" * 100_000, "P" * 200_000),
        )
        legacy.execute(
            "INSERT INTO calls(id,run_id,step,usage,seconds,error,created_at,identity,prompt_base,prompt_block,response,prompt)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (*calls_rows[1], 10, block_sha, "R" * 100_000, "P" * 200_000),
        )
        legacy.execute(
            "INSERT INTO calls(id,run_id,step,usage,seconds,error,created_at,identity,prompt_base,prompt_block,response,prompt)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (*calls_rows[2], 25, None, None, "P" * 100_000),
        )
        legacy.commit()
        legacy.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    return [(normal_run, None), (replay_run, 1)], calls_rows


def test_v35_drops_prompt_storage_and_replay_triggers_and_vacuums_once(tmp_path):
    path = tmp_path / "v34.db"
    expected_runs, expected_calls = _seed_v34_database(path)
    before_size = path.stat().st_size
    assert before_size > 500_000

    # Exercise the CLI entry point used by both manual ops and deploy.py.
    result = subprocess.run(
        [sys.executable, "-m", "a_share_research.db", "migrate", "--database", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["schema_version"] == db.SCHEMA_VERSION
    assert path.stat().st_size < before_size // 2

    with closing(db.open(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert db.check_ready(conn) == db.SCHEMA_VERSION
        assert [tuple(r) for r in conn.execute("PRAGMA integrity_check")] == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0

        assert [row[1] for row in conn.execute("PRAGMA table_info(calls)")] == [
            "id", "run_id", "step", "usage", "seconds", "error", "created_at", "identity",
        ]
        actual_calls = [tuple(row) for row in conn.execute("SELECT * FROM calls ORDER BY id")]
        assert actual_calls == expected_calls

        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert {"prompt_blocks", "runs_replay_of_ai", "runs_replay_of_au"}.isdisjoint(names)
        assert {"calls_by_run", "runs_by_replay_of"} <= names

        actual_runs = [tuple(row) for row in conn.execute("SELECT id, replay_of FROM runs ORDER BY id")]
        assert actual_runs == expected_runs

        # Schema objects match a fresh empty DB migrated directly to current schema.
        with closing(db.migrate_database(Path(":memory:"))) as fresh:
            objects = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            assert [tuple(r) for r in conn.execute(objects)] == [tuple(r) for r in fresh.execute(objects)]

        # Re-entrancy: migrating an already-v35 DB is a no-op and does not re-run VACUUM.
        before = list(conn.iterdump())
        changes_before = conn.total_changes
        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        try:
            db.migrate(conn)
        finally:
            conn.set_trace_callback(None)
        assert conn.total_changes == changes_before
        assert list(conn.iterdump()) == before
        assert not any("VACUUM" in sql.upper() for sql in traced)

        # Direct re-invocation of _migrate_v35 is also a no-op.
        db._migrate_v35(conn)
        assert conn.total_changes == changes_before
        assert list(conn.iterdump()) == before

    with closing(db.migrate_database(path)) as reopened:
        assert reopened.total_changes == 0
        assert list(reopened.iterdump()) == before

    problems, counts = integrity.check(path, tmp_path / "pdf")
    assert problems == [] and counts["calls"] == 3


def test_v36_preserves_frozen_documents_and_parent_links_without_digests(tmp_path):
    path = tmp_path / 'legacy.db'
    with closing(sqlite3.connect(path)) as old:
        old.executescript(db.BASELINE_SCHEMA_V32)
        db._migrate_v33(old)
        db._migrate_v34(old)
        db._migrate_v35(old)
        old.execute('PRAGMA user_version = 35')
        old.execute("INSERT INTO policy_versions VALUES ('policy:1','v0','now',1,'{}')")
        old.execute("INSERT INTO policy_activations(id,policy,activated_at,activated_by,identity) "
                    "VALUES (1,'v0','now','owner','policy:1')")
        docs = ('{"account_scope":"real","identity":"policy:1","activation_id":1}', '{"decision":"keep"}', '{"legs":[]}')
        old.execute("INSERT INTO capital_recommendations(request_id,created_at,created_by,content_hash,snapshot,proposal,ruling) "
                    "VALUES ('request','now',1,'old',?,?,?)", docs)
        child = dict(monitor_evaluation=dict(id=1, input_hash='i', result_hash='r'), proposal=dict(shares=100))
        old.executemany("INSERT INTO policy_evaluations(identity,created_at,created_by,request_id,input,result) "
                        "VALUES ('policy:1','now',1,?,?,'{}')", [('parent', '{}'), ('derived', json.dumps(child))])
        old.commit()
    with closing(db.migrate_database(path)) as conn:
        assert 'content_hash' not in {r[1] for r in conn.execute('PRAGMA table_info(capital_recommendations)')}
        assert tuple(conn.execute('SELECT snapshot,proposal,ruling FROM capital_recommendations').fetchone()) == docs
        assert json.loads(conn.execute('SELECT input FROM policy_evaluations WHERE id=2').fetchone()[0]) == (
            child | dict(monitor_evaluation=dict(id=1)))
        for sql in ("UPDATE policy_evaluations SET result='{}' WHERE id=2",
                    "INSERT OR REPLACE INTO policy_evaluations SELECT * FROM policy_evaluations WHERE id=1"):
            with pytest.raises(sqlite3.IntegrityError, match='append-only'):
                conn.execute(sql)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_v40_keeps_only_alerting_stop_receipts(tmp_path):
    path = tmp_path / 'legacy.db'
    with closing(db.migrate_database(path)):
        pass
    with closing(sqlite3.connect(path)) as old:
        old.execute('PRAGMA user_version = 39')
        old.execute("INSERT INTO api_keys(id,name,token_hash,created_at,role) VALUES (1,'a','h','now','assistant')")
        old.execute("INSERT INTO policy_versions VALUES ('policy:1','v0','now',1,'{}')")
        old.execute("INSERT INTO policy_activations(id,policy,activated_at,activated_by,identity) "
                    "VALUES (1,'v0','now','owner','policy:1')")
        rows = [('quiet', 'policy.stop_alert', 'no_alerts'), ('closed', 'policy.stop_alert', 'outside_session'),
                ('alert', 'policy.stop_alert', 'alerts'), ('monitor', 'policy.monitor', 'no_alerts')]
        for request_id, action, status in rows:
            old.execute("INSERT INTO policy_evaluations(identity,activation_id,created_at,created_by,request_id,input,"
                        "result,capture_context) VALUES ('policy:1',1,'now',1,?,'{}',?,?)",
                        (request_id, json.dumps(dict(status=status)), json.dumps(dict(request=dict(action=action)))))
        old.executemany("INSERT INTO scheduled_runs(principal_key_id,job,slot,status,evaluation_id,created_at) "
                        "VALUES (1,'stop_alert',?,'acked',?,'now')", [('s1', 1), ('s2', 3)])
        old.commit()
    with closing(db.migrate_database(path)) as conn:
        assert [r[0] for r in conn.execute('SELECT request_id FROM policy_evaluations ORDER BY id')] == ['alert', 'monitor']
        assert [tuple(r) for r in conn.execute('SELECT slot,evaluation_id FROM scheduled_runs ORDER BY slot')] == [
            ('s1', None), ('s2', 3)]
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute('DELETE FROM policy_evaluations WHERE id=3')
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def _v40_with_cost_book(path, *, cost_version=3):
    with closing(sqlite3.connect(path)) as old:
        old.executescript(db.BASELINE_SCHEMA_V32)
        for upgrade in db.POST_BASELINE_MIGRATIONS[:8]:
            upgrade(old)
        old.execute('PRAGMA user_version = 40')
        old.execute("INSERT INTO account_books(account_id,version,opened_at,created_at,opening_evidence,tolerance,opening,"
                    "projection) VALUES ('a',3,'2026-11-01','now','e','0','{}','{\"cash\":\"1\"}')")
        old.execute("INSERT INTO account_position_books VALUES ('a',?,'cost-at','[\"h\"]','[{\"code\":\"600001\"}]',"
                    "'{\"cycles\":[]}')", (cost_version,))
        old.commit()


def test_v41_moves_the_cost_book_onto_the_account_row(tmp_path):
    path = tmp_path / 'legacy.db'
    _v40_with_cost_book(path)
    with closing(db.migrate_database(path)) as conn:
        row = conn.execute('SELECT version,projection,cost_opened_at,cost_evidence,cost_basis,cost_projection '
                           'FROM account_books').fetchone()
        assert tuple(row) == (3, '{"cash":"1"}', 'cost-at', '["h"]', '[{"code":"600001"}]', '{"cycles":[]}')
        for sql in ("UPDATE account_books SET cost_basis='[]'", 'DELETE FROM account_books'):
            with pytest.raises(sqlite3.IntegrityError, match='immutable'):
                conn.execute(sql)
        conn.execute("UPDATE account_books SET version=4, cost_projection='{\"cycles\":[1]}'")


def test_v41_refuses_a_cost_book_out_of_step_and_rolls_back(tmp_path):
    path = tmp_path / 'legacy.db'
    _v40_with_cost_book(path, cost_version=2)
    with pytest.raises(RuntimeError, match='成本账本与账户版本不一致'):
        db.migrate_database(path)
    with closing(sqlite3.connect(path)) as after:
        assert after.execute('PRAGMA user_version').fetchone()[0] == 40
        assert after.execute('SELECT version FROM account_position_books').fetchone()[0] == 2
        assert 'cost_basis' not in {r[1] for r in after.execute('PRAGMA table_info(account_books)')}


def test_v42_drops_the_retired_cost_version_from_receipt_sources(tmp_path):
    # Evaluation 1 is shaped like the monitor receipts frozen before v41; evaluation 2 has no source.
    path = tmp_path / 'legacy.db'
    with closing(db.migrate_database(path)):
        pass
    source = dict(account_id='a', account_scope='real', account_version=10, last_observation_id=3, analysis_versions={})
    with closing(sqlite3.connect(path)) as old:
        old.execute('PRAGMA user_version = 41')
        old.execute("INSERT INTO policy_versions VALUES ('policy:1','v0','now',1,'{}')")
        old.execute("INSERT INTO policy_activations(id,policy,activated_at,activated_by,identity) "
                    "VALUES (1,'v0','now','owner','policy:1')")
        old.executemany("INSERT INTO policy_evaluations(identity,activation_id,created_at,created_by,request_id,input,"
                        "result,capture_context) VALUES ('policy:1',1,'now',1,?,'{}','{}',?)",
                        [('r1', json.dumps(dict(source=source | dict(position_version=10), request={}))),
                         ('r2', json.dumps(dict(request={})))])
        old.commit()
    with closing(db.migrate_database(path)) as conn:
        contexts = [json.loads(r[0]) for r in conn.execute('SELECT capture_context FROM policy_evaluations ORDER BY id')]
        assert contexts == [dict(source=source, request={}), dict(request={})]
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute("UPDATE policy_evaluations SET result='{}'")


def _v42_with_scan_deliveries(path, *, copied_id):
    with closing(db.migrate_database(path)):
        pass
    with closing(sqlite3.connect(path)) as old:
        old.execute('PRAGMA user_version = 42')
        old.execute("INSERT INTO api_keys(id,name,token_hash,created_at,role,kind) VALUES (1,'h','x','now','owner','pat')")
        old.execute("INSERT INTO scans(id,status,requested_at,summary) VALUES (7,'done','now','{\"notify\":[]}')")
        rows = [(1, 'advisor_scan', '2026-12-16', 7, json.dumps(dict(scan=dict(id=copied_id, summary={}), held_codes=['600001'],
                                                                      holding_note='', opportunities=[]))),
                (2, 'advisor_weekly', '2026-W50', None, json.dumps(dict(weekly={}, opportunity_costs=[]))),
                (3, 'monthly_status', '2026-12', None, '{}')]
        old.executemany("INSERT INTO scheduled_runs(id,principal_key_id,job,slot,status,created_at,scan_id,result) "
                        "VALUES (?,1,?,?,'acked','now',?,?)", rows)
        old.commit()


def test_v43_keeps_only_the_scan_reference_and_drops_retired_jobs(tmp_path):
    path = tmp_path / 'legacy.db'
    _v42_with_scan_deliveries(path, copied_id=7)
    with closing(db.migrate_database(path)) as conn:
        rows = {r[0]: (r[1], json.loads(r[2])) for r in conn.execute('SELECT job,scan_id,result FROM scheduled_runs')}
        assert rows == {'advisor_scan': (7, dict(held_codes=['600001'], holding_note='', opportunities=[])),
                        'advisor_weekly': (None, dict(weekly={}, opportunity_costs=[]))}


def test_v43_refuses_a_copy_of_another_scan_and_rolls_back(tmp_path):
    path = tmp_path / 'legacy.db'
    _v42_with_scan_deliveries(path, copied_id=8)
    with pytest.raises(RuntimeError, match='扫描推送记录与扫描编号不一致'):
        db.migrate_database(path)
    with closing(sqlite3.connect(path)) as after:
        assert after.execute('PRAGMA user_version').fetchone()[0] == 42
        assert after.execute('SELECT count(*) FROM scheduled_runs').fetchone()[0] == 3


def test_v35_rejects_broken_calls_run_id_foreign_key_and_rolls_back(tmp_path):
    path = tmp_path / "broken_v34.db"
    _seed_v34_database(path)
    with closing(sqlite3.connect(path)) as legacy:
        legacy.execute("PRAGMA foreign_keys=OFF")
        legacy.execute("UPDATE calls SET run_id = 9999 WHERE id = 10")
        legacy.commit()
    with pytest.raises(RuntimeError, match="v35 迁移 calls 外键校验失败"):
        db.migrate_database(path)
    with closing(sqlite3.connect(path)) as after:
        assert after.execute("PRAGMA user_version").fetchone()[0] == 34
        assert "prompt_blocks" in {row[0] for row in after.execute("SELECT name FROM sqlite_master")}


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
def test_save_report_writes_coverage_with_the_backfill_expression(tmp_path, report_id):
    conn = db.migrate_database(tmp_path / "app.db")
    report = next(record["report"] for record in RECORDS if record["report"]["id"] == report_id)
    changes = conn.total_changes
    run = db.create_run(conn, report["code"])
    assert conn.total_changes - changes == 1  # No derived UPDATE for a queued run without identity.
    body = {k: v for k, v in report["body"].items() if k not in (
        "material_sha256", "review_binding", "business", "financial", "methods")}
    if "sources" in body:
        body["sources"] = {k: v | {"read_pages": v["pages"]} for k, v in body["sources"].items()}
    db.save_report(conn, run, report["code"], report["name"], report["period"], report["passed"],
                   report["verdict"], body | {"schema_version": 3, "judgment": model_profile.judgment_identity()})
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
                       report["verdict"], report["body"] | {"schema_version": 3, "judgment": model_profile.judgment_identity()})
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
