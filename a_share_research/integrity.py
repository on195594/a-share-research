"""Read-only integrity check of the database, PDF store and account evidence; lists problems, never repairs.

Guards against accidental corruption and half-written files, not against someone who can
write the data directory (they could rewrite a row and its hash alike). Run it before a
backup, after a restore, or after an incident; it makes no network or model calls.
"""

import argparse
from collections.abc import Mapping
import hashlib
import json
import os
import sqlite3
import stat
from datetime import date
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from a_share_research import batches, capital_recommendations, db, facts, gate, research_queries
from a_share_research.report import coverage, load_report_body
from a_share_research.account import audit, evidence, position_store
from a_share_research.account.cycle_models import CycleAnalysisState
from a_share_research.account.reconciliation import money
from a_share_research.policy import registry


def _verify_pdf_file(pdf: Path, expected: Mapping[str, Any] | None) -> str | None:
    if expected is not None and expected.get("sha256") == pdf.stem and isinstance(expected.get("size"), int):
        try:
            st = os.lstat(pdf)
        except OSError as exc:
            return f"PDF {pdf.name}：无法读取原件（{exc.strerror}）"
        if stat.S_ISREG(st.st_mode):
            if st.st_size != expected["size"]:
                return f"PDF {pdf.name}：大小与已核验清单不符"
            return None
    try:
        with pdf.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pdf.stem:
                return f"PDF {pdf.name}：内容与文件名哈希不符"
    except OSError as exc:
        return f"PDF {pdf.name}：无法读取原件（{exc.strerror}）"
    return None


def check(
    database: Path,
    pdf_dir: Path,
    evidence_dir: Path | None = None,
    *,
    verified_files: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[str], dict]:
    """Return (problems, counts); a missing directory or database file is itself a problem.

    evidence_dir defaults to account-evidence beside the database, as in the data directory and backups.
    When verified_files is passed by an in-process caller that just streamed and hashed those bytes,
    PDF files matching expected size skip duplicate hashing.
    """
    if not database.is_file():
        return [f"数据库不存在：{database}"], {}
    conn = db.probe(database)
    try:
        # One read transaction: a report published mid-check must not be compared with an older run row.
        conn.execute("BEGIN")
        db.check_migratable(conn)
        problems, counts = _check_rows(conn)
        problems.extend(facts.inspect(conn))
        hashes = _evidence_hashes(conn, problems)
        try:
            required_pdfs = research_queries.referenced_pdfs(conn)
        except (TypeError, ValueError) as exc:
            problems.append(f"PDF 原件引用无法解析：{exc}")
            required_pdfs = []
        conn.execute("COMMIT")
    except (RuntimeError, sqlite3.DatabaseError) as exc:
        return [f"数据库完整性检查失败：{exc}"], {}
    finally:
        conn.close()
    evidence_path = Path(evidence_dir or database.parent / "account-evidence").absolute()
    problems.extend(evidence.inspect_files(evidence_path, hashes))
    counts["account_evidence"] = len(hashes)
    pdfs = sorted(pdf_dir.glob("*.pdf")) if pdf_dir.is_dir() else []
    for sha in sorted(set(required_pdfs) - {path.stem for path in pdfs}):
        problems.append(f"PDF {sha}.pdf：缺少已引用的原件")
    for pdf in pdfs:
        expected = verified_files.get(f"pdf/{pdf.name}") if verified_files is not None else None
        if problem := _verify_pdf_file(pdf, expected):
            problems.append(problem)
    counts["pdfs"] = len(pdfs)
    return problems, counts


