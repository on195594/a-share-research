"""Read-only integrity check of the database, PDF store and account evidence; lists problems, never repairs.

Guards against accidental corruption and half-written files, not against someone who can
write the data directory (they could rewrite a row and its hash alike). Run it before a
backup, after a restore, or after an incident; it makes no network or model calls.
"""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from a_share_research import db, gate
from a_share_research.account import evidence
from a_share_research.evidence import material_hash

# v1 batch snapshots, then the v8 annual-pool columns; older backups lack the latter.
BATCH_JSON = ("rule", "universe", "q20", "q5", "selection", "l5", "entry", "marks",
              "s10", "sq3", "sl3", "coverage", "small_selection")


def check(database: Path, pdf_dir: Path, evidence_dir: Path | None = None) -> tuple[list[str], dict]:
    """Return (problems, counts); a missing directory or database file is itself a problem.

    evidence_dir defaults to account-evidence beside the database, as in the data directory and backups.
    """
    if not database.is_file():
        return [f"数据库不存在：{database}"], {}
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        # One read transaction: a report published mid-check must not be compared with an older run row.
        conn.execute("BEGIN")
        problems, counts = _check_rows(conn)
        hashes = _evidence_hashes(conn, problems)
        conn.execute("COMMIT")
    finally:
        conn.close()
    if hashes:
        problems.extend(evidence.inspect_files(Path(evidence_dir or database.parent / "account-evidence").absolute(),
                                               hashes))
    counts["account_evidence"] = len(hashes)
    pdfs = sorted(pdf_dir.glob("*.pdf")) if pdf_dir.is_dir() else []
    for pdf in pdfs:
        if hashlib.sha256(pdf.read_bytes()).hexdigest() != pdf.stem:
            problems.append(f"PDF {pdf.name}：内容与文件名哈希不符（下次取用时会重新下载覆盖）")
    counts["pdfs"] = len(pdfs)
    return problems, counts


