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
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from a_share_research import batches, capital_recommendations, db, gate, research_queries
from a_share_research.report import load_report_body
from a_share_research.account import audit, evidence, position_store
from a_share_research.account.cycle_models import CycleAnalysisState
from a_share_research.policy import registry
from a_share_research.evidence import material_hash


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


def _verify_evidence_files(
    evidence_dir: Path, hashes: list[str], verified_files: Mapping[str, Mapping[str, Any]] | None
) -> list[str]:
    if not hashes:
        return []
    if verified_files is None:
        return evidence.inspect_files(evidence_dir, hashes)
    try:
        dir_stat = os.lstat(evidence_dir)
    except OSError:
        return evidence.inspect_files(evidence_dir, hashes)
    if not stat.S_ISDIR(dir_stat.st_mode) or stat.S_IMODE(dir_stat.st_mode) != 0o700:
        return evidence.inspect_files(evidence_dir, hashes)
    recheck: list[str] = []
    problems: list[str] = []
    for sha in sorted(set(hashes)):
        expected = verified_files.get(f"account-evidence/{sha}")
        if expected is not None and expected.get("sha256") == sha and isinstance(expected.get("size"), int):
            try:
                st = os.lstat(evidence_dir / sha)
                if stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600:
                    if st.st_size != expected["size"]:
                        problems.append(f"账户凭证 {sha}：大小与已核验清单不符")
                    continue
            except OSError:
                pass
        recheck.append(sha)
    if recheck:
        problems.extend(evidence.inspect_files(evidence_dir, recheck))
    return problems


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
    pdf and account-evidence files matching expected mode and size skip duplicate hashing.
    """
    if not database.is_file():
        return [f"数据库不存在：{database}"], {}
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        # One read transaction: a report published mid-check must not be compared with an older run row.
        conn.execute("BEGIN")
        db.check_migratable(conn)
        problems, counts = _check_rows(conn)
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
    problems.extend(_verify_evidence_files(evidence_path, hashes, verified_files))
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
    blocks: dict[str, str] = {}
    for block in conn.execute("SELECT sha256, text FROM prompt_blocks"):
        blocks[block["sha256"]] = block["text"]
        if hashlib.sha256(block["text"].encode()).hexdigest() != block["sha256"]:
            problems.append(f"共享提示块 {block['sha256']}：内容与哈希不符")
    for call in conn.execute("SELECT c.id FROM calls c JOIN calls p ON p.id=c.prompt_base WHERE c.run_id!=p.run_id"):
        problems.append(f"模型调用 {call['id']}：提示链引用了其他任务")
    # Calls may store only appended rounds and cut out shared blocks; verify in O(N) over topological chains.
    calls = _verify_calls_linear(conn, blocks, problems)
    for run in conn.execute(
        "SELECT id FROM runs WHERE CASE WHEN identity IS NULL OR json_valid(identity)"
        " THEN replay_of IS NOT json_extract(identity, '$.replay_of') ELSE 1 END ORDER BY id"
    ):
        problems.append(f"任务 {run['id']}：replay_of 与运行身份 JSON 不一致")
    reports = 0
    for report in conn.execute("SELECT id, run_id, body FROM reports ORDER BY id"):
        reports += 1
        mismatch = f"报告 {report['id']}：引用的材料快照与任务 {report['run_id']} 记录不符"
        try:
            body = load_report_body(report["body"])
        except ValidationError as exc:
            loc = exc.errors(include_input=False)[0]["loc"]
            if loc == ("material_sha256",):
                problems.append(mismatch)
            elif loc:
                problems.append(f"报告 {report['id']}：正文字段 {loc[0]} 格式无效")
            else:
                problems.append(f"报告 {report['id']}：正文不是 JSON 对象")
        except ValueError:
            problems.append(f"报告 {report['id']}：正文不是 JSON 对象")
        else:
            if "material_sha256" in body and materials.get(report["run_id"]) != body["material_sha256"]:
                problems.append(mismatch)
    for report in conn.execute(f"SELECT id FROM reports r WHERE CASE WHEN json_valid(body)"
                               f" THEN coverage IS NOT {research_queries.COVERAGE} END ORDER BY id"):
        problems.append(f"报告 {report['id']}：coverage 与正文重算不一致")
    for price in conn.execute("SELECT id, body FROM prices ORDER BY id"):
        if _object(price["body"]) is None:
            problems.append(f"价格参考 {price['id']}：正文不是 JSON 对象")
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
    return problems, {"runs_with_material": len(materials), "calls": calls, "reports": reports,
                      **_check_relations(conn, problems)}


def _verify_calls_linear(conn: sqlite3.Connection, blocks: dict[str, str], problems: list[str]) -> int:
    ref_count: dict[int, int] = dict(
        conn.execute("SELECT prompt_base, COUNT(*) FROM calls WHERE prompt_base IS NOT NULL GROUP BY prompt_base")
    )
    resolved: dict[int, str] = {}
    calls = 0
    for call in conn.execute("SELECT id, prompt, prompt_base, prompt_block FROM calls ORDER BY id"):
        calls += 1
        call_id, base_id = call["id"], call["prompt_base"]
        try:
            if base_id is None or base_id in resolved:
                prompt = db.resolve_prompt(call["prompt"], call["prompt_block"], blocks.get,
                                           resolved[base_id] if base_id is not None else None)
                if ref_count.get(call_id, 0) > 0:
                    resolved[call_id] = prompt
            else:
                db.call_prompt(conn, call_id)
        except (ValueError, KeyError, TypeError):
            problems.append(f"模型调用 {call_id}：提示无法还原（前一轮或共享块缺失）")
        finally:
            if base_id is not None and base_id in resolved:
                ref_count[base_id] -= 1
                if ref_count[base_id] <= 0:
                    del resolved[base_id]
    return calls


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
        if "origin" in content["ruling"]:
            if content["proposal"].get("decision") == "keep":
                problems.append(f"资金建议 {row['id']}：维持建议不应包含裁决归因 origin")
            elif content["ruling"]["origin"] not in ("host", "ai"):
                problems.append(f"资金建议 {row['id']}：裁决归因 origin 无效")
            else:
                legs = content["ruling"].get("legs")
                reductions = content["ruling"].get("reductions") or {}
                if not isinstance(legs, list) or not isinstance(reductions, Mapping):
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
