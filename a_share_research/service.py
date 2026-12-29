"""Shared research submission and public evidence views; no model or account actions."""

import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import date, datetime
from typing import Any, get_args

from pydantic import BaseModel, ConfigDict, Field

from a_share_research import report as report_body
from a_share_research import (
    api_keys, batches, companies, db, facts, fast_admission, gate, model_profile, reading, research_queries,
)
from a_share_research.core import stock_codes
from a_share_research.core.market_data import MarketDataError, ProviderTransportError
from a_share_research.evidence import report_source_view, projection
from a_share_research.errors import RequestError
from a_share_research.research_queries import VERSION, ready, request_key
from a_share_research.reviewing import audit_view, issue_view, binding_view

# Told to every client: a dropped connection is the one failure no error receipt can reach.
REQUEST_ID = '新任务用新值；超时或断线后重试沿用原值'


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str = Field(pattern=stock_codes.KEY_PATTERN)
    request_id: str = Field(min_length=1, max_length=128, description=REQUEST_ID)
    question: str = Field(default="", max_length=4000)
    parent_report_id: int | None = Field(default=None, gt=0)
    holdings_context: bool = False
    independent: bool = False


def requester(conn: sqlite3.Connection, principal: api_keys.Principal) -> str:
    """The existing web/scan identity for a persistent credential."""
    if not api_keys.is_active(conn, principal.key_id):
        raise RequestError("研究凭据无效或已撤销", 403)
    kind, = conn.execute("SELECT kind FROM api_keys WHERE id=?", (principal.key_id,)).fetchone()
    return f"key:{principal.key_id}" if kind == "pat" else f"grant:{principal.key_id}"


def _previous_request(conn, requester: str | None, request_id: str, *, status_only: bool = False):
    key = request_key(requester, request_id) if requester is not None else request_id
    fields = "id" if status_only else "id, kind, intent, company_key, name, request"
    return conn.execute(f"SELECT {fields} FROM runs WHERE request_id=?", (key,)).fetchone()


def run_input_mode(conn, run_id: int) -> str | None:
    row = conn.execute(f"SELECT {research_queries.INPUT_MODE} FROM runs u WHERE u.id=?", (run_id,)).fetchone()
    return row[0] if row else None


def snapshot_summary(snapshot: dict | None) -> dict | None:
    """The frozen position in one line of fields; theses and account details stay in the stored snapshot."""
    if not snapshot:
        return None
    position = snapshot.get("position") or {}
    return {"status": snapshot["status"], "frozen_at": snapshot["frozen_at"], "reason": snapshot.get("reason"),
            **{key: position.get(key) for key in ("shares", "cost_price", "buy_date", "holding_days")},
            "weight_pct": (snapshot.get("weight") or {}).get("weight_pct"),
            "weight_reason": (snapshot.get("weight") or {}).get("reason"),
            "thesis_versions": [thesis["version"] for thesis in position.get("theses", [])],
            "monitor_evaluation_id": (snapshot.get("monitor") or {}).get("evaluation_id")}


def mode_view(request: str | None) -> dict:
    saved = json.loads(request or "null") or {}
    mode = research_queries.input_mode(saved)
    return {"input_mode": mode,
            "holdings_snapshot": snapshot_summary(saved.get("holdings_snapshot")) if mode != "blind" else None}


def _form_query(query: str) -> str:
    return re.sub(r"\s+", "", query).upper().removesuffix(".SH").removesuffix(".SZ").removesuffix(".BJ")


def run_link(run_id: int) -> dict:
    return {"run_id": run_id, "path": f"/runs/{run_id}"}


def request_capital_decision(conn: sqlite3.Connection, principal: api_keys.Principal) -> dict:
    """Queue the bound pool once per exchange close, or append a rerun after newer ledger postings."""
    from a_share_research import capital_recommendations, capital_snapshot, market
    from a_share_research.policy import account_view, registry

    registry.authorize(conn, principal)
    account = account_view.bound_account_id(conn)
    opened, = conn.execute('SELECT opened_at FROM account_books WHERE account_id=?', (account,)).fetchone()
    close_day = max(capital_snapshot.trading_days(opened, datetime.fromisoformat(db.now()), market.CloseHistory())).isoformat()
    with db.transaction(conn):
        registry.authorize(conn, principal)
        if account_view.bound_account_id(conn) != account:
            raise RequestError('取得交易日历期间账户绑定已变化，请重新发起', 409)
        scope, version = conn.execute("SELECT account_scope, version FROM account_books WHERE is_bound=1").fetchone()
        latest = capital_recommendations.latest_task(conn, scope, close_day)
        key = latest['request_id'] if latest else capital_recommendations.task_key(scope, close_day)
        task_version: int | None = None
        enqueue = latest is None
        if latest and latest['status'] == 'failed':
            fast_admission.require(conn, 'capital')
            conn.execute("UPDATE capital_decision_tasks SET status='queued',error=NULL,created_by=? WHERE id=?",
                         (principal.key_id, latest['id']))
        elif latest and latest['status'] not in ('queued', 'running'):
            saved = conn.execute("SELECT snapshot FROM capital_recommendations WHERE id=?",
                                 (latest['recommendation_id'],)).fetchone()
            if saved and version > 0 and capital_recommendations.postings_since(conn, account, json.loads(saved[0]))[0]:
                if not conn.execute(
                    "SELECT 1 FROM capital_decision_tasks WHERE scope=? AND close_day=? AND ledger_version=?",
                    (scope, close_day, version),
                ).fetchone():
                    key = capital_recommendations.task_key(scope, close_day, version=version)
                    task_version = version
                    enqueue = True
        if enqueue:
            fast_admission.require(conn, 'capital')
            conn.execute(
                """INSERT INTO capital_decision_tasks
                   (request_id,scope,close_day,ledger_version,created_by,created_at,status,calls)
                   VALUES(?,?,?,?,?,?,'queued','[]')""",
                (key, scope, close_day, task_version, principal.key_id, db.now()),
            )
        return dict(conn.execute('SELECT id AS task_id,status,recommendation_id,error FROM capital_decision_tasks '
                                 'WHERE request_id=?', (key,)).fetchone())


