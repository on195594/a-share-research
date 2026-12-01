"""Real SQLite restart transitions and fresh gathering, without model calls."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
import sys
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from a_share_research import api_keys, capital_decide, capital_scoring, db, model_profile, price, research, scans, screening, service, worker
from support.continuation import RECORDS
from support.market_replay import DATA, PRICE_DATA
from support.reports import MATERIAL
from support.scans import CapturedSources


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
    run_id = db.create_run(conn, MATERIAL.code, request_id="recovery", kind=kind, status="running")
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
    assert row(conn, run_id)["error"] == worker.AUTO_RESUME_ERROR
    # Research passed branch clears error
    research.publish(conn, run_id, MATERIAL, "2025-12-31", True, "值得继续研究",
                     {"code": MATERIAL.code, "name": MATERIAL.name, "period": MATERIAL.doc.period, "summary": "值得继续研究"},
                     judgment=model_profile.judgment_identity())
    finished = row(conn, run_id)
    assert finished["status"] == "done"
    assert finished["error"] is None

    # Price done branch clears error
    price_run = db.create_run(conn, "600519", "price-resume-1", kind="price", status="running")
    db.update_run(conn, price_run, error=worker.AUTO_RESUME_ERROR)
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
    runs = {kind: db.create_run(conn, MATERIAL.code, kind, kind=kind, status="running")
            for kind in ("price", "research", "diagnostic")}
    cli = [db.create_run(conn, MATERIAL.code, kind=kind, status="running") for kind in ("price", "research")]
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
    assert (resumed["status"], resumed["error"]) == ("queued", worker.AUTO_RESUME_ERROR)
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


def test_offline_preflight_still_checks_research_keys_before_recovery(conn, monkeypatch):
    run, _ = interrupted(conn)
    conn.execute("INSERT INTO api_keys(name,created_at,role) VALUES ('legacy',?,'research')", (db.now(),))
    monkeypatch.setattr(worker.runner_process, "preflight", Mock(side_effect=RuntimeError("Pi 未就绪")))
    monkeypatch.setattr(worker, "run_once", Mock(side_effect=AssertionError("凭据检查必须先于任务执行")))
    with pytest.raises(RuntimeError, match="未撤销的 research 凭据"):
        worker.main([])
    assert row(conn, run)["status"] == "running"


def test_concurrent_claims_are_unique_and_kind_specific(conn):
    kinds = ("price", "research")
    expected = {kind: db.create_run(conn, MATERIAL.code, kind, kind=kind) for kind in kinds}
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


def test_fast_offline_scores_and_completes_price(conn, monkeypatch):
    capital_task(conn, "queued")
    run = db.create_run(conn, "600900.SH", "price", kind="price", name="长江电力")
    started = "2026-10-20T16:00:00+08:00"
    db.update_run(conn, run, started_at=started)
    levels = price.compute(PRICE_DATA["stock"], PRICE_DATA["benchmark"])
    monkeypatch.setattr(price, "reference", lambda code, name: {
        "as_of": "2026-10-20", "expires": "2026-10-27", "levels": levels})
    scoring = Mock(wraps=capital_scoring.tick)
    monkeypatch.setattr(capital_scoring, "tick", scoring)

    assert worker.run_once(conn, "fast", run_models=False)
    scoring.assert_called_once_with(conn, force=False)
    saved = row(conn, run)
    assert (saved["status"], saved["started_at"]) == ("done", started)
    assert conn.execute("SELECT status FROM capital_decision_tasks").fetchone()[0] == "queued"
    assert json.loads(conn.execute("SELECT body FROM prices WHERE run_id=?", (run,)).fetchone()[0])["levels"] == levels


def test_slow_offline_processes_scan_then_batch(conn, monkeypatch):
    pending = db.create_run(conn, MATERIAL.code, "research")
    scan = scans.submit(conn)
    batch = service.create_batch(conn, "offline-batch")
    monkeypatch.setattr(scans, "MarketSources", CapturedSources)
    capture = json.loads((DATA / "batch-candidate-matrix.json").read_text())
    monkeypatch.setattr(screening, "screen", lambda *, rule: {"q20": capture["rows"], "q5": capture["q5"], "s10": []})

    assert worker.run_once(conn, "slow", run_models=False)
    assert conn.execute("SELECT status FROM scans WHERE id=?", (scan,)).fetchone()[0] == "done"
    assert conn.execute("SELECT status FROM batches WHERE id=?", (batch,)).fetchone()[0] == "queued"
    assert worker.run_once(conn, "slow", run_models=False)
    assert conn.execute("SELECT status FROM batches WHERE id=?", (batch,)).fetchone()[0] == "frozen"
    assert row(conn, pending)["status"] == "queued"


@pytest.mark.parametrize("lane", worker.LANES)
def test_offline_worker_recovers_its_lane_and_reprobes_until_models_run(conn, lane, tmp_path, monkeypatch):
    pending = db.create_run(conn, MATERIAL.code, "pending")
    capital_task(conn, "queued")
    interrupted = db.create_run(conn, MATERIAL.code, "interrupted", kind=worker.LANE_KINDS[lane], status="running")
    db.update_run(conn, interrupted, error=worker.AUTO_RESUME_ERROR)
    now = 0
    probes = []
    offline_probe = worker.runner_process.preflight
    monkeypatch.setenv("PI_RUNTIME", str(tmp_path / "absent-pi"))
    monkeypatch.setenv("PI_AGENT_DIR", str(tmp_path))

    def probe(active=None):
        probes.append(now)
        if now < 600:
            return offline_probe(active)
        role = {"provider": "test", "model": "test", "reasoning": "low"}
        return role | {"pi_version": "test", "node_version": "test", "model_source": "test", "review": role}

    def idle(seconds):
        nonlocal now
        assert seconds == 2 and now < 600
        assert row(conn, interrupted)["status"] == "failed"
        assert row(conn, pending)["status"] == "queued"
        assert conn.execute("SELECT status FROM capital_decision_tasks").fetchone()[0] == "queued"
        # Visit one second before each deadline, then the deadline itself.
        now += 299 if now % 300 == 0 else 1

    def stop_at_model_work(*args):
        raise PowerLoss

    monkeypatch.setattr(worker.runner_process, "preflight", probe)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: now, sleep=idle))
    backfill = Mock(return_value=False)
    monkeypatch.setattr(worker.consensus_backfill, "tick", backfill)
    monkeypatch.setattr(research, "gather", stop_at_model_work)
    monkeypatch.setattr(capital_decide.capital_material, "prepare", stop_at_model_work)
    with pytest.raises(PowerLoss):
        worker.main([] if lane == "slow" else ["--lane", "fast"])

    assert probes == [0, 300, 600]
    assert backfill.called == (lane == "slow")
    assert row(conn, pending)["status"] == ("running" if lane == "slow" else "queued")
    decision = conn.execute("SELECT status FROM capital_decision_tasks").fetchone()[0]
    assert decision == ("running" if lane == "fast" else "queued")


@pytest.mark.parametrize("lane", worker.LANES)
def test_worker_hot_reloads_preflight_on_models_override_change(conn, lane, monkeypatch):
    db.DATA.mkdir(parents=True, exist_ok=True)
    override_file = db.DATA / "models.json"
    now = 0
    step = 0
    probes = []
    seen_capital_profile = []

    def probe(active=None):
        probes.append(now)
        assert active is not None
        author = active.profile.roles["author"].model_dump()
        reviewer = active.profile.roles["reviewer"].model_dump()
        return author | {"pi_version": "test", "node_version": "test", "model_source": "test",
                         "review": reviewer, "profile_sha256": active.sha256}

    def idle(seconds):
        nonlocal now, step
        assert seconds == 2
        now += 2
        step += 1
        if step == 1:
            # Corrupt models.json and enqueue work; real load_active() fails in _probe(), pausing models.
            override_file.write_text("{}", encoding="utf-8")
            if lane == "slow":
                db.create_run(conn, MATERIAL.code, "hot-reload")
            else:
                capital_task(conn, "queued")
        elif step == 2:
            # Queued work must still be waiting while models.json is broken.
            if lane == "slow":
                assert conn.execute("SELECT status FROM runs WHERE request_id='hot-reload'").fetchone()[0] == "queued"
            else:
                assert conn.execute("SELECT status FROM capital_decision_tasks").fetchone()[0] == "queued"
            new_author = worker.model_profile.PROFILE.roles["author"].model_dump() | {"reasoning": "high"}
            override_file.write_text(json.dumps({"author": new_author}), encoding="utf-8")

    def stop_research(_code):
        raise PowerLoss

    def stop_capital(connection, *, run_models=True, active_profile=None):
        if not run_models:
            return False
        if conn.execute("SELECT 1 FROM capital_decision_tasks WHERE status='queued'").fetchone() is None:
            return False
        seen_capital_profile.append(active_profile)
        raise PowerLoss

    monkeypatch.setattr(worker.runner_process, "preflight", probe)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: now, sleep=idle))
    monkeypatch.setattr(worker.consensus_backfill, "tick", Mock(return_value=False))
    monkeypatch.setattr(research, "gather", stop_research)
    if lane == "fast":
        monkeypatch.setattr(worker.capital_decide, "tick", stop_capital)

    with pytest.raises(PowerLoss):
        worker.main([] if lane == "slow" else ["--lane", "fast"])

    # Startup (t=0) + valid recovery after fix (t=4); t=2 failed inside real load_active() before preflight().
    assert probes == [0, 4]
    if lane == "slow":
        run = conn.execute("SELECT status, identity FROM runs WHERE request_id='hot-reload'").fetchone()
        assert run["status"] == "running"
        assert json.loads(run["identity"])["author"]["reasoning"] == "high"
    else:
        assert len(seen_capital_profile) == 1
        assert seen_capital_profile[0].profile.roles["author"].reasoning == "high"
