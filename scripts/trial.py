"""Run one capability once on an isolated copy, before its wording, tools or model go live.

    uv run python scripts/trial.py research 600519
    uv run python scripts/trial.py capital --models candidate.json

The copy comes from an online backup, and the source is only read. The task goes through the same acceptance,
worker and pi runner as production, then the outcome, usage and wording version land in trial.json beside the copy.
"""
import argparse
import json
import os
import shutil
import subprocess
import time
from contextlib import closing
from datetime import datetime
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE = Path("/home/lin/a-share-research-data/app.db")
TRIALS = Path("~/.local/share/a-share-research-evaluations").expanduser()
CAPABILITIES = ("research", "capital", "portfolio", "announcement")


def prepare(capability: str, database: Path, data: Path, models: Path | None) -> None:
    """Bind this process to a new copy. db.DATA is read at import, so nothing may import the package earlier."""
    os.environ.update(DATA_DIR=str(data), REPORT_RC_DAILY_BUDGET="0")
    if not os.environ.get("GIT_COMMIT"):
        os.environ["GIT_COMMIT"] = subprocess.run(
            ["git", "-C", str(ROOT), "describe", "--always", "--dirty", "--abbrev=40", "--exclude=*"],
            check=True, capture_output=True, text=True).stdout.strip()
    from a_share_research import backup, db, industry

    if db.DATA != data:
        raise RuntimeError("DATA_DIR 已被提前读取，无法确认隔离，停止试跑")
    industry_map, copied = (industry.industry_cache_path(folder) for folder in (database.parent, data))
    if capability == "capital" and not industry_map.exists():
        # Every company would lack a framework, so the trial could never open a position.
        raise RuntimeError(f"缺少行业映射 {industry_map}，备份不含此文件，请从线上数据目录复制")
    backup.create(database, data)
    if industry_map.exists():
        copied.parent.mkdir(parents=True)
        shutil.copyfile(industry_map, copied)
    models = models or database.with_name("models.json")
    if models.exists():
        shutil.copyfile(models, data / "models.json")


def _actor(conn, role: str):
    from a_share_research import api_keys

    row = conn.execute("SELECT id FROM api_keys WHERE role=? AND revoked_at IS NULL ORDER BY id LIMIT 1", (role,)).fetchone()
    if row is None:
        raise RuntimeError(f"副本里没有可用的 {role} 凭据")
    return api_keys.Principal(row["id"], role)


def _forget_close(conn, scope: str, close_day: str) -> None:
    """Take this close's decisions out of the copy, so a repeat sees what the first decision saw."""
    from a_share_research import db

    guards = conn.execute("SELECT name, sql FROM sqlite_master WHERE name IN "
                          "('capital_recommendations_no_delete', 'capital_corrections_no_delete', "
                          "'capital_responses_no_delete')").fetchall()
    with db.transaction(conn):
        for name, _ in guards:
            conn.execute(f"DROP TRIGGER {name}")
        chosen = "SELECT id FROM capital_recommendations WHERE account_scope=? AND close_day=?"
        # A correction always belongs to the close of the decision it replaced.
        conn.execute(f"DELETE FROM capital_corrections WHERE recommendation_id IN ({chosen})", (scope, close_day))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capital_responses'").fetchone():
            conn.execute(f"DELETE FROM capital_responses WHERE recommendation_id IN ({chosen})", (scope, close_day))
        conn.execute(f"DELETE FROM capital_simulations WHERE recommendation_id IN ({chosen})", (scope, close_day))
        conn.execute("DELETE FROM capital_decision_tasks WHERE scope=? AND close_day=?", (scope, close_day))
        conn.execute("DELETE FROM capital_recommendations WHERE account_scope=? AND close_day=?", (scope, close_day))
        for _, restore in guards:
            conn.execute(restore)


def _research(conn, code: str, *, independent: bool = False, question: str | None = None) -> dict:
    from a_share_research import reading, service, worker

    who = service.requester(conn, _actor(conn, "owner"))
    task = service.request_research(conn, who, "trial", code, independent=independent, question=question or "")
    worker.run_once(conn, "slow")
    run = conn.execute("SELECT id, status, error, identity FROM runs WHERE id=?", (task["run_id"],)).fetchone()
    report = conn.execute("SELECT id FROM reports WHERE run_id=? AND passed=1", (run["id"],)).fetchone()
    return dict(task_id=run["id"], status=run["status"], error=run["error"], identity=json.loads(run["identity"] or "{}"),
                usage=reading.run_usage(conn, run["id"]),
                result=service.report_view(conn, report["id"], compact=True) if report else None)