def _object(text: str | None) -> dict | None:
    """The JSON object stored in a column, or None when it is unreadable or not an object."""
    try:
        value = gate.loads_strict(text) if text is not None else {}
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
    calls = conn.execute("SELECT count(*) FROM calls").fetchone()[0]
    reports = 0
    for report in conn.execute("SELECT id, period, coverage, body FROM reports ORDER BY id"):
        reports += 1
        try:
            body = load_report_body(report["body"], conn)
            if report["coverage"] != coverage(report["period"], body["table"]):
                problems.append(f"报告 {report['id']}：coverage 与正文重算不一致")
        except facts.FactError as exc:
            problems.append(f"报告 {report['id']}：{exc}")
        except ValidationError as exc:
            loc = exc.errors(include_input=False)[0]["loc"]
            if loc:
                problems.append(f"报告 {report['id']}：正文字段 {loc[0]} 格式无效")
            else:
                problems.append(f"报告 {report['id']}：正文不是 JSON 对象")
        except ValueError:
            problems.append(f"报告 {report['id']}：正文不是 JSON 对象")
    for batch in conn.execute("SELECT * FROM batches ORDER BY id"):
        try:
            batches.load(batch)
        except (ValueError, TypeError, AttributeError):
            problems.append(f"批次 {batch['id']}：快照 JSON 或跟踪组无效")
    _check_capital(conn, problems)
    total, bound = conn.execute("SELECT count(*), count(*) FILTER (WHERE is_bound=1) FROM account_books").fetchone()
    if total and bound != 1:
        problems.append("账户账本须且仅须绑定一个账户")
    problems.extend(audit.inspect(conn))
    problems.extend(position_store.inspect(conn))
    problems.extend(registry.inspect(conn))
    _check_cycle_history(conn, problems)
    _check_stop_acknowledgements(conn, problems)
    return problems, {"calls": calls, "reports": reports, **_check_relations(conn, problems)}


def _check_stop_acknowledgements(conn: sqlite3.Connection, problems: list[str]) -> None:
    for row in conn.execute(
        "SELECT id, status, stop_price, review_on, recheck_price FROM stop_acknowledgements ORDER BY id"
    ):
        label = f"止损处理登记 {row['id']}"
        try:
            if money(row["stop_price"]) <= 0:
                problems.append(f"{label}：止损价必须为正")
        except ValueError:
            problems.append(f"{label}：止损价无效")
        if row["status"] == "acknowledged":
            try:
                date.fromisoformat(row["review_on"])
            except (TypeError, ValueError):
                problems.append(f"{label}：复核日无效")
            if row["recheck_price"] is not None:
                try:
                    if money(row["recheck_price"]) <= 0:
                        problems.append(f"{label}：重检价必须为正")
                except ValueError:
                    problems.append(f"{label}：重检价无效")


def _check_cycle_history(conn: sqlite3.Connection, problems: list[str]) -> None:
    rows = conn.execute("SELECT account_id,cycle_id,company_key,version,request,request_hash,snapshot"
                        " FROM account_analysis_history ORDER BY account_id,cycle_id,version")
    for (account, cycle), revisions in groupby(rows, itemgetter('account_id', 'cycle_id')):
        previous_version = -1
        company = frozen = checked_through = None
        for row in revisions:
            label = f"账户 {account} 周期 {cycle} v{row['version']}"
            if previous_version == -1:
                company = row['company_key']
            if row['version'] != previous_version + 1 or row['company_key'] != company:
                problems.append(label + "：持仓周期版本或公司身份不一致")
            previous_version = row['version']
            try:
                if gate.digest(gate.loads_strict(row['request'])) != row['request_hash']:
                    problems.append(label + "：请求哈希不一致")
            except (TypeError, ValueError):
                problems.append(label + "：无效的周期分析请求")
            try:
                baseline = CycleAnalysisState.model_validate_json(row['snapshot']).policy_baseline
            except ValueError:
                problems.append(label + "：无效的周期分析快照")
                continue
            if baseline is None:
                if frozen is not None:
                    problems.append(label + "：已冻结的周期政策基线被清空")
                continue
            fields = baseline.model_dump(exclude={'dividend_checked_through'})
            if frozen is None:
                frozen = fields
            elif fields != frozen:
                problems.append(label + "：周期政策基线的冻结字段被修改")
            day = baseline.dividend_checked_through
            if checked_through is not None and (day is None or day < checked_through):
                problems.append(label + "：分红核对水位回退")
            else:
                checked_through = day