def request_research(conn, requester: str, request_id: str, code: str, *, question: str = "",
                     parent_report_id: int | None = None, holdings_context: bool = False,
                     independent: bool = False, form: bool = False, again: bool = False) -> dict:
    """Replay the accepted intent before consulting the directory, including browser name searches."""
    research_queries.validate_independent(independent, question=question, parent_report_id=parent_report_id,
                                          holdings_context=holdings_context)
    query = _form_query(code) if form else code
    previous = _previous_request(conn, requester, request_id)
    if previous:
        saved = research_queries.request_intent(previous["request"])
        queries = (previous["company_key"], saved.get("company_query", previous["name"]))
        if (previous["intent"] not in ("user_question", "continuation", "blind_second_check") or query not in queries
                or saved.get("question", "") != question.strip() or saved.get("parent_report_id") != parent_report_id
                or research_queries.input_mode(saved) != research_queries.input_mode({"holdings_context": holdings_context})
                or (previous["intent"] == "blind_second_check") != independent):
            raise RequestError("请求编号已用于不同内容，请换一个编号", 409)
        return run_link(previous["id"])

    try:
        if form:
            company, choices = companies.resolve(query)
            if company is None:
                error = "找到多家公司，请选择一家" if choices else "没有找到这家公司，请输入 6 位代码或简称"
                return {"q": code, "error": error, "choices": choices}
        else:
            company = companies.company(code)
    except companies.SourceError as exc:
        raise RequestError(str(exc)) from exc
    except ProviderTransportError as exc:
        raise RequestError("暂时无法连接巨潮资讯，请稍后重试", 503) from exc
    name = company["zwjc"].replace(" ", "")
    if companies.FINANCIAL_NAME.search(company["zwjc"]):
        if form:
            return {"q": code, "error": f"{name}属于银行、保险、券商等金融类公司，暂不支持研究。"}
        raise RequestError("金融类公司暂不支持研究")
    if form and not again and not question.strip() and parent_report_id is None and not holdings_context and not independent:
        if recent := reading.recent_report(conn, company["code"]):
            return {"q": company["code"], "recent": recent}
    run_id = submit(conn, company["code"], request_id, name=name, question=question, parent_report_id=parent_report_id,
                    holdings_context=holdings_context, independent=independent, requester=requester,
                    company_query=query if query != company["code"] else None)
    return run_link(run_id)


def submit(conn, code: str, request_id: str, *, name: str | None = None,
           question: str = "", parent_report_id: int | None = None,
           requester: str | None = None, company_query: str | None = None,
           holdings_context: bool | None = None, holdings_snapshot: dict | None = None,
           independent: bool = False) -> int:
    """Queue one research run. holdings_context=None is blind; a holdings-aware run freezes the target's position in the same write transaction unless a retry passes
    the original snapshot."""
    code = research_queries.submission_code(code, request_id, question, parent_report_id=parent_report_id)
    question = question.strip()
    research_queries.validate_independent(independent, question=question, parent_report_id=parent_report_id,
                                          holdings_context=holdings_context)
    if independent:
        if holdings_snapshot is not None:
            raise RequestError("盲研究不能携带持仓快照")
        run_request = report_body.BlindSecondCheckRun()
    else:
        shared = {"parent_report_id": parent_report_id, "holdings_snapshot": holdings_snapshot,
                  "company_query": company_query}
        if holdings_context is not None:
            shared["holdings_context"] = holdings_context
        run_request = (report_body.UserQuestionRun.model_validate(shared | {"question": question})
                       if question else report_body.ContinuationRun.model_validate(shared))
    key = request_key(requester, request_id) if requester is not None else request_id
    return _queue_submission(conn, code, key, name, run_request)


