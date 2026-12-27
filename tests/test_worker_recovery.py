"""Real SQLite restart transitions and fresh gathering, without model calls."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime
import json
import sqlite3
import sys
from threading import Barrier
from unittest.mock import Mock

import pytest

from a_share_research import api_keys, consensus_backfill, db, event_discovery, fast_admission, research, scans, screening, service, worker
from support.batches import groups
from support.continuation import RECORDS
from support.market_replay import DATA
from support.reports import MATERIAL
from support.scans import CapturedSources, enqueue_scan


def _legacy_run(conn, code, kind, request_id=None, *, status="queued"):
    return conn.execute(
        "INSERT INTO runs(kind,intent,code,request_id,status,created_at,request) VALUES (?,?,?,?,?,?,'{}')",
        (kind, kind, code, request_id, status, db.now()),
    ).lastrowid


@pytest.fixture
def conn():
    with closing(db.migrate_database()) as connection:
        yield connection


def interrupted(conn):
    record = next(r for r in RECORDS if r["run"]["request_id"] and r["run"]["request"])
    run_id = db.create_run(conn, MATERIAL.code, request_id=record["run"]["request_id"], status="running")
    request = deepcopy(record["run"]["request"])
    db.update_run(conn, run_id, request=json.dumps(request), step="explore", started_at=record["report"]["created_at"])
    return run_id, request


def row(conn, run_id):
    return dict(conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())


def test_internal_valuation_error_fails_instead_of_publishing_empty_prices(conn, monkeypatch):
    from support import memos

    run_id = db.create_run(conn, MATERIAL.code)
    monkeypatch.setattr(research, 'gather', lambda code: deepcopy(MATERIAL))
    broken = Mock(side_effect=TypeError('not-for-output'))

    def reviewed(session):
        memos.reviewed(session)
        monkeypatch.setattr(research.valuation, 'compute', broken)

    monkeypatch.setattr(research.runner_process, 'run_research', reviewed)
    research.execute(conn, run_id)
    assert broken.called
    failed = row(conn, run_id)
    assert failed['status'] == 'failed' and 'not-for-output' not in failed['error'] + failed['identity']
    assert json.loads(failed['identity'])['failure']['category'] == 'pipeline_error'
    assert not conn.execute('SELECT 1 FROM reports WHERE run_id=?', (run_id,)).fetchone()


def test_first_restart_requeues_once_and_preserves_request_and_material(conn):
    run_id, _ = interrupted(conn)
    db.save_material(conn, run_id, MATERIAL.snapshot())
    before = row(conn, run_id)
    worker.recover(conn)
    resumed = row(conn, run_id)
    assert resumed["status"] == "queued" and resumed["step"] == "resumed"
    assert resumed["error"] == "服务重启后自动恢复" and resumed["finished_at"] is None
    assert all(resumed[k] == before[k] for k in ("request", "material", "started_at", "request_id", "identity"))
    # Another restart before dispatch must not consume a second attempt.
    worker.recover(conn)
    assert row(conn, run_id) == resumed
    db.update_run(conn, run_id, status="running", step="review")
    worker.recover(conn)
    failed = row(conn, run_id)
    assert failed["status"] == "failed" and failed["step"] is None and failed["finished_at"]
    assert failed["error"] == "研究中断（已自动恢复仍未完成，请重新开始）"
    assert failed["material"] == before["material"]
    assert failed["request"] == before["request"]
    worker.recover(conn)
    assert row(conn, run_id) == failed


@pytest.mark.parametrize("request_json", [None, "null"])
def test_legacy_null_requests_also_have_one_attempt(conn, request_json):
    run_id = db.create_run(conn, MATERIAL.code, request_id="recovery", status="running")
    db.update_run(conn, run_id, request=request_json)
    worker.recover(conn, "slow")
    assert row(conn, run_id)["request"] == request_json
    assert row(conn, run_id)["error"] == "服务重启后自动恢复"
    db.update_run(conn, run_id, status="running")
    worker.recover(conn, "slow")
    assert row(conn, run_id)["status"] == "failed"
    assert row(conn, run_id)["request"] == request_json


def test_requeue_and_attempt_marker_commit_together(conn):
    run_id, _ = interrupted(conn)
    before = row(conn, run_id)
    conn.execute("CREATE TRIGGER reject_resume BEFORE UPDATE OF status ON runs "
                 "BEGIN SELECT RAISE(ABORT, 'interrupted write'); END")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted write"):
        worker.recover(conn)
    assert row(conn, run_id) == before


def capital_task(conn, status):
    token = api_keys.create(conn, "worker test")
    principal = api_keys.authenticate(conn, token)
    conn.execute("""INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls)
                    VALUES(?,?,?,?,'[]')""",
                 ("capital:worker-test:2026-11-27", principal.key_id, db.now(), status))


@pytest.mark.parametrize("lane", worker.LANES)
def test_recovery_only_changes_owned_work(conn, lane):
    research_run = db.create_run(conn, MATERIAL.code, "research", status="running")
    legacy = [_legacy_run(conn, MATERIAL.code, kind, kind, status="running") for kind in ("price", "diagnostic")]
    cli = [db.create_run(conn, MATERIAL.code, status="running"),
           _legacy_run(conn, MATERIAL.code, "price", status="running")]
    untouched = [*cli, *legacy, *([research_run] if lane == "fast" else [])]
    before = [row(conn, run) for run in untouched]
    capital_task(conn, "running")
    scan = enqueue_scan(conn)
    conn.execute("UPDATE scans SET status='running' WHERE id=?", (scan,))
    batch = service.create_batch(conn, "recovery-batch")
    db.update_batch(conn, batch, status="screening")

    worker.recover(conn, lane)
    assert [row(conn, run) for run in untouched] == before
    decision = tuple(conn.execute("SELECT status,error FROM capital_decision_tasks").fetchone())
    scan_status = conn.execute("SELECT status FROM scans").fetchone()[0]
    batch_status = conn.execute("SELECT status FROM batches").fetchone()[0]
    if lane == "fast":
        assert decision == ("failed", "服务重启，资金决定中断")
        assert (scan_status, batch_status) == ("running", "screening")
    else:
        resumed = row(conn, research_run)
        assert (resumed["status"], resumed["error"]) == ("queued", db.AUTO_RESUME_ERROR)
        assert decision == ("running", None)
        assert (scan_status, batch_status) == ("failed", "failed")


def test_concurrent_claims_are_unique_and_skip_legacy_kinds(conn):
    expected = db.create_run(conn, MATERIAL.code, "research")
    legacy = [_legacy_run(conn, MATERIAL.code, kind, kind) for kind in ("price", "diagnostic")]
    start = Barrier(4)

    def claim(_):
        with closing(db.migrate_database()) as other:
            start.wait(timeout=10)
            claimed = worker.claim_run(other, "research")
            return tuple(claimed) if claimed else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(claim, range(4)))
    assert claims.count((expected, "research")) == 1 and claims.count(None) == 3
    claimed = row(conn, expected)
    assert claimed["status"] == "running" and claimed["started_at"]
    assert [row(conn, run)["status"] for run in legacy] == ["queued", "queued"]


def test_paused_lane_recovers_and_resumes_without_replaying(conn):
    capital_task(conn, "running")
    worker.main(["--pause", "capital"])
    worker.recover(conn, "fast")
    assert conn.execute("SELECT status FROM capital_decision_tasks").fetchone()[0] == "failed"
    with pytest.raises(service.RequestError, match="暂停"):
        fast_admission.require(conn, "capital")
    worker.main(["--resume", "capital"])
    fast_admission.require(conn, "capital")
    assert not conn.execute("SELECT 1 FROM fast_task_activity").fetchone()


def test_slow_lane_processes_scan_then_batch(conn, monkeypatch):
    scan = enqueue_scan(conn)
    batch = service.create_batch(conn, "scan-then-batch")
    monkeypatch.setattr(scans, "MarketSources", CapturedSources)
    capture = json.loads((DATA / "batch-candidate-matrix.json").read_text())
    monkeypatch.setattr(screening, "screen", lambda *, rule: {"groups": groups(capture["rows"], small=[])})

    assert worker.run_once(conn, "slow")
    assert conn.execute("SELECT status FROM scans WHERE id=?", (scan,)).fetchone()[0] == "done"
    assert conn.execute("SELECT status FROM batches WHERE id=?", (batch,)).fetchone()[0] == "queued"
    assert worker.run_once(conn, "slow")
    assert conn.execute("SELECT status FROM batches WHERE id=?", (batch,)).fetchone()[0] == "frozen"


def test_slow_lane_runs_a_queued_scan_before_waiting_research(conn, monkeypatch):
    waiting = [db.create_run(conn, MATERIAL.code, request_id=f"waiting-{i}") for i in range(2)]
    scan = enqueue_scan(conn)
    monkeypatch.setattr(scans, "MarketSources", CapturedSources)
    executed = []
    monkeypatch.setattr(worker, "execute_research", lambda _conn, run_id: executed.append(run_id))

    assert worker.run_once(conn, "slow")
    assert conn.execute("SELECT status FROM scans WHERE id=?", (scan,)).fetchone()[0] == "done"
    assert not executed and {row(conn, run)["status"] for run in waiting} == {"queued"}
    assert worker.run_once(conn, "slow") and executed == waiting[:1]


def test_slow_lane_skips_event_discovery_in_scan_window_and_runs_when_idle(conn, monkeypatch):
    monkeypatch.setattr(consensus_backfill, "tick", lambda: False)
    calls = []
    monkeypatch.setattr(event_discovery, "tick", lambda connection: calls.append(connection) or True)

    class FrozenClock:
        def __init__(self, hour):
            self.hour = hour

        def now(self, tz=None):
            return datetime(2026, 12, 2, self.hour, 30, tzinfo=tz)

    monkeypatch.setattr(worker, "datetime", FrozenClock(event_discovery.DISCLOSURE_PRIORITY_HOURS[-1]))
    assert worker.run_once(conn, "slow") is False
    assert calls == []

    monkeypatch.setattr(worker, "datetime", FrozenClock(16))
    assert worker.run_once(conn, "slow") is True
    assert calls == [conn]

    # Exceptions in event_discovery never crash the worker loop.
    monkeypatch.setattr(event_discovery, "tick", lambda connection: (_ for _ in ()).throw(RuntimeError("network")))
    assert worker.run_once(conn, "slow") is False


def test_cooperative_sigterm_drains_child_and_preserves_running_run_for_single_recover(conn, tmp_path, monkeypatch):
    import signal
    import subprocess
    from a_share_research import runner_process

    run_id = db.create_run(conn, MATERIAL.code, request_id="sigterm-run-1", status="queued")
    extra_queued = db.create_run(conn, MATERIAL.code, request_id="sigterm-run-2", status="queued")
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))

    drained_marker = tmp_path / "child-drained.txt"
    child_script = f"""