def _object(text: str | None) -> dict | None:
    """The JSON object stored in a column, or None when it is unreadable or not an object."""
    try:
        value = json.loads(text) if text is not None else {}
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _check_rows(conn: sqlite3.Connection) -> tuple[list[str], dict]:
    problems = [f"SQLite integrity_check：{row[0]}" for row in conn.execute("PRAGMA integrity_check")
                if row[0] != "ok"]
    # capital_recommendations' references are generated from its JSON, which may be malformed; checked below.
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"
                                 " AND name != 'capital_recommendations' ORDER BY name").fetchall():
        for row in conn.execute(f'PRAGMA foreign_key_check("{table}")'):
            problems.append(f"{table} 第 {row[1]} 行：引用的 {row[2]} 记录不存在")
    materials: dict[int, str] = {}
    for run in conn.execute("SELECT id, identity, material FROM runs WHERE material IS NOT NULL ORDER BY id"):
        snapshot = _object(run["material"])
        if snapshot is None or not isinstance(snapshot.get("data"), dict) or not isinstance(snapshot.get("sha256"), str):
            problems.append(f"任务 {run['id']}：材料快照无法解析")
            continue
        sha = snapshot["sha256"]
        materials[run["id"]] = sha
        if material_hash(snapshot["data"]) != sha:
            problems.append(f"任务 {run['id']}：材料快照内容与其哈希不符")
        identity = _object(run["identity"])
        if identity is None:
            problems.append(f"任务 {run['id']}：运行身份无法解析")
        elif identity.get("material_sha256") not in (None, sha):
            problems.append(f"任务 {run['id']}：运行身份记录的材料哈希与快照不符")
    # Calls may store only appended rounds and cut out shared blocks; the rebuilt prompt must hash as when sent.
    calls = 0
    for call in conn.execute("SELECT id, identity FROM calls ORDER BY id"):
        calls += 1
        identity = _object(call["identity"])
        sha = identity.get("prompt_sha256") if identity else None
        try:
            prompt = db.call_prompt(conn, call["id"])
        except (ValueError, KeyError, TypeError):
            problems.append(f"模型调用 {call['id']}：提示无法还原（前一轮或共享块缺失）")
            continue
        if sha is not None and hashlib.sha256(prompt.encode()).hexdigest() != sha:
            problems.append(f"模型调用 {call['id']}：提示与调用时记录的哈希不符")
    if any(row["name"] == "replay_of" for row in conn.execute("PRAGMA table_info(runs)")):
        for run in conn.execute(
            "SELECT id FROM runs WHERE CASE WHEN identity IS NULL OR json_valid(identity)"
            " THEN replay_of IS NOT json_extract(identity, '$.replay_of') END ORDER BY id"
        ):
            problems.append(f"任务 {run['id']}：replay_of 与运行身份 JSON 不一致")
    # A database not yet opened by this version lacks the column; its reports are all unhashed.
    hashed = any(row["name"] == "body_sha256" for row in conn.execute("PRAGMA table_info(reports)"))
    covered = any(row["name"] == "coverage" for row in conn.execute("PRAGMA table_info(reports)"))
    reports = unhashed = 0
    for report in conn.execute(f"SELECT id, run_id, body, {'body_sha256' if hashed else 'NULL'} AS body_sha256"
                               " FROM reports ORDER BY id"):
        reports += 1
        if report["body_sha256"] is None:
            unhashed += 1
        elif hashlib.sha256(report["body"].encode()).hexdigest() != report["body_sha256"]:
            problems.append(f"报告 {report['id']}：正文与写入时的哈希不符")
        body = _object(report["body"])
        if body is None:
            problems.append(f"报告 {report['id']}：正文不是 JSON 对象")
        elif body.get("material_sha256") is not None and materials.get(report["run_id"]) != body["material_sha256"]:
            problems.append(f"报告 {report['id']}：引用的材料快照与任务 {report['run_id']} 记录不符")
    if covered:
        for report in conn.execute(f"SELECT id FROM reports r WHERE coverage IS NOT {db.COVERAGE} ORDER BY id"):
            problems.append(f"报告 {report['id']}：coverage 与正文重算不一致")
    for price in conn.execute("SELECT id, body FROM prices ORDER BY id"):
        if _object(price["body"]) is None:
            problems.append(f"价格参考 {price['id']}：正文不是 JSON 对象")
    # A database not yet opened by this version has no batches table.
    columns = [column for column in BATCH_JSON if column in _columns(conn, "batches")]
    if columns:
        for batch in conn.execute(f"SELECT id, {', '.join(columns)} FROM batches ORDER BY id"):
            for column in columns:
                try:
                    if batch[column] is not None:
                        json.loads(batch[column])
                except ValueError:
                    problems.append(f"批次 {batch['id']}：{column} 不是合法 JSON")
    _check_capital(conn, problems)
    from a_share_research.account.audit import inspect as inspect_account
    problems.extend(inspect_account(conn))
    from a_share_research.account.position_store import inspect as inspect_positions
    problems.extend(inspect_positions(conn))
    from a_share_research.account.projection_ids import inspect as inspect_projection_ids
    problems.extend(inspect_projection_ids(conn))
    from a_share_research.policy.v0.account_store import inspect as inspect_account_policy
    problems.extend(inspect_account_policy(conn))
    from a_share_research.policy.registry import inspect as inspect_policy
    problems.extend(inspect_policy(conn))
    from a_share_research.account.analysis import inspect as inspect_analysis
    problems.extend(inspect_analysis(conn))
    return problems, {"runs_with_material": len(materials), "calls": calls, "reports": reports,
                      "reports_without_hash": unhashed, **_check_relations(conn, problems)}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Stored columns only; an absent table (older backup) has none."""
    return {row["name"] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _check_capital(conn: sqlite3.Connection, problems: list[str]) -> None:
    """v26–v29 decision tables. Generated columns are never read: they raise on malformed JSON."""
    if _columns(conn, "capital_recommendations"):
        identities = {row[0] for row in conn.execute("SELECT identity FROM policy_versions")}
        activations = {row[0] for row in conn.execute("SELECT id FROM policy_activations")}
        for row in conn.execute("SELECT id, content_hash, snapshot, proposal, ruling"
                                " FROM capital_recommendations ORDER BY id"):
            content = {field: _object(row[field]) for field in ("snapshot", "proposal", "ruling")}
            broken = [field for field, value in content.items() if value is None]
            if broken:
                problems.append(f"资金建议 {row['id']}：{'、'.join(broken)} 不是 JSON 对象")
                continue
            try:
                matches = gate.digest(content) == row["content_hash"]
            except ValueError:  # NaN/Infinity were never written by the canonical encoder
                matches = False
            if not matches:
                problems.append(f"资金建议 {row['id']}：内容与写入时的哈希不符")
            identity, activation = content["snapshot"].get("identity"), content["snapshot"].get("activation_id")
            if not isinstance(identity, str) or identity not in identities:
                problems.append(f"资金建议 {row['id']}：引用的政策身份不存在")
            if type(activation) is not int or activation not in activations:
                problems.append(f"资金建议 {row['id']}：引用的政策激活不存在")
    if _columns(conn, "capital_decision_tasks"):
        for row in conn.execute("SELECT id, status, recommendation_id, calls FROM capital_decision_tasks ORDER BY id"):
            try:
                calls = json.loads(row["calls"])
            except (ValueError, TypeError):
                calls = None
            if not isinstance(calls, list):
                problems.append(f"资金决定任务 {row['id']}：calls 不是 JSON 数组")
            if row["recommendation_id"] is None and row["status"] == "done":
                problems.append(f"资金决定任务 {row['id']}：已完成但未关联资金建议")
    if _columns(conn, "capital_simulations"):
        for row in conn.execute("SELECT recommendation_id, state FROM capital_simulations ORDER BY recommendation_id"):
            if _object(row["state"]) is None:
                problems.append(f"资金建议 {row['recommendation_id']} 的模拟：state 不是 JSON 对象")
    if _columns(conn, "scheduled_runs"):
        for row in conn.execute("SELECT id, state, result FROM scheduled_runs ORDER BY id"):
            for field in ("state", "result"):
                if _object(row[field]) is None:
                    problems.append(f"定时任务 {row['id']}：{field} 不是 JSON 对象")


def _evidence_hashes(conn: sqlite3.Connection, problems: list[str]) -> list[str]:
    """Every account evidence hash the database commits to, as a backup must carry them."""
    from a_share_research import backup  # backup imports this module
    try:
        return backup.account_evidence(conn)
    except ValueError as exc:  # messages name the table and column, never the referenced content
        problems.append(f"账户凭证引用无法解析：{exc}")
        return []


def _check_relations(conn: sqlite3.Connection, problems: list[str]) -> dict:
    """Links no foreign key can enforce. Release backups taken before v9 have none of these columns."""
    if "company_key" not in {row["name"] for row in conn.execute("PRAGMA table_xinfo(reports)")}:
        return {}
    for row in conn.execute("SELECT r.id, r.run_id FROM reports r JOIN runs u ON u.id = r.run_id"
                            " WHERE r.company_key != u.company_key ORDER BY r.id"):
        problems.append(f"报告 {row['id']}：公司与任务 {row['run_id']} 不一致")
    for row in conn.execute("SELECT u.id, u.parent_report_id FROM runs u JOIN reports p ON p.id = u.parent_report_id"
                            " WHERE p.company_key != u.company_key ORDER BY u.id"):
        problems.append(f"任务 {row['id']}：公司与父报告 {row['parent_report_id']} 不一致")
    # Reported, not failed: deleting a report by hand legitimately leaves its continuations without a parent.
    dangling = conn.execute("SELECT u.id FROM runs u LEFT JOIN reports p ON p.id = u.parent_report_id"
                            " WHERE u.parent_report_id IS NOT NULL AND p.id IS NULL ORDER BY u.id").fetchall()
    orphaned = conn.execute("SELECT u.id FROM runs u LEFT JOIN batches b ON b.id = u.batch_id"
                            " WHERE u.batch_id IS NOT NULL AND b.id IS NULL ORDER BY u.id").fetchall()
    return {"dangling_parent_reports": [row["id"] for row in dangling],
            "orphan_batch_runs": [row["id"] for row in orphaned]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=db.DATA / "app.db")
    parser.add_argument("--pdf-dir", type=Path, default=db.DATA / "pdf")
    parser.add_argument("--evidence-dir", type=Path, help="default: account-evidence beside --db")
    args = parser.parse_args()
    problems, counts = check(args.db, args.pdf_dir, args.evidence_dir)
    print(json.dumps({"ok": not problems, "counts": counts, "problems": problems}, ensure_ascii=False, indent=2))
    raise SystemExit(1 if problems else 0)


if __name__ == "__main__":
    main()