def _queue_submission(conn: sqlite3.Connection, code: str, key: str, name: str | None,
                      run_request: report_body.RunRequest) -> int:
    if not isinstance(run_request, (report_body.UserQuestionRun, report_body.ContinuationRun)):
        return research_queries.insert_research_run(conn, code, key, name, db.now(), run_request)
    if run_request.parent_report_id is not None:
        parent = conn.execute(
            f"SELECT r.company_key, r.name, r.passed, r.body, u.status, u.kind, {research_queries.INPUT_MODE} AS input_mode"
            " FROM reports r JOIN runs u ON u.id = r.run_id WHERE r.id = ?", (run_request.parent_report_id,),
        ).fetchone()
        if parent is None:
            raise RequestError("原报告不存在", 404)
        if not ready(parent["status"], parent["passed"]):
            raise RequestError("报告尚未就绪或状态不一致", 409)
        if parent["kind"] != "research":
            raise RequestError("诊断结果不能作为正式研究的追问基础", 409)
        code = code or parent["company_key"]
        name = name or parent["name"]
        if parent["company_key"] != code:
            raise RequestError("原报告与研究公司不一致")
        parent_aware = parent["input_mode"] == "holdings_context"
        if parent_aware and not run_request.holdings_context:
            raise RequestError("知仓报告不能作为盲研究的追问基础；请改用知仓模式或选择盲研究报告", 409)
    if not run_request.holdings_context and run_request.holdings_snapshot is not None:
        raise RequestError("盲研究不能携带持仓快照")
    capture = run_request.holdings_context and run_request.holdings_snapshot is None
    with db.transaction(conn) if capture and not conn.in_transaction else nullcontext():
        created_at = db.now()
        if capture and not conn.execute("SELECT 1 FROM runs WHERE request_id=?", (key,)).fetchone():
            from a_share_research import holdings_context  # account reads stay out of service import time
            snapshot = holdings_context.freeze(conn, code, frozen_at=created_at)
            run_request = run_request.model_copy(update={"holdings_snapshot": snapshot})
        return research_queries.insert_research_run(conn, code, key, name, created_at, run_request)


RETIRED_RUN_MESSAGE = "该类任务已下线（历史价格参考与诊断任务不再支持查询或重试）"


def _ensure_active_run_kind(kind: str, intent: str | None = None) -> None:
    if kind != "research" or intent in ("price", "diagnostic"):
        raise RequestError(RETIRED_RUN_MESSAGE, 410)


def retry_view(run) -> dict | None:
    """Only offer a retry when the original intent can still be submitted."""
    if run['replay_of'] is not None:
        return None
    try:
        request = report_body.executable_run_request(run['intent'], run['request'])
    except ValueError:
        return None
    label = '重试原研究问题' if isinstance(request, report_body.UserQuestionRun) and request.question else '重新运行这次研究'
    note = '重试会新建独立任务，结果不回填本批次，该候选在批次中仍显示失败、不可选；调用上限按普通研究计算。'
    return {'label': label, 'note': note if run['batch_id'] is not None else None}


def retry_run(conn, run_id: int) -> int:
    """Retry the saved task once, even across refreshed pages or concurrent clicks."""
    run = conn.execute('SELECT kind, intent, code, company_key, name, status, replay_of, request FROM runs WHERE id=?',
                       (run_id,)).fetchone()
    if run is None:
        raise RequestError('任务不存在', 404)
    _ensure_active_run_kind(run['kind'], run['intent'])
    try:
        run_request = report_body.executable_run_request(run['intent'], run['request'])
    except ValueError as exc:
        raise RequestError(str(exc), 410 if run['intent'] in report_body.READ_ONLY_INTENTS else 409) from None
    if run['status'] != 'failed' or run['replay_of'] is not None:
        raise RequestError('仅支持重试已失败的研究任务', 409)
    key = f'web-retry:{run_id}'
    with db.transaction(conn):
        previous = conn.execute('SELECT id, kind, code, company_key FROM runs WHERE request_id=?', (key,)).fetchone()
        if previous is not None:
            # The retry key is owned by run_id, so an existing research retry is this task's receipt even when
            # another version serialized its request differently (e.g. independent before and after contract 25).
            if previous['kind'] != 'research' or previous['company_key'] != run['company_key']:
                raise RequestError('重试编号已用于不同任务', 409)
            retried = previous['id']
        else:
            retried = _queue_submission(conn, run["company_key"], key, run["name"], run_request)
        # Scan events follow the retry, so their pending state tracks the task that can still finish.
        conn.execute('UPDATE scan_events SET run_id=? WHERE run_id=?', (retried, run_id))
        return retried


def _table_periods(body: report_body.Report) -> list[str]:
    return sorted({p for row in body["table"] if row["id"].startswith("T.") for p in row["values"]})


