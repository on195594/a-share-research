"""Dispatch queued work for one fast or slow worker process."""

import argparse
from contextlib import closing
import logging
import time

from a_share_research import api_keys, capital_decide, consensus_backfill, db, model_profile, price, research, runner_process, screening, scans

log = logging.getLogger(__name__)

LANES = ("fast", "slow")
LANE_KINDS = {"fast": "price", "slow": "research"}
PREFLIGHT_RETRY_SECONDS = 300
AUTO_RESUME_ERROR = "服务重启后自动恢复"


def recover(conn, lane: str = "slow") -> None:
    """Recover only work owned by the restarting lane."""
    if lane not in LANES:
        raise ValueError(f"未知 worker 槽位 {lane}")
    with db.transaction(conn):
        if lane == "fast":
            conn.execute("UPDATE capital_decision_tasks SET status='failed',error='服务重启，资金决定中断' "
                         "WHERE status='running'")
        else:
            screening.recover(conn)
            scans.recover(conn)
        rows = conn.execute("SELECT id, error FROM runs WHERE status='running' "
                            "AND request_id IS NOT NULL AND kind=?", (LANE_KINDS[lane],)).fetchall()
        for row in rows:
            if row["error"] == AUTO_RESUME_ERROR:
                db.update_run(conn, row["id"], status="failed", step=None, finished_at=db.now(),
                              error="研究中断（已自动恢复仍未完成，请重新开始）")
            else:
                db.update_run(conn, row["id"], status="queued", step="resumed", finished_at=None,
                              error=AUTO_RESUME_ERROR)


def claim_run(conn, kind: str):
    if kind not in LANE_KINDS.values():
        return None
    return conn.execute("""
        UPDATE runs SET status='running', started_at=COALESCE(started_at, ?)
        WHERE id = (
            SELECT id FROM runs WHERE status='queued' AND request_id IS NOT NULL AND kind=?
            ORDER BY id LIMIT 1
        ) AND status='queued'
        RETURNING id, kind
    """, (db.now(), kind)).fetchone()


def execute_run(conn, row, *, active_profile: model_profile.ActiveProfile | None = None):
    log.info("run %s started", row["id"])
    if row["kind"] == "research":
        research.execute(conn, row["id"], active_profile=active_profile)
    else:
        price.execute(conn, row["id"])
    log.info("run %s finished", row["id"])


def run_once(conn, lane: str, *, run_models: bool = True,
             active_profile: model_profile.ActiveProfile | None = None) -> bool:
    if lane == "fast":
        if capital_decide.tick(conn, run_models=run_models, active_profile=active_profile):
            return True
        row = claim_run(conn, "price")
        if row is None:
            return False
        execute_run(conn, row)
        return True
    if lane != "slow":
        raise ValueError(f"未知 worker 槽位 {lane}")
    if run_models:
        row = claim_run(conn, "research")
        if row is not None:
            execute_run(conn, row, active_profile=active_profile)
            return True
    scan = conn.execute("SELECT id FROM scans WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
    if scan is not None:
        scans.execute(conn, scan["id"])
        return True
    if screening.tick(conn):
        return True
    try:
        consensus_backfill.tick()
    except Exception:
        log.exception("report_rc 空闲续补失败；不影响研究队列，下轮冷却后重试")
    return False


def _probe(lane: str) -> tuple[model_profile.ActiveProfile | None, bool]:
    try:
        active = model_profile.load_active()
        runtime = runner_process.preflight(active)
    except (OSError, ValueError, RuntimeError):
        log.exception("worker[%s] 模型预检失败；仅执行非模型任务并定期复探，模型任务保持 queued", lane)
        return None, False
    log.info("pi ready: version=%s node=%s provider=%s model=%s reasoning=%s source=%s",
             runtime["pi_version"], runtime["node_version"], runtime["provider"],
             runtime["model"], runtime["reasoning"], runtime["model_source"])
    reviewer = runtime["review"]
    log.info("review model: provider=%s model=%s reasoning=%s",
             reviewer["provider"], reviewer["model"], reviewer["reasoning"])
    return active, True


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=LANES, default="slow")
    lane = parser.parse_args(argv).lane
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    checked_override = model_profile.override_state()
    active_profile, model_ready = _probe(lane)
    next_probe = time.monotonic() + PREFLIGHT_RETRY_SECONDS
    with closing(db.open()) as conn:
        api_keys.assert_no_active_research_keys(conn)
        recover(conn, lane)
        log.info("worker[%s] ready", lane)
        while True:
            current_override = model_profile.override_state()
            if current_override != checked_override or (not model_ready and time.monotonic() >= next_probe):
                checked_override = current_override
                active_profile, model_ready = _probe(lane)
                next_probe = time.monotonic() + PREFLIGHT_RETRY_SECONDS
            if not run_once(conn, lane, run_models=model_ready, active_profile=active_profile):
                time.sleep(2)


if __name__ == "__main__":
    main()
