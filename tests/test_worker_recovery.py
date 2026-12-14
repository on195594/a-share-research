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

from a_share_research.gate import digest
from a_share_research.report import DiagnosticRun, PriceRun, UserQuestionRun
from a_share_research import api_keys, capital_scoring, consensus_backfill, db, event_discovery, model_profile, price, research, scans, screening, service, worker
from support.batches import groups
from support.continuation import RECORDS
from support.market_replay import DATA, PRICE_DATA
from support.reports import MATERIAL
from support.scans import CapturedSources


REQUESTS = {"price": PriceRun(), "research": UserQuestionRun(), "diagnostic": DiagnosticRun()}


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


def test_worker_rejects_invalid_blind_request_before_gathering(conn, monkeypatch):
    run_id = db.create_run(conn, MATERIAL.code, intent='blind_second_check',
                           payload={'holdings_snapshot': {'private': 'not-for-output'}})
    monkeypatch.setattr(research, 'gather', lambda code: pytest.fail('must not gather'))
    research.execute(conn, run_id)
    failed = row(conn, run_id)
    assert failed['status'] == 'failed' and failed['material'] is None
    assert 'not-for-output' not in failed['error'] + failed['identity']
    assert json.loads(failed['identity'])['failure']['category'] == 'pipeline_error'


@pytest.mark.parametrize('extra', [{'prior': {'report_id': 1}}, {'context': [{'report_id': 1}]},
                                  {'holdings_snapshot': {'status': 'held'}}])
def test_second_check_replay_rejects_contaminated_material_before_saving(conn, monkeypatch, extra):
    material = deepcopy(MATERIAL)
    material.extra.update({'context': []} | extra)
    source = db.create_run(conn, material.code, intent='blind_second_check', status='failed')
    db.save_material(conn, source, material.snapshot())
    target = db.create_run(conn, material.code, intent='blind_second_check')
    monkeypatch.setattr(research.runner_process, 'run_research', lambda *a, **kw: pytest.fail('must not run'))
    research.execute(conn, target, replay_of=source)
    failed = row(conn, target)
    assert failed['status'] == 'failed' and failed['material'] is None


def test_internal_valuation_error_fails_instead_of_publishing_empty_prices(conn, monkeypatch):
    from support.reports import report

    run_id = db.create_run(conn, MATERIAL.code)
    monkeypatch.setattr(research, 'gather', lambda code: deepcopy(MATERIAL))

    def reviewed(session, *, replay_of):
        session.draft = report()
        session.reviewed_binding = (digest(session.draft), session.material.snapshot()['sha256'])

    def broken(*args, **kwargs):
        raise TypeError('not-for-output')

    monkeypatch.setattr(research.runner_process, 'run_research', reviewed)
    monkeypatch.setattr(research.valuation, 'compute', broken)
    research.execute(conn, run_id)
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


@pytest.mark.parametrize(("request_json", "kind", "lane"), [(None, "research", "slow"), ("null", "price", "fast")])
def test_legacy_null_requests_also_have_one_attempt(conn, request_json, kind, lane):
    run_id = db.create_run(conn, MATERIAL.code, request_id="recovery", **REQUESTS[kind].db_fields(), status="running")
    db.update_run(conn, run_id, request=request_json)
    worker.recover(conn, lane)
    assert row(conn, run_id)["request"] == request_json
    assert row(conn, run_id)["error"] == "服务重启后自动恢复"
    db.update_run(conn, run_id, status="running")
    worker.recover(conn, lane)
    assert row(conn, run_id)["status"] == "failed"
    assert row(conn, run_id)["request"] == request_json


def test_resumed_request_can_be_submitted_idempotently(conn):
    record = next(r for r in RECORDS if r["run"]["request_id"] and r["run"]["request"])
    code, request_id = record["report"]["code"], record["run"]["request_id"]
    question = record["run"]["request"]["question"]
    run_id = service.submit(conn, code, request_id, question=question)
    original_request = row(conn, run_id)["request"]
    db.update_run(conn, run_id, status="running", step="explore")
    worker.recover(conn)
    assert row(conn, run_id)["request"] == original_request
    assert service.submit(conn, code, request_id, question=question) == run_id
    with pytest.raises(service.RequestError) as exc:
        service.submit(conn, code, request_id, question="")
    assert exc.value.status == 409
    db.update_run(conn, run_id, status="running", step="review")
    worker.recover(conn)
    assert service.submit(conn, code, request_id, question=question) == run_id


def test_cli_and_nonrunning_runs_are_untouched(conn):
    ids = [db.create_run(conn, MATERIAL.code, status="running")]
    ids += [db.create_run(conn, MATERIAL.code, request_id=status, status=status)
            for status in ("queued", "done", "failed")]
    before = [row(conn, run_id) for run_id in ids]
    worker.recover(conn)
    assert [row(conn, run_id) for run_id in ids] == before


def test_requeue_and_attempt_marker_commit_together(conn):
    run_id, _ = interrupted(conn)
    before = row(conn, run_id)
    conn.execute("CREATE TRIGGER reject_resume BEFORE UPDATE OF status ON runs "
                 "BEGIN SELECT RAISE(ABORT, 'interrupted write'); END")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted write"):
        worker.recover(conn)
    assert row(conn, run_id) == before