def report_view(conn: sqlite3.Connection, report_id: int, *, compact: bool = False) -> dict:
    # One SELECT gives a consistent task/report snapshot while a worker is saving a result.
    identities = "" if compact else (
        ", u.identity, (SELECT json_group_array(identity) FROM calls WHERE run_id = r.run_id) AS call_identities"
    )
    row = conn.execute(
        "SELECT r.id, r.run_id, r.code, r.name, r.created_at, r.period, r.passed, r.body,"
        f" u.kind AS purpose, u.status, u.error, u.material, u.request{identities} FROM reports r"
        " JOIN runs u ON u.id = r.run_id WHERE r.id = ?", (report_id,),
    ).fetchone()
    if row is None:
        raise RequestError("报告不存在", 404)
    if not ready(row["status"], row["passed"]):
        raise RequestError("报告尚未就绪或状态不一致", 409)
    body = report_body.load_report_body(row["body"], conn)
    stored = body["stored"]
    data = facts.load_material(conn, row["material"]).get("data", {})
    extra = data.get("extra", {})
    diagnostic = diagnostics(row["status"], stored, gaps=extra.get("gaps"),
                             announcement_searches=extra.get("announcement_searches"))
    content: dict[str, Any]
    if not row["passed"]:
        content = {key: stored.get(key, default) for key, default in zip(report_body.FAILED_FIELDS, ({}, None, []))}
    elif compact:
        content = {key: stored[key] for key in report_body.COMPACT_FIELDS if key in stored}
        audit = diagnostic["review_audit"]
        if audit and audit["version"] == "memo" and audit["rounds"]:
            content["review"] = {k: audit["rounds"][-1][k] for k in ("agree", "critique") if k in audit["rounds"][-1]}
    else:
        content = dict(stored)
        if "review_audit" in stored:
            content["review_audit"] = diagnostic["review_audit"]

    result = {"version": VERSION, "id": row["id"], "run_id": row["run_id"], "code": row["code"],
              "name": row["name"], "created_at": row["created_at"], "status": row["status"],
              "passed": bool(row["passed"]), "error": row["error"],
              "question": (json.loads(row["request"] or "{}") or {}).get("question", ""),
              **mode_view(row["request"]), "report": content, "purpose": row["purpose"]}
    source_view = report_source_view(body, data)
    sources = source_view["sources"]
    snapshot = {"market_date": body.get("market_date"), "material_sha256": body.get("material_sha256")}
    if compact:
        result["evidence"] = {
            **snapshot, "source_error": source_view["error"],
            "sources": projection(sources, compact=True),
        }
    else:
        result["evidence"] = {"table": body["table"], **snapshot,
                              "methods_used": stored.get("methods_used", extra.get("methods_used", [])),
                              "sources": projection(sources, raw=True), "source_error": source_view["error"]}
        result["identity"] = json.loads(row["identity"] or "null")
        fields = ("purpose", "provider", "model", "requested", "actual", "pi_version", "node_version",
                  "model_source", "extension", "request_parameters", "parameters", "stop_reason",
                  "profile_sha256", "code_commit")
        result["model_calls"] = [
            {key: identity[key] for key in fields if key in identity} if (identity := json.loads(value or "null")) else None
            for value in json.loads(row["call_identities"])
        ]
    result["coverage"] = {"periods": _table_periods(body), "missing": diagnostic["gaps"],
                          "announcement_searches": diagnostic["announcement_searches"],
                          "limits": "覆盖已读取的披露和财务数据；公告检索范围单独列出，历史结果不自动刷新。"}
    result["diagnostics"] = diagnostic
    if row["passed"] and (changes := reading.assumption_revisions(conn, body)):
        result["revisions"] = changes
    if compact:
        result["view"] = "compact"
        result["budget"] = run_budget(conn, row["run_id"])
        result["continuation"] = continuation(conn, row, body, stored.get("sources", extra.get("sources", {})),
                                              diagnostic["announcement_searches"])
    return result


def run_budget(conn, run_id: int) -> dict:
    default_limit = model_profile.PROFILE.limits.model_calls
    limit, profile, count = conn.execute(
        "SELECT json_extract(r.identity, '$.effective_model_call_limit'), "
        "json_extract(r.identity, '$.profile_sha256'), count(c.id) "
        "FROM runs r LEFT JOIN calls c ON c.run_id = r.id WHERE r.id = ?", (run_id,),
    ).fetchone()
    return {"model_call_limit": limit if limit is not None else default_limit,
            "profile_sha256": profile or "未记录", "model_calls_recorded": count, "run_id": run_id,
            "scope": "run",
            "limit_kind": "loop_guard_not_money_cap", "cost": None, "cost_status": "unavailable",
            "automatic_paid_restart": False,
            "note": "调用上限不是金额预算；无法据调用次数推算账单。失败后不自动创建新任务。"}


def diagnostics(status: str, body: Mapping[str, Any], *, gaps: list | None = None,
                announcement_searches: list | None = None, report_available: bool = True) -> dict:
    audit = audit_view(body.get("review_audit"))
    binding = binding_view(body.get("review_binding"))
    if audit and audit["version"] == "memo":
        binding = audit["binding"]
    if "problems" in body:
        problems = [issue_view(i) for i in body["problems"] if isinstance(i, dict)]
    elif audit and audit["version"] == "memo":
        problems = [{"id": i.get("id"), "where": i.get("where"), "problem": i["text"]}
                    for i in audit["issues"] if i.get("text")]
    else:
        problems = [i for i in audit["issues"] if i.get("status") == "unresolved"] if audit else []
    missing = body.get("gaps", gaps or [])
    gaps_basis = "report" if "gaps" in body else "material_snapshot" if gaps is not None else "unavailable"
    next_step = "历史报告不自动刷新；追问先核查是否有新披露。"
    if status in {"queued", "running"}:
        next_step = "任务处理中；按原任务编号间隔查询，不重新提交。"
    elif status == "failed":
        next_step = ("先查看 error、具体核查问题与已取证材料，缩小到一个关键缺口；继续研究须另行确认，不自动重跑。"
                     if report_available else "尚未形成报告；先查看 error 与 diagnostics.gaps，缩小到一个关键缺口；继续研究须另行确认，不自动重跑。")
    return {"status": "passed" if status == "done" else "review_failed" if status == "failed" and problems else status,
            "problems": problems,
            "failure": body.get("failure"), "review_audit": audit,
            "review_binding": binding,
            "stop_reasons": body.get("stop_reasons", []), "gaps": missing, "gaps_basis": gaps_basis, "next_step": next_step,
            "announcement_searches": body.get("announcement_searches", announcement_searches or []),
            "limits": "缺口与预算提示仅反映本次运行状态。"}