def _check_capital(conn: sqlite3.Connection, problems: list[str]) -> None:
    """v26–v29 decision tables. Generated columns are never read: they raise on malformed JSON."""
    identities = {row[0] for row in conn.execute("SELECT identity FROM policy_versions")}
    activations = {row[0] for row in conn.execute("SELECT id FROM policy_activations")}
    for row in conn.execute("SELECT id, snapshot, proposal, ruling"
                            " FROM capital_recommendations ORDER BY id"):
        content = {field: _object(row[field]) for field in ("snapshot", "proposal", "ruling")}
        broken = [field for field, value in content.items() if value is None]
        if broken:
            problems.append(f"资金建议 {row['id']}：{'、'.join(broken)} 不是 JSON 对象")
            continue
        if content["proposal"].get("decision") == "keep":
            try:
                unchanged = money(content["snapshot"]["cash"]) == money(content["ruling"]["cash_after"])
            except (KeyError, ValueError):
                unchanged = False
            if not unchanged:
                problems.append(f"资金建议 {row['id']}：维持建议的裁决现金与快照不一致")
        identity, activation = content["snapshot"].get("identity"), content["snapshot"].get("activation_id")
        if not isinstance(identity, str) or identity not in identities:
            problems.append(f"资金建议 {row['id']}：引用的政策身份不存在")
        if type(activation) is not int or activation not in activations:
            problems.append(f"资金建议 {row['id']}：引用的政策激活不存在")
        if "origin" in content["ruling"]:
            if content["proposal"].get("decision") == "keep":
                problems.append(f"资金建议 {row['id']}：维持建议不应包含裁决归因 origin")
            elif content["ruling"]["origin"] not in ("host", "ai"):
                problems.append(f"资金建议 {row['id']}：裁决归因 origin 无效")
            else:
                legs = content["ruling"].get("legs")
                reductions = content["ruling"].get("reductions", {})
                if (not isinstance(legs, list) or not isinstance(reductions, Mapping)
                        or not all(isinstance(ref, Mapping) for ref in reductions.values())):
                    problems.append(f"资金建议 {row['id']}：裁决腿或参考减仓无效，无法校验 origin")
                else:
                    try:
                        expected_origin = capital_recommendations.derive_origin(legs, reductions)
                    except (KeyError, TypeError, ValueError):
                        problems.append(f"资金建议 {row['id']}：裁决腿或参考减仓无效，无法校验 origin")
                    else:
                        if content["ruling"]["origin"] != expected_origin:
                            problems.append(
                                f"资金建议 {row['id']}：裁决归因 origin（{content['ruling']['origin']}）"
                                f"与裁决腿推导结果（{expected_origin}）不一致"
                            )
        if "candidate_evidence" in content["snapshot"]:
            try:
                capital_recommendations.validate_candidate_evidence(
                    content["snapshot"]["candidate_evidence"],
                    holdings=content["snapshot"].get("holdings"),
                    candidate_closes=content["snapshot"].get("candidate_closes"),
                    ready_codes=content["snapshot"].get("ready_codes"),
                    ruling_legs=content["ruling"].get("legs"),
                )
            except (TypeError, ValueError) as exc:
                problems.append(f"资金建议 {row['id']}：冻结候选证据无效（{exc}）")
    for row in conn.execute("SELECT id, status, recommendation_id, calls FROM capital_decision_tasks ORDER BY id"):
        try:
            calls = json.loads(row["calls"])
        except (ValueError, TypeError):
            calls = None
        if not isinstance(calls, list):
            problems.append(f"资金决定任务 {row['id']}：calls 不是 JSON 数组")
        if row["recommendation_id"] is None and row["status"] == "done":
            problems.append(f"资金决定任务 {row['id']}：已完成但未关联资金建议")
    for row in conn.execute("SELECT id, recommendation_id, response, note FROM capital_responses ORDER BY id"):
        if row["response"] not in capital_recommendations.RESPONSE_LABELS:
            problems.append(f"资金处理记录 {row['id']}：选项无效")
        rec = conn.execute("SELECT proposal FROM capital_recommendations WHERE id=?",
                           (row["recommendation_id"],)).fetchone()
        proposal = _object(rec["proposal"]) if rec is not None else None
        if proposal is None or proposal.get("decision") != "change":
            problems.append(f"资金处理记录 {row['id']}：关联的资金建议不存在或不是调仓决定")
    for row in conn.execute("SELECT recommendation_id, state FROM capital_simulations ORDER BY recommendation_id"):
        if _object(row["state"]) is None:
            problems.append(f"资金建议 {row['recommendation_id']} 的模拟：state 不是 JSON 对象")
    for row in conn.execute("SELECT id, state, result FROM scheduled_runs ORDER BY id"):
        for field in ("state", "result"):
            if _object(row[field]) is None:
                problems.append(f"定时任务 {row['id']}：{field} 不是 JSON 对象")


def _evidence_hashes(conn: sqlite3.Connection, problems: list[str]) -> list[str]:
    """Every account evidence hash the database commits to, as a backup must carry them."""
    try:
        return evidence.referenced_hashes(conn)
    except ValueError as exc:  # messages name the table and column, never the referenced content
        problems.append(f"账户凭证引用无法解析：{exc}")
        return []


def _check_relations(conn: sqlite3.Connection, problems: list[str]) -> dict:
    """Check relationships that span JSON-derived identifiers."""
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
