"""Dispatch queued work for one fast or slow worker process."""

import argparse
from contextlib import closing
from datetime import datetime
import logging
import signal
import time

from a_share_research import (api_keys, capital_decide, consensus_backfill, db, event_discovery, judgment_scoring, price,
                              research, runner_process, screening, scans)
from a_share_research.tools.advisor_text import render_judgment_digest

log = logging.getLogger(__name__)

LANES = ("fast", "slow")
LANE_KINDS = {"fast": "price", "slow": "research"}
AUTO_RESUME_ERROR = "服务重启后自动恢复"
stop_requested = False


def _on_sigterm(*_) -> None:
    global stop_requested
    stop_requested = True
    runner_process.request_shutdown()


def _stopping() -> bool:
    return stop_requested or runner_process.shutdown_requested()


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
            conn.execute(
                "UPDATE scheduled_runs SET status='failed', error_code='unavailable', "
                "error='服务重启，判断记分中断', finished_at=? WHERE job='judgment_scoring' AND status='running'",
                (db.now(),),
            )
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


def execute_run(conn, row):
    log.info("run %s started", row["id"])
    if row["kind"] == "research":
        research.execute(conn, row["id"])
    else:
        price.execute(conn, row["id"])
    log.info("run %s finished", row["id"])


def run_once(conn, lane: str) -> bool:
    if lane not in LANES:
        raise ValueError(f"未知 worker 槽位 {lane}")
    if _stopping():
        return False
    if lane == "fast":
        if capital_decide.tick(conn):
            return True
        if _stopping():
            return False
        row = claim_run(conn, "price")
        if row is None:
            return False
        execute_run(conn, row)
        return True
    row = claim_run(conn, "research")
    if row is not None:
        execute_run(conn, row)
        return True
    if _stopping():
        return False
    scan = conn.execute("SELECT id FROM scans WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
    if scan is not None:
        scans.execute(conn, scan["id"])
        return True
    if _stopping():
        return False
    if judgment_scoring.tick(conn, render_judgment_digest):
        return True
    if _stopping():
        return False
    if screening.tick(conn):
        return True
    if _stopping():
        return False
    try:
        consensus_backfill.tick()
    except Exception:
        log.exception("report_rc 空闲续补失败；不影响研究队列，下轮冷却后重试")
    if _stopping():
        return False
    if datetime.now(db.SHANGHAI).hour != event_discovery.DISCLOSURE_PRIORITY_HOUR:
        try:
            if event_discovery.tick(conn):
                return True
        except Exception:
            log.exception("事件驱动发现失败；不影响研究队列，下轮冷却后重试")
    return False


def main(argv: list[str] | None = None) -> None:
    global stop_requested
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=LANES, default="slow")
    lane = parser.parse_args(argv).lane
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop_requested = False
    runner_process.clear_shutdown()
    previous_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        with closing(db.open()) as conn:
            api_keys.assert_no_active_research_keys(conn)
            recover(conn, lane)
            log.info("worker[%s] ready", lane)
            try:
                while not _stopping():
                    if not run_once(conn, lane):
                        if _stopping():
                            break
                        time.sleep(2)
            except runner_process.WorkerShutdown:
                pass
            log.info("worker[%s] drained on SIGTERM", lane)
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        stop_requested = False
        runner_process.clear_shutdown()


if __name__ == "__main__":
    main()
