"""Dispatch queued work for one fast or slow worker process."""

import argparse
from contextlib import closing
from datetime import datetime
import logging
import signal
import time

from a_share_research import (api_keys, capital_decide, capital_order_checks, consensus_backfill, db, event_discovery, fs_atomic,
                              portfolio_analysis, runner_process, screening, scans)
from a_share_research.db import claim_run
from a_share_research.research import execute as execute_research

log = logging.getLogger(__name__)

LANES = ("fast", "slow")
FAST_TASKS = {"capital": capital_decide, "portfolio": portfolio_analysis}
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
            for handler in FAST_TASKS.values():
                handler.recover(conn)
        else:
            screening.recover(conn)
            scans.recover(conn)
            db.recover_runs(conn, "research")


def execute_run(conn, row):
    log.info("run %s started", row["id"])
    execute_research(conn, row["id"])
    log.info("run %s finished", row["id"])


def run_once(conn, lane: str) -> bool:
    if lane not in LANES:
        raise ValueError(f"未知 worker 槽位 {lane}")
    if _stopping():
        return False
    if lane == "fast":
        for handler in FAST_TASKS.values():
            if _stopping():
                return False
            if handler.run_one(conn):
                return True
        if not _stopping():
            try:
                capital_order_checks.tick(conn)
            except Exception:
                log.exception("Order calendar refresh failed")
        if not _stopping():
            capital_decide.score(conn, force=False)
        return False
    # The evening message waits only so long for its scan, so a research backlog must not hold one back.
    if scans.tick(conn):
        return True
    if _stopping():
        return False
    row = claim_run(conn, "research")
    if row is not None:
        execute_run(conn, row)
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
    if datetime.now(db.SHANGHAI).hour not in event_discovery.DISCLOSURE_PRIORITY_HOURS:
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
    switches = parser.add_mutually_exclusive_group()
    switches.add_argument("--pause", choices=FAST_TASKS, help="只暂停新任务及失败重试，不中断在途任务")
    switches.add_argument("--resume", choices=FAST_TASKS, help="恢复接单")
    args = parser.parse_args(argv)
    if kind := args.pause or args.resume:
        with closing(db.open()) as conn, db.transaction(conn):
            if not conn.execute("UPDATE fast_admission SET enabled=? WHERE kind=?", (bool(args.resume), kind)).rowcount:
                raise RuntimeError(f"缺失接单配置：{kind}")
            pending, = conn.execute("SELECT count(*) FROM fast_task_activity WHERE kind=?", (kind,)).fetchone()
            print(f"{kind}: {'启用' if args.resume else '停收'}，在途 {pending}")
        return
    lane = args.lane
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop_requested = False
    runner_process.clear_shutdown()
    previous_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        try:
            lock_cm = fs_atomic.file_lock(db.DATA / f".worker-{lane}.lock", blocking=False)
            with lock_cm:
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
        except BlockingIOError:
            log.error("worker[%s] 已有同槽位实例运行中；拒绝启动", lane)
            raise SystemExit(1) from None
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        stop_requested = False
        runner_process.clear_shutdown()


if __name__ == "__main__":
    main()