class PowerLoss(BaseException):
    pass


def execute_until(conn, run_id, boundary):
    """Interrupt real execution at a Python call boundary, without replacing any function."""
    observed = {}
    def interrupt(frame, event, arg):
        if event == "call" and frame.f_code is boundary.__code__:
            observed.update(frame.f_locals)
            raise PowerLoss
    old = sys.getprofile()
    try:
        sys.setprofile(interrupt)
        with pytest.raises(PowerLoss):
            research.execute(conn, run_id)
    finally:
        sys.setprofile(old)
    return observed


@pytest.mark.parametrize("snapshot_state", ["captured", "hash"])
def test_execute_gathers_fresh_material_instead_of_interrupted_snapshot(conn, snapshot_state):
    run_id, _ = interrupted(conn)
    snapshot = deepcopy(MATERIAL.snapshot())
    if snapshot_state == "hash":
        snapshot["data"]["pages"].clear()
    db.update_run(conn, run_id, material=json.dumps(snapshot))
    worker.recover(conn)
    before = row(conn, run_id)
    # Stop at the real gather boundary, before external source calls.
    observed = execute_until(conn, run_id, research.gather)
    assert observed["code"] == before["code"]
    resumed = row(conn, run_id)
    assert resumed["status"] == "running" and resumed["step"] == "gather"
    assert resumed["started_at"] == before["started_at"]
    assert resumed["request"] == before["request"]
    assert resumed["error"] == "服务重启后自动恢复"
    worker.recover(conn)
    assert row(conn, run_id)["status"] == "failed"


def test_resumed_run_clears_error_on_success(conn):
    run_id, _ = interrupted(conn)
    worker.recover(conn)
    assert row(conn, run_id)["error"] == db.AUTO_RESUME_ERROR
    # Research passed branch clears error
    research.publish(conn, run_id, MATERIAL, "2025-12-31", True, "值得继续研究",
                     {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period, "summary": "值得继续研究"},
                     judgment=model_profile.judgment_identity())
    finished = row(conn, run_id)
    assert finished["status"] == "done"
    assert finished["error"] is None

    # Price done branch clears error
    price_run = db.create_run(conn, "600519", "price-resume-1", **PriceRun().db_fields(), status="running")
    db.update_run(conn, price_run, error=db.AUTO_RESUME_ERROR)
    price.publish(conn, price_run, "600519", "贵州茅台", {"as_of": "2026-10-31", "expires": "2026-11-01", "summary": "2025-12-31 估值"})
    finished_price = row(conn, price_run)
    assert finished_price["status"] == "done"
    assert finished_price["error"] is None


def capital_task(conn, status):
    token = api_keys.create(conn, "worker test")
    principal = api_keys.authenticate(conn, token)
    conn.execute("""INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls)
                    VALUES(?,?,?,?,'[]')""",
                 ("capital:worker-test:2026-11-27", principal.key_id, db.now(), status))


@pytest.mark.parametrize("lane", worker.LANES)
def test_recovery_only_changes_owned_work(conn, lane):
    runs = {kind: db.create_run(conn, MATERIAL.code, kind, **REQUESTS[kind].db_fields(), status="running")
            for kind in ("price", "research", "diagnostic")}
    cli = [db.create_run(conn, MATERIAL.code, **REQUESTS[kind].db_fields(), status="running") for kind in ("price", "research")]
    untouched = [*cli, *(run for kind, run in runs.items() if kind != worker.LANE_KINDS[lane])]
    before = [row(conn, run) for run in untouched]
    capital_task(conn, "running")
    scan = scans.submit(conn)
    conn.execute("UPDATE scans SET status='running' WHERE id=?", (scan,))
    batch = service.create_batch(conn, "recovery-batch")
    db.update_batch(conn, batch, status="screening")

    worker.recover(conn, lane)
    assert [row(conn, run) for run in untouched] == before
    resumed = row(conn, runs[worker.LANE_KINDS[lane]])
    assert (resumed["status"], resumed["error"]) == ("queued", db.AUTO_RESUME_ERROR)
    decision = tuple(conn.execute("SELECT status,error FROM capital_decision_tasks").fetchone())
    scan_status = conn.execute("SELECT status FROM scans").fetchone()[0]
    batch_status = conn.execute("SELECT status FROM batches").fetchone()[0]
    if lane == "fast":
        assert decision == ("failed", "服务重启，资金决定中断")
        assert (scan_status, batch_status) == ("running", "screening")
    else:
        assert decision == ("running", None)
        assert (scan_status, batch_status) == ("failed", "failed")


def test_unknown_lane_is_rejected(conn):
    with pytest.raises(ValueError):
        worker.recover(conn, "other")
    with pytest.raises(ValueError):
        worker.run_once(conn, "other")