import signal, sys, time
from pathlib import Path

def on_term(signum, frame):
    Path({str(drained_marker)!r}).write_text("settled", encoding="utf-8")
    sys.stdout.close()
    sys.exit(143)

signal.signal(signal.SIGTERM, on_term)
sys.stdout.write("ready\\n")
sys.stdout.flush()
time.sleep(30)
"""
    monkeypatch.setattr(runner_process, "_command", lambda *args, profile_path: [sys.executable, "-u", "-c", child_script])

    calls = {"terminate": 0, "kill": 0, "wait_timeouts": []}
    real_popen = subprocess.Popen

    class SpyPopen(real_popen):
        def terminate(self):
            calls["terminate"] += 1
            return super().terminate()

        def kill(self):
            calls["kill"] += 1
            return super().kill()

        def wait(self, timeout=None):
            if timeout is not None:
                calls["wait_timeouts"].append(timeout)
            return super().wait(timeout=timeout)

    monkeypatch.setattr(runner_process.subprocess, "Popen", SpyPopen)

    real_serve_stdio = runner_process.serve_stdio

    async def trigger_sigterm_once_child_ready(session, child_stdout, child_stdin, *, terminate):
        # Wait until the child has installed its SIGTERM handler and written 'ready', then fire worker SIGTERM.
        line = await anyio_to_thread_readline(child_stdout)
        assert line == b"ready\n"
        worker._on_sigterm(signal.SIGTERM, None)
        await real_serve_stdio(session, child_stdout, child_stdin, terminate=terminate)

    async def anyio_to_thread_readline(stream):
        import anyio
        return await anyio.to_thread.run_sync(stream.readline)

    monkeypatch.setattr(runner_process, "serve_stdio", trigger_sigterm_once_child_ready)

    worker.stop_requested = False
    runner_process.clear_shutdown()
    try:
        with pytest.raises(runner_process.WorkerShutdown):
            worker.run_once(conn, "slow")

        # 1. Child received cooperative terminate() + wait(timeout=15), never SIGKILL, and finished settling.
        assert calls["terminate"] >= 1
        assert calls["kill"] == 0
        assert runner_process.SHUTDOWN_WAIT_SECONDS in calls["wait_timeouts"] or drained_marker.read_text(encoding="utf-8") == "settled"
        assert drained_marker.read_text(encoding="utf-8") == "settled"

        # 2. While stop_requested is active, worker refuses to dispatch remaining queued tasks.
        assert worker.run_once(conn, "slow") is False
        assert row(conn, extra_queued)["status"] == "queued"

        # 3. Interrupted research run stayed status='running' in SQLite (not marked failed).
        interrupted_row = row(conn, run_id)
        assert interrupted_row["status"] == "running"
    finally:
        worker.stop_requested = False
        runner_process.clear_shutdown()

    # 4. On restart, recover('slow') requeues the interrupted run once (step='resumed').
    worker.recover(conn, "slow")
    recovered_row = row(conn, run_id)
    assert recovered_row["status"] == "queued"
    assert recovered_row["step"] == "resumed"
    assert recovered_row["error"] == db.AUTO_RESUME_ERROR


def test_worker_lane_lock_rejects_second_same_lane_and_allows_other_lane(conn, monkeypatch):
    from a_share_research import fs_atomic

    conn.close()
    recover_calls = []
    monkeypatch.setattr(worker, "recover", lambda *a, **kw: recover_calls.append(a))

    with fs_atomic.file_lock(db.DATA / ".worker-slow.lock", blocking=False):
        with pytest.raises(SystemExit) as exc:
            worker.main(["--lane", "slow"])
        assert exc.value.code != 0
        assert recover_calls == []

        # A different lane (fast) is independent and can still hold its own lock.
        with fs_atomic.file_lock(db.DATA / ".worker-fast.lock", blocking=False):
            pass