def continuation(conn, row, body: report_body.Report, saved_sources: dict, searches: list) -> dict:
    compared = reading.compare_with_parent(conn, row, body, row)
    parent = compared.get("old", {})
    previous = parent.get("body")
    baseline_status = compared["baseline_status"]
    changes = {key: compared[key] for key in ("diff", "excluded", "missing", "reason") if key in compared}
    if not row["passed"] or baseline_status != "ready":
        changes.pop("diff", None)
        changes.setdefault("reason", "至少一份报告未通过核查，不形成已核查报告差值。")
    documents = [source["document"] for key, source in saved_sources.items() if key != "D0" and source.get("document")]
    documents.append(body.get("document"))
    return {"parent_report_id": compared["parent_report_id"],
            "baseline_status": baseline_status,
            "baseline": {"generated_at": parent.get("created_at"),
                         "financial_period": max([parent["period"], *_table_periods(previous)]) if previous else None,
                         "market_date": previous.get("market_date") if previous else None,
                         "document": previous.get("document") if previous else None,
                         "announcement_searches": previous.get("announcement_searches", []) if previous else [],
                         "status": parent.get("status"), "passed": bool(parent["passed"]) if parent else None},
            "previous_checkpoints": previous["checkpoints"] if previous and baseline_status == "ready" else [],
            "previous_checkpoints_basis": "agenda_to_recheck_not_current_facts",
            "previous_risks": previous["risks"] if previous and baseline_status == "ready" else [],
            "current_checkpoints": body["checkpoints"] if row["passed"] else [],
            "table_changes": changes,
            "generated_at": row["created_at"], "financial_period": max([row["period"], *_table_periods(body)]),
            "market_date": body.get("market_date"),
            "disclosures": [{key: doc.get(key) for key in ("title", "period", "announced", "url")}
                            for doc in documents if doc],
            "announcement_searches": searches,
            "freshness_status": "historical_not_live_checked",
            "limits": "仅对比已存表格变化；观察条件须重新取证。"}


def run_view(conn, *, run_id: int) -> dict:
    row = conn.execute("SELECT u.id, u.kind, u.intent, u.code, u.name, u.status, u.step, u.error, u.created_at, u.finished_at,"
                       " u.material, u.identity, u.request, r.id AS report_id, r.body AS report_body FROM runs u LEFT JOIN reports r ON r.run_id = u.id"
                       " WHERE u.id = ?", (run_id,)).fetchone()
    if row is None:
        raise RequestError("研究任务不存在；未找到不代表原提交确定失败，请勿换编号重复提交", 404)
    _ensure_active_run_kind(row["kind"], row["intent"])
    body: dict[str, Any] = (
        dict(report_body.load_report_body(row["report_body"], conn)["stored"]) if row["report_body"] else {}
    )
    material = (json.loads(row["material"]) or {}) if row["material"] else {}
    extra = material.get("data", {}).get("extra", {})
    metadata = extra | (json.loads(row["identity"] or "{}") or {})
    for key in ("failure", "review_audit", "stop_reasons"):
        if key in metadata:
            body.setdefault(key, metadata[key])
    public = {key: row[key] for key in row.keys() if key not in {"intent", "report_body", "material", "identity", "request"}}
    return {"version": VERSION, **public, **mode_view(row["request"]),
            "budget": run_budget(conn, row["id"]),
            "diagnostics": diagnostics(row["status"], body, gaps=extra.get("gaps"),
                                       announcement_searches=extra.get("announcement_searches"),
                                       report_available=row["report_id"] is not None)}


def run_summary(conn, run_id: int) -> dict:
    row = reading.api_run(conn, run_id)
    if row is None:
        raise RequestError("任务不存在", 404)
    meta = conn.execute("SELECT intent, request FROM runs WHERE id=?", (run_id,)).fetchone()
    _ensure_active_run_kind(row["kind"], meta["intent"])
    result = {"version": VERSION, **dict(row), **mode_view(meta["request"])}
    gaps = result["gaps"]
    result["gaps"] = ([row["error"]] if row["error"] else []) + gaps
    return result