def test_worker_checks_research_keys_before_recovery(conn, monkeypatch):
    run, _ = interrupted(conn)
    conn.execute("INSERT INTO api_keys(name,created_at,role) VALUES ('legacy',?,'research')", (db.now(),))
    monkeypatch.setattr(worker, "run_once", Mock(side_effect=AssertionError("凭据检查必须先于任务执行")))
    with pytest.raises(RuntimeError, match="未撤销的 research 凭据"):
        worker.main([])
    assert row(conn, run)["status"] == "running"


def test_concurrent_claims_are_unique_and_kind_specific(conn):
    kinds = ("price", "research")
    expected = {kind: db.create_run(conn, MATERIAL.code, kind, **REQUESTS[kind].db_fields()) for kind in kinds}
    start = Barrier(4)

    def claim(kind):
        with closing(db.migrate_database()) as other:
            start.wait(timeout=10)
            claimed = worker.claim_run(other, kind)
            return tuple(claimed) if claimed else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(claim, kinds * 2))
    for index, kind in enumerate(kinds):
        assert set(claims[index::2]) == {None, (expected[kind], kind)}
        claimed = row(conn, expected[kind])
        assert claimed["status"] == "running" and claimed["started_at"]


@pytest.mark.parametrize("request_id", [None, "", " \t\n"])
def test_submit_price_requires_request_id(conn, request_id):
    before = conn.total_changes
    with pytest.raises(service.RequestError, match="价格参考请求编号不能为空") as exc:
        service.submit_price(conn, MATERIAL.code, request_id)
    assert exc.value.status == 400 and conn.total_changes == before


def test_fast_lane_scores_and_completes_price(conn, monkeypatch):
    run = db.create_run(conn, "600900.SH", "price", **PriceRun().db_fields(), name="长江电力")
    started = "2026-10-20T16:00:00+08:00"
    db.update_run(conn, run, started_at=started)
    levels = price.compute(PRICE_DATA["stock"], PRICE_DATA["benchmark"])
    monkeypatch.setattr(price, "reference", lambda code, name: {
        "as_of": "2026-10-20", "expires": "2026-10-27", "levels": levels})
    scoring = Mock(wraps=capital_scoring.tick)
    monkeypatch.setattr(capital_scoring, "tick", scoring)

    assert worker.run_once(conn, "fast")
    scoring.assert_called_once_with(conn, force=False)
    saved = row(conn, run)
    assert (saved["status"], saved["started_at"]) == ("done", started)
    assert json.loads(conn.execute("SELECT body FROM prices WHERE run_id=?", (run,)).fetchone()[0])["levels"] == levels


def test_slow_lane_processes_scan_then_batch(conn, monkeypatch):
    scan = scans.submit(conn)
    batch = service.create_batch(conn, "scan-then-batch")
    monkeypatch.setattr(scans, "MarketSources", CapturedSources)
    capture = json.loads((DATA / "batch-candidate-matrix.json").read_text())
    monkeypatch.setattr(screening, "screen", lambda *, rule: {"groups": groups(capture["rows"], small=[])})

    assert worker.run_once(conn, "slow")
    assert conn.execute("SELECT status FROM scans WHERE id=?", (scan,)).fetchone()[0] == "done"
    assert conn.execute("SELECT status FROM batches WHERE id=?", (batch,)).fetchone()[0] == "queued"
    assert worker.run_once(conn, "slow")
    assert conn.execute("SELECT status FROM batches WHERE id=?", (batch,)).fetchone()[0] == "frozen"


def test_slow_lane_skips_event_discovery_in_scan_window_and_runs_when_idle(conn, monkeypatch):
    monkeypatch.setattr(consensus_backfill, "tick", lambda: False)
    calls = []
    monkeypatch.setattr(event_discovery, "tick", lambda connection: calls.append(connection) or True)

    class FrozenClock:
        def __init__(self, hour):
            self.hour = hour

        def now(self, tz=None):
            return datetime(2026, 12, 2, self.hour, 30, tzinfo=tz)

    monkeypatch.setattr(worker, "datetime", FrozenClock(event_discovery.DISCLOSURE_PRIORITY_HOUR))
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
    key_id = api_keys.authenticate(conn, api_keys.create(conn, "scoring-caller")).key_id
    conn.execute(
        "INSERT INTO scheduled_runs(principal_key_id, job, slot, status, created_at) "
        "VALUES (?, 'judgment_scoring', '2026-W50', 'running', ?)",
        (key_id, db.now()),
    )
    monkeypatch.setattr(research, "gather", lambda code: research.Material.from_snapshot(deepcopy(MATERIAL.snapshot())))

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

    # 4. On restart, recover('slow') requeues the interrupted run once (step='resumed') and cleans up judgment_scoring.
    worker.recover(conn, "slow")
    recovered_row = row(conn, run_id)
    assert recovered_row["status"] == "queued"
    assert recovered_row["step"] == "resumed"
    assert recovered_row["error"] == db.AUTO_RESUME_ERROR

    scoring_row = conn.execute(
        "SELECT status, error_code, error, finished_at FROM scheduled_runs WHERE job='judgment_scoring'"
    ).fetchone()
    assert (scoring_row["status"], scoring_row["error_code"]) == ("failed", "unavailable")
    assert "判断记分中断" in scoring_row["error"] and scoring_row["finished_at"] is not None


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