def _capital(conn, _code) -> dict:
    from a_share_research import service, worker

    actor = _actor(conn, "assistant")
    task = service.request_capital_decision(conn, actor)
    if task["status"] == "done":
        _forget_close(conn, *conn.execute("SELECT scope, close_day FROM capital_decision_tasks WHERE id=?",
                                          (task["task_id"],)).fetchone())
        task = service.request_capital_decision(conn, actor)
    worker.run_once(conn, "fast")
    row = conn.execute("SELECT * FROM capital_decision_tasks WHERE id=?", (task["task_id"],)).fetchone()
    saved = conn.execute("SELECT proposal, ruling FROM capital_recommendations WHERE id=?", (row["recommendation_id"],)).fetchone()
    return dict(task_id=row["id"], status=row["status"], error=row["error"], calls=json.loads(row["calls"]),
                result={key: json.loads(saved[key]) for key in ("proposal", "ruling")} if saved else None)


def _portfolio(conn, _code, question=None) -> dict:
    from a_share_research import portfolio_analysis, worker

    task = portfolio_analysis.request(conn, _actor(conn, "assistant"), request_id="trial", question=question)
    worker.run_once(conn, "fast")
    row = conn.execute("SELECT * FROM portfolio_analysis_tasks WHERE id=?", (task["task_id"],)).fetchone()
    return dict(task_id=row["id"], status=row["status"], error=row["error"], calls=json.loads(row["calls"]), result=row["body"])


def _announcement(conn, _code) -> dict:
    """Relabel the latest titles a model had labeled as risks. Recorded severity is shown beside the new one."""
    from a_share_research import announcement_labels, model_profile

    known = dict(conn.execute(
        "SELECT title, severity FROM scan_events WHERE kind='major_risk' ORDER BY id DESC LIMIT 40").fetchall())
    if not known:
        raise RuntimeError("副本里没有已记录的公告可供标注")
    calls: list[dict] = []
    outcome = dict(task_id=None, status="done", error=None, calls=calls, result=None)
    try:
        labels = announcement_labels.label(1, list(known), calls.append, active_profile=model_profile.load_active())
    except Exception as exc:
        return outcome | dict(status="failed", error=str(exc))
    return outcome | dict(result=[dict(title=title, label=label, severity=announcement_labels.SEVERITY[label], recorded_severity=known[title])
                                  for title, label in zip(known, labels, strict=True)])


def _compact_calls(calls: list[dict]) -> dict:
    """Transcripts stay in the copy's database; the summary keeps who answered and what it cost."""
    return dict(count=len(calls), seconds=round(sum(call.get("seconds") or 0 for call in calls), 1),
                tokens=sum((call.get("usage") or {}).get("totalTokens", 0) for call in calls),
                identity=calls[-1]["identity"] if calls else None)


def run(capability: str, code: str | None, question: str | None = None, *, independent: bool = False) -> dict:
    from a_share_research import db, prompts

    started = time.monotonic()
    with closing(db.migrate_database()) as conn:
        # Work accepted before the backup belongs to production; the copy must not repeat it.
        for table in ("runs", "scans", "capital_decision_tasks", "portfolio_analysis_tasks"):
            conn.execute(f"UPDATE {table} SET status='failed', error='试跑副本不执行' WHERE status IN ('queued', 'running')")
        outcome = {"research": partial(_research, independent=independent, question=question), "capital": _capital,
                   "portfolio": partial(_portfolio, question=question),
                   "announcement": _announcement}[capability](conn, code)
    if "calls" in outcome:
        outcome["calls"] = _compact_calls(outcome["calls"])
    return dict(capability=capability, wording=prompts.wording_version(capability), code_commit=os.environ["GIT_COMMIT"],
                wall_seconds=round(time.monotonic() - started, 1)) | outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("capability", choices=CAPABILITIES)
    parser.add_argument("code", nargs="?", help="股票代码，仅 research 需要")
    parser.add_argument("--database", type=Path, default=LIVE, help="来源库，默认线上；可指向备份目录里的 app.db")
    parser.add_argument("--independent", action="store_true", help="独立盲研，可抽查未入选的公司，仅 research 可用")
    parser.add_argument("--question", help="要回答的问题，仅 research 和 portfolio 可用")
    parser.add_argument("--models", type=Path, help="试用的 models.json；默认沿用来源库旁的配置")
    parser.add_argument("--output", type=Path, help="全新目录，默认建在评估目录下")
    args = parser.parse_args(argv)
    if (args.capability == "research") != (args.code is not None):
        parser.error("research 需要股票代码，其他能力不需要")
    if args.independent and args.capability != "research":
        parser.error("--independent 仅用于 research")
    if args.question and args.capability not in ("research", "portfolio"):
        parser.error("--question 仅用于 research 和 portfolio")
    if args.models and not args.models.is_file():
        parser.error(f"模型配置不存在：{args.models}")
    os.umask(0o077)
    output = (args.output or TRIALS / f"trial-{args.capability}-{datetime.now():%Y%m%d-%H%M%S}").resolve()
    prepare(args.capability, args.database.resolve(), output / "data", args.models)
    summary = run(args.capability, args.code, args.question, independent=args.independent)
    text = json.dumps(summary, ensure_ascii=False, indent=2, default=str)
    (output / "trial.json").write_text(text + "\n", encoding="utf-8")
    print(text)
    print(f"试跑目录：{output}")
    return 0 if summary["status"] == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