def research_status(conn, *, requester: str | None = None, request_id: str | None = None,
                    run_id: int | None = None, compact: bool = True) -> dict:
    with nullcontext() if conn.in_transaction else db.transaction(conn, immediate=False):
        if request_id is not None and run_id is None:
            previous = _previous_request(conn, requester, request_id, status_only=True)
            if previous is None:
                raise RequestError("研究任务不存在；未找到不代表原提交确定失败，请勿换编号重复提交", 404)
            run_id = previous["id"]
        elif request_id is not None or run_id is None:
            raise RequestError("run_id 与 request_id 须提供且仅提供一个")
        row = conn.execute("SELECT kind, intent FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise RequestError("研究任务不存在", 404)
        _ensure_active_run_kind(row["kind"], row["intent"])
        view = run_summary(conn, run_id) if compact else run_view(conn, run_id=run_id)
        if view["status"] == "queued":
            view["queue_ahead"] = reading.queue_ahead(conn, run_id)[0]
            view["queue_blockers"] = reading.queue_blockers(conn, "research")
        return view


def create_batch(conn, request_id: str, *, created_at: str | None = None,
                 principal: api_keys.Principal | None = None) -> int:
    """Queue one live batch per Shanghai calendar year, freezing the screening rule at admission."""
    if principal is not None and not api_keys.is_active(conn, principal.key_id):
        raise RequestError("研究凭据无效或已撤销", 403)
    created_at = created_at or db.now()
    year = datetime.fromisoformat(created_at).astimezone(db.SHANGHAI).strftime("%Y")
    row = conn.execute(
        "INSERT INTO batches (request_id, status, created_at, rule) SELECT ?, 'queued', ?, ?"
        " WHERE NOT EXISTS (SELECT 1 FROM batches WHERE strftime('%Y', created_at, '+8 hours') = ? AND status != 'failed')"
        " ON CONFLICT(request_id) DO NOTHING RETURNING id",
        (request_id, created_at, json.dumps(batches.NEW_RULE, ensure_ascii=False), year),
    ).fetchone()
    if row:
        return row["id"]
    existing = conn.execute("SELECT id FROM batches WHERE request_id = ?", (request_id,)).fetchone()
    if existing:
        return existing["id"]
    raise RequestError("本年度已有未失败批次", 409)


def research_search(conn, q: str, *, code: str | None = None, section: str | None = None,
                    history: bool = False, page: int = 1, whole_library: bool = False) -> dict:
    """Search saved research and recognize company names and codes."""
    from urllib.parse import urlencode

    if code is not None and not stock_codes.KEY_RE.fullmatch(code):
        raise RequestError("公司代码必须为六位数字")
    matched_companies = []
    if code is None and section is None:
        found = reading.library_results(conn, q.strip(), history=history, whole_library=whole_library, page=page)
        if found["error"]:
            raise RequestError(found["error"])
        for row in found["companies"]:
            matched_companies.append({key: row[key] for key in ("code", "name", "created_at", "coverage", "verdict", "passed")} |
                                     {"report_id": row["id"], "path": f"/stock/{row['code']}"})
        items, more = found["hits"], found["more"]
    else:
        items, more = reading.search_items(conn, q, code=code, section=section, history=history, page=page)
    result = {"version": VERSION, "page": page, "more": more}

    hits = []
    for hit in items:
        text = hit["text"]
        item = {key: hit[key] for key in ("report_id", "code", "name", "created_at", "period", "location")}
        item.update(excerpt=text[:200] + ("…" if len(text) > 200 else ""),
                    path=reading.item_link(hit["report_id"], hit["location"]))
        latest = hit.get("latest")
        if latest and latest["id"] != hit["report_id"]:
            item.update(latest_report_id=latest["id"], latest_passed=bool(latest["passed"]))
        hits.append(item)
    result |= {"companies": matched_companies, "items": hits, "queried_at": db.now(),
               "status": "found" if matched_companies or hits else "empty",
               "gaps": [] if matched_companies or hits else ["本页没有匹配的已有研究"]}
    if code is None and section is None:
        # The library page has no company or section filter, so a filtered list keeps only its item links.
        params = ({"q": q, "page": page} | ({"history": "true"} if history else {})
                  | ({"scope": "all"} if whole_library else {}))
        result["path"] = "/research-library?" + urlencode(params)
    return result


def _annual_admission_day(year: str, stamp: str) -> date:
    day = datetime.fromisoformat(stamp).astimezone(db.SHANGHAI).date()
    if day.strftime("%Y") != year:
        raise RequestError("仅限上海当前年度，不补跑历史年份", 409)
    return day


def _annual_window(year: int) -> tuple[date, date]:
    from a_share_research.market import CloseHistory

    try:
        sessions = sorted(CloseHistory().trading_days(date(year, 5, 1), date(year, 5, 31)))
    except MarketDataError as exc:
        raise RequestError(str(exc), 503) from exc
    if len(sessions) < 3:
        raise RequestError(f"交易日历缺少 {year} 年 5 月的第三个交易日，请稍后重试", 503)
    return sessions[2], date(year, 11, 30)


def annual_batch(conn, year: str, *, submit: bool = False, principal: api_keys.Principal | None = None) -> dict:
    """Return annual status, optionally admitting a batch if the year has no live one."""
    if not re.fullmatch(r"[0-9]{4}", year):
        raise RequestError("年份须为 YYYY", 422)
    query = """SELECT id, status, error, created_at, frozen_at, as_of, groups, h1_meta,
                      json_extract(universe, '$.research_gaps') AS research_gaps FROM batches
               WHERE strftime('%Y', created_at, '+8 hours') = ?"""
    query += " ORDER BY status = 'failed', id DESC LIMIT 1" if submit else " ORDER BY id DESC LIMIT 1"
    day = _annual_admission_day(year, db.now()) if submit else None
    row = conn.execute(query, (year,)).fetchone()
    created = False
    if day is not None and 5 <= day.month <= 11 and (row is None or row["status"] == "failed"):
        first, last = _annual_window(day.year)
        if first <= day <= last:
            # Calendar collection can race a manual admission or the end of the window.
            with db.transaction(conn):
                stamp = db.now()
                day = _annual_admission_day(year, stamp)
                row = conn.execute(query, (year,)).fetchone()
                if first <= day <= last and (row is None or row["status"] == "failed"):
                    request_id = f"annual:{year}" if row is None else f"annual:{year}:{row['id']}"
                    create_batch(conn, request_id, created_at=stamp, principal=principal)
                    row = conn.execute(query, (year,)).fetchone()
                    created = True
    summary = dict(row) if row else None
    if summary is not None:
        summary["research_gaps"] = json.loads(row["research_gaps"] or "[]")
        summary.update(batches.load({"groups": row["groups"], "h1_meta": row["h1_meta"]}))
    return {"version": VERSION, "year": year, "created": created, "batch": summary}


def request_batch(conn, requester: str, request_id: str, *, principal: api_keys.Principal | None = None) -> int:
    """Owner admission of this year's batch, allowed again after a failed one; replays by caller-scoped ID."""
    if not request_id.strip():
        raise RequestError("初筛请求编号不能为空", 400)
    key = request_key(requester, request_id)
    day = datetime.fromisoformat(db.now()).astimezone(db.SHANGHAI).date()
    previous = conn.execute(
        "SELECT id, request_id FROM batches WHERE request_id=? OR "
        "(strftime('%Y', created_at, '+8 hours')=? AND status!='failed') ORDER BY request_id=? DESC LIMIT 1",
        (key, str(day.year), key),
    ).fetchone()
    if previous:
        if previous["request_id"] == key:
            return previous["id"]
        raise RequestError("本年度已有未失败批次", 409)
    if day.month == 12:
        raise RequestError("本年度受理已结束，请在下一年 4 月 30 日后的第三个交易日起提交", 409)
    first, last = _annual_window(day.year)
    with db.transaction(conn):
        stamp = db.now()
        day = _annual_admission_day(str(day.year), stamp)
        if not first <= day <= last:
            raise RequestError(f"本年度受理日期为 {first} 至 {last}（上海时间），请在窗口内提交", 409)
        return create_batch(conn, key, created_at=stamp, principal=principal)


def open_scheduled_run(conn, principal, job, slot, now):
    key = (principal.key_id, job, slot)
    row = conn.execute('SELECT * FROM scheduled_runs WHERE principal_key_id=? AND job=? AND slot=?', key).fetchone()
    if row is not None:
        return row
    return conn.execute("""INSERT INTO scheduled_runs (principal_key_id,job,slot,status,created_at)
                           VALUES (?,?,?,'running',?) RETURNING *""", (*key, now.isoformat())).fetchone()


def scheduled_run(conn, principal, run_id):
    return conn.execute('SELECT * FROM scheduled_runs WHERE id=? AND principal_key_id=?',
                        (run_id, principal.key_id)).fetchone()


def expire_scheduled_run(conn, row):
    text = '' if row['job'] in ('stop_alert', 'ledger_check', 'annual_submit') else f"{row['slot']} 的定时任务已跨日过期，本次未推送原时段正文。\n"
    return conn.execute("""UPDATE scheduled_runs SET status='expired',finished_at=?,text=?,result=NULL,state=NULL,
                           error=NULL,error_code=NULL WHERE id=? RETURNING *""", (db.now(), text, row['id'])).fetchone()


def retry_failed_schedule(conn, row):
    return conn.execute("""UPDATE scheduled_runs SET status='running',attempts=attempts+1,
                           activation_id=NULL,evaluation_id=NULL,finished_at=NULL,error_code=NULL,error=NULL,
                           state=NULL,result=CASE WHEN job IN ('advisor_weekly','closing') THEN result END,text=NULL
                           WHERE id=? RETURNING *""", (row['id'],)).fetchone()


def previous_schedule_state(conn, row):
    query = "SELECT state FROM scheduled_runs WHERE principal_key_id=? AND job=? AND status='acked'"
    args = (row['principal_key_id'], row['job'])
    if row['job'] == 'annual_status':
        # Acks share second-resolution timestamps. The merged set orders ties.
        found = conn.execute(query + """ AND slot GLOB ? ORDER BY acked_at DESC,
                             json_array_length(state,'$.seen') DESC LIMIT 1""",
                             (*args, row['slot'][:4] + '-*')).fetchone()
        return json.loads(found[0]) if found else {}
    if row['job'] == 'stop_alert':
        from a_share_research import stop_acknowledgements
        from a_share_research.policy import account_view, models, registry

        try:
            account_id = account_view.bound_account_id(conn)
        except registry.PolicyError:
            account_id = None
        cutoffs = stop_acknowledgements.latest_action_times(conn, account_id)

        def cleared(code, level, delivered_at):
            cutoff = cutoffs.get(code)
            return level == 'stop1' and cutoff is not None and (not delivered_at or delivered_at <= cutoff)

        levels = get_args(models.StopLevel)
        day = row['slot'][:10]
        delivered = {}
        # The newest delivered check carries what each holding last read, across days as well.
        newest = conn.execute(
            query.replace('SELECT state', 'SELECT state, coalesce(finished_at, acked_at)')
            + ' AND slot<? ORDER BY slot DESC LIMIT 1',
            (*args, row['slot']),
        ).fetchone()
        previous = models.StopState.model_validate_json(newest[0]) if newest else models.StopState()
        newest_at = newest[1] if newest else None
        for raw, delivered_at in conn.execute(
            query.replace('SELECT state', 'SELECT state, coalesce(finished_at, acked_at)')
            + ' AND slot BETWEEN ? AND ?',
            (*args, day + 'T00:00', day + 'T23:55'),
        ):
            state = models.StopState.model_validate_json(raw)
            if state.date and state.date.isoformat() == day:
                for code, level in state.levels.items():
                    if cleared(code, level, delivered_at):
                        continue
                    if code not in delivered or levels.index(level) > levels.index(delivered[code]):
                        delivered[code] = level
        raw_last = previous.levels if previous.last is None else previous.last
        last = {code: level for code, level in raw_last.items() if not cleared(code, level, newest_at)}
        return models.StopState(date=day, levels=delivered, last=last).model_dump(mode='json') if delivered or last else {}
    if row['job'] == 'closing':
        # Opportunities already sent by the evening scan, which this job replaced, are not news either.
        query = query.replace('job=?', "job IN (?,'advisor_scan')")
    found = conn.execute(query + ' ORDER BY slot DESC LIMIT 1', args).fetchone()
    return json.loads(found[0]) if found else {}


def prepare_scheduled_evaluation(conn, principal, row, *, again=False):
    from a_share_research.policy import registry

    with db.transaction(conn):
        activation = registry.read_activation(conn)
        if activation is None:
            raise registry.PolicyError('生效政策尚未启用，请先读取当前指针')
        activation_id = activation['id']
        request = f"schedule:{row['id']}:{activation_id}:{row['attempts']}{':again' if again else ''}"
        previous = {}
        if row['job'] == 'stop_alert':
            # Only a committed evaluation freezes the prior input across an interruption.
            saved = row['activation_id'] == activation_id and conn.execute(
                'SELECT 1 FROM policy_evaluations WHERE created_by=? AND request_id=?',
                (principal.key_id, request)).fetchone()
            previous = json.loads(row['state']) if saved else previous_schedule_state(conn, row)
        conn.execute('UPDATE scheduled_runs SET activation_id=?,state=? WHERE id=?',
                     (activation_id, gate.canonical(previous), row['id']))
    return request, activation_id, previous


def scheduled_scan(conn, principal, row):
    """The run's own scan once it has finished, submitting it on first call."""
    from a_share_research import scans

    scan_id = row['scan_id']
    if scan_id is None:
        scan_id = scans.submit_request(conn, requester(conn, principal), f"schedule:closing:{row['slot']}")
        conn.execute('UPDATE scheduled_runs SET scan_id=? WHERE id=?', (scan_id, row['id']))
    return scans.completed_view(conn, scan_id)


def undelivered_scans(conn, principal, row) -> list[int]:
    """Finished scans no delivered message covered, this run's included, so an undelivered evening is not lost."""
    delivered, = conn.execute("""SELECT max(scan_id) FROM scheduled_runs WHERE principal_key_id=?
                                 AND job IN ('closing','advisor_scan') AND status='acked'""", (principal.key_id,)).fetchone()
    if row['scan_id'] is None:
        return []
    return [scan for scan, in conn.execute("SELECT id FROM scans WHERE id>? AND id<=? AND status IN ('done','failed') ORDER BY id",
                                           (row['scan_id'] - 1 if delivered is None else delivered, row['scan_id']))]


def save_schedule_result(conn, run_id, result):
    conn.execute('UPDATE scheduled_runs SET result=? WHERE id=?', (gate.canonical(result), run_id))


def finish_scheduled_run(conn, run_id, *, status, evaluation_id, finished_at, error_code, error, state, result, text):
    conn.execute("""UPDATE scheduled_runs SET status=?,evaluation_id=?,finished_at=?,error_code=?,error=?,
                    state=?,result=?,text=? WHERE id=?""",
                 (status, evaluation_id, finished_at, error_code, error,
                  gate.canonical(state), gate.canonical(result), text, run_id))


def reword_scheduled_run(conn, run_id, text, state):
    # An acknowledgement may land while the message is worded again; what was delivered stays as it was.
    conn.execute("UPDATE scheduled_runs SET text=?,state=? WHERE id=? AND status='ready'",
                 (text, gate.canonical(state), run_id))


def ack_scheduled_run(conn, principal, run_id):
    row = scheduled_run(conn, principal, run_id)
    if row is None:
        raise RequestError('此凭据没有对应的定时运行', 404)
    if row['status'] == 'acked':
        return row
    if row['status'] != 'ready':
        raise RequestError('仅可确认 ready 状态的定时运行', 409)
    state = row['state']
    if row['job'] == 'annual_status':
        # Two different events can be ready before either delivery is acknowledged.
        seen = set(previous_schedule_state(conn, row).get('seen', [])) | set(json.loads(state).get('seen', []))
        state = gate.canonical({'seen': sorted(seen)})
    if row['job'] == 'closing':
        conn.executemany('INSERT OR IGNORE INTO review_deliveries(run_id,scheduled_run_id,delivered_at) VALUES (?,?,?)',
                         [(run, run_id, db.now()) for run in json.loads(state).get('reviews', [])])
    return conn.execute("UPDATE scheduled_runs SET status='acked',acked_at=?,state=? WHERE id=? RETURNING *",
                        (db.now(), state, run_id)).fetchone()
