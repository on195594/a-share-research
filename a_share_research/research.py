"""Gather one company's evidence, run its research agent and atomically publish the reviewed result."""

import argparse
import json
import logging
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import date

from a_share_research import eval_report
from a_share_research import report as report_body
from a_share_research import (
    db, disclosure_checks, evidence, market, model_profile, research_queries, runner_process,
    sources, stance as stances, valuation,
)
from a_share_research.core import stock_codes
from a_share_research.core.providers.tushare_common import TushareHTTPError
from a_share_research.prompts import render_prompt
from a_share_research.research_mcp import ResearchSession
from a_share_research.reviewing import ReviewLedger, digest
from a_share_research.material import (Material, ResearchError, ScopeError, estimate_rows, estimate_source, gather,
                                        replay_material)
from a_share_research.drafts import _verified_facts, open_questions, published
from a_share_research.checking import SECTIONS
from a_share_research.research_tools import method_cards_dir, run_method_catalog

log = logging.getLogger(__name__)

EVAL_SET = ["600519", "000858", "600900", "601088", "000333", "002236", "603606", "600276", "002594", "600309", "600036"]


def _mode(holdings: bool) -> str:
    """Automatic inputs (prior, feedback context) come from the run's own input mode."""
    return research_queries.HOLDINGS_AWARE if holdings else f"NOT ({research_queries.HOLDINGS_AWARE})"


def _research_context(conn, code: str, parent_id: int | None, *, holdings: bool = False) -> list[dict]:
    code = stock_codes.normalize_key(code)
    # The explicit parent passed submit's mode check; recent corrections follow this run's mode.
    parents = conn.execute(
        "SELECT r.id, r.body, r.passed, r.coverage, r.company_key, u.request FROM reports r JOIN runs u ON u.id = r.run_id"
        " WHERE r.company_key = ? AND u.kind = 'research' AND (r.id = ? OR (r.passed = 1 AND u.status = 'done'"
        f" AND json_type(u.request, '$.feedback') = 'object' AND {_mode(holdings)})) ORDER BY (r.id = ?) DESC, r.id DESC LIMIT 3",
        (code, parent_id, parent_id),
    ).fetchall()
    context = []
    for parent in parents:
        body = report_body.load(parent["body"])
        content = body if parent["passed"] else body.get("facts", {})
        claims = {k: content.get(k) for k in ("summary", "answer", "methods", "checkpoints", "prior_status", *SECTIONS)}
        # Retired methods must not return through automatic same-company context.
        if parent["id"] != parent_id:
            claims["methods"] = None
        # Public intent only: a holdings-aware parent's snapshot never travels as context.
        request = {k: v for k, v in (json.loads(parent["request"] or "{}") or {}).items()
                   if k not in ("holdings_context", "holdings_snapshot")}
        entry = {"report_id": parent["id"], "request": request,
                 "basis": "report" if parent["passed"] else "facts",
                 "claims_to_recheck": claims}
        if parent["id"] == parent_id:
            entry.update(_baseline_window(parent, body))
        if agenda := _corrected_agenda(conn, body):
            entry["prior_agenda"] = agenda
        context.append(entry)
    return context


def _corrected_agenda(conn, body: dict) -> dict | None:
    """The old items a corrected report's prior_status refs point into, unavailable in its own risks and checkpoints."""
    row = conn.execute("SELECT id, body, created_at, coverage, company_key FROM reports WHERE id = ?",
                       ((body.get("prior") or {}).get("report_id"),)).fetchone()
    if row is None:
        return None
    item = _agenda(row)
    item.pop("valuation_anchor", None)
    return {"note": "prior_status 的 ref 指这里的旧条目（上一份报告），不是 claims_to_recheck 里的 risks 或 checkpoints", **item}


def _baseline_window(row, body: dict) -> dict:
    # Each search has its own until, keyword and truncation status. A peer's search cannot cover this company.
    return {"period": row["coverage"], "announcement_searches": [
        search for search in body.get("announcement_searches", []) if search.get("code") == row["company_key"]
    ]}


def _valuation_anchor(body: dict, researched: str) -> dict | None:
    """Priced valuation summary from a prior report for same-period continuation drift checks."""
    value = body.get("valuation")
    support_below = ((body.get("valuation_calc") or {}).get("v2") or {}).get("support_below")
    if (not isinstance(value, dict) or "not_priced" in value
            or not isinstance(support_below, (int, float)) or isinstance(support_below, bool) or support_below <= 0):
        return None
    scenarios = value.get("scenarios")
    inputs = ("basis", "years", "payout_pct")
    fields = ("profit", "exit_pe", "probability")
    if not isinstance(scenarios, dict) or any(k not in value for k in inputs):
        return None
    anchored = {}
    for name in valuation.SCENARIOS:
        scenario = scenarios.get(name)
        if not isinstance(scenario, dict) or any(k not in scenario for k in fields):
            return None
        anchored[name] = {k: scenario[k] for k in fields}
    return {**{k: value[k] for k in inputs}, "scenarios": anchored,
            "hurdle_price": round(float(support_below), 4), "researched": researched}


def _agenda(row) -> dict:
    body = report_body.load(row["body"])
    researched = row["created_at"][:10]
    out = {"report_id": row["id"], "researched": researched, **_baseline_window(row, body),
           "market_date": body.get("market_date"),
           "risks": [item["text"] for item in body.get("risks", [])],
           "checkpoints": [item["text"] for item in body.get("checkpoints", [])]}
    if anchor := _valuation_anchor(body, researched):
        out["valuation_anchor"] = anchor
    return out


def _prior_source_urls(conn, report_id: int) -> list[str]:
    """Sorted URLs of main document (D0) and supplementary sources in the prior report, kept outside model prompts."""
    row = conn.execute("SELECT body FROM reports WHERE id = ?", (report_id,)).fetchone()
    if row is None:
        return []
    body = report_body.load(row["body"])
    docs = [body.get("document")] + [
        item.get("document") for item in (body.get("sources") or {}).values()
        if isinstance(item, dict) and (item.get("pages") or not item.get("disposition"))
    ]
    return sorted({
        url for doc in docs
        if isinstance(doc, dict) and isinstance((url := doc.get("url")), str) and url
    })


def _prior_report(conn, code: str, run_id: int, *, holdings: bool = False, parent_id: int | None = None) -> dict | None:
    """Same-mode prior agenda, from the explicit parent or the latest formal report before this run."""
    code = stock_codes.normalize_key(code)
    selection = (research_queries.FORMAL_REPORT if parent_id is None
                 else "r.id = ? AND r.passed = 1 AND u.status = 'done' AND u.kind = 'research'")
    row = conn.execute(
        "SELECT r.id, r.body, r.created_at, r.coverage, r.company_key FROM reports r JOIN runs u ON u.id = r.run_id"
        f" WHERE r.company_key = ? AND r.run_id < ? AND {selection} AND {_mode(holdings)} ORDER BY r.id DESC LIMIT 1",
        (code, run_id) if parent_id is None else (code, run_id, parent_id),
    ).fetchone()
    return _agenda(row) if row else None


EVENT_QUESTION = render_prompt("event_question.j2").rstrip("\n")
FINANCIAL_CHECKS = ("T.roe", "T.core_profit", "T.op_cash", "T.capex", "T.fcf")


def financial_checks(table: list[dict], period: str) -> dict:
    """Same-basis cumulative comparison inputs a financial disclosure calls for, with missing reasons."""
    compare = f"{int(period[:4]) - 1}{period[4:]}"
    rows = {r["id"]: r for r in table}
    return {"period": period, "compare": compare, "metrics": [
        {"metric": metric, "label": rows.get(metric, {}).get("label", metric), "periods": {
            p: "available" if p in rows.get(metric, {}).get("values", {})
            else rows.get(metric, {}).get("unavailable", {}).get(p, "财务表无该期数值，须读原文核对或写明无法判断")
            for p in (period, compare)}}
        for metric in FINANCIAL_CHECKS]}


def _fetch_estimates(code: str, period: str) -> tuple[list[dict], tuple[bool | None, str | None], str] | None:
    """Normalized forecast/express observations of one period; None when they cannot be obtained."""
    try:
        raw = sources.earnings_estimates(code, period)
        basis = disclosure_checks.revenue_basis(raw["income"], code=code, period=period)
        matched = basis[0] if basis[1] == period else None
        observations = (disclosure_checks.normalize_forecast(raw["forecast"], code)
                        + disclosure_checks.normalize_express(raw["express"], code, revenue_basis_matches=matched))
    except sources.SourceError as exc:
        log.warning("forecast/express %s %s unavailable: %s", code, period, market.redact_error(exc))
        return None
    return observations, basis, db.now()


def _disclosure_facts(material: Material, period: str, announced: str, title: str, fetched) -> dict:
    """Register the announced estimate as table rows, or say why the original text must be read instead."""
    code = stock_codes.normalize_key(material.code)
    if fetched is None:
        reason = "未能取得结构化预告/快报数据，请调用 read_disclosure 核对原文"
        gaps = material.extra.setdefault("gaps", [])
        if (gap := f"{code} {period}：{reason}") not in gaps:
            gaps.append(gap)
        return {"period": period, "rows": [], "reason": reason}
    observations, basis, retrieved_at = fetched
    rows, reason = estimate_rows(observations, code=code, period=period, announced=announced,
                                 revenue_basis=basis, retrieved_at=retrieved_at,
                                 expected_source=estimate_source(title))
    if reason:
        return {"period": period, "rows": [], "reason": f"{reason}；请调用 read_disclosure 读公告原文核对"}
    held = {r["id"] for r in material.table}
    material.table.extend(r for r in rows if r["id"] not in held)
    return {"period": period, "rows": [
        {"ref": r["id"], "period": period, "label": r["label"], "value": r["exact_values"][period], "unit": r["unit"],
         **({"note": r["note"]} if "note" in r else {})} for r in rows]}


def scan_events(conn, material: Material, frozen: list[dict]) -> list[dict]:
    """Catalog frozen and still-open events using only public announcement identities and disclosed figures."""
    merged = {e["id"]: e for e in frozen}
    for event in research_queries.open_events(conn, material.code):
        ctx = report_body.event_context(event)
        if ctx.get("url"):
            merged = {k: v for k, v in merged.items() if not (k == 0 and v.get("url") == ctx["url"])}
        merged.setdefault(ctx["id"], ctx)
    if not merged:
        return []
    catalog = material.extra["catalog"]
    result = []
    estimates = {}
    for event in sorted(merged.values(), key=lambda e: (e["announced"], e["id"])):
        key = next((k for k, v in catalog.items() if v.get("url") == event["url"]), None)
        if key is None:
            key = f"D{max([int(k[1:]) for k in catalog] + [0]) + 1}"
            catalog[key] = sources.Document(
                code=material.code, name=material.name, title=event["title"], period=sources.title_period(event["title"]),
                announced=event["announced"], url=event["url"]).info()
        item = dict(event, source=key)
        period = report_body.period_of(event["title"]) if event["kind"] in ("periodic", "forecast") else None
        if period:
            item["financial_checks"] = financial_checks(material.table, period)
        if event["kind"] == "forecast":
            if period is None:
                item["disclosure_facts"] = {"period": None, "rows": [], "reason": (
                    f"无法从标题识别财务期间，未生成结构化锚点；请调用 read_disclosure(source={key}) 读公告原文核对")}
            else:
                if period not in estimates:
                    estimates[period] = _fetch_estimates(stock_codes.normalize_key(material.code), period)
                item["disclosure_facts"] = _disclosure_facts(material, period, event["announced"], event["title"],
                                                             estimates[period])
        result.append(item)
    return result


def prior_question(prior: dict) -> str:
    """The question a continuation asks when the user brought none."""
    cutoff = max((s["until"] for s in prior.get("announcement_searches", []) if s.get("until")), default=None)
    scope = (f"本公司公告检索最晚至 {cutoff}，覆盖范围以各次查询的关键词和实际返回目录为准"
             if cutoff else "本公司公告检索截止日未记录")
    return (f"上次研究的财报期为 {prior['period']}，{scope}。优先核查新增或更正披露，"
            "沿用本次材料已有的原文与表值，按缺口补读历史原文。哪些风险与检查点发生了变化？")


def publish(conn, run_id: int, material: Material, period: str, passed: bool,
            verdict: str | None, body: dict, *, judgment: dict) -> None:
    """Save the report and finish its run together, so a crash never leaves one without the other."""
    body["schema_version"] = report_body.SCHEMA_VERSION
    body["judgment"] = judgment
    report_body.validate(body)
    with db.transaction(conn):
        db.save_report(conn, run_id, material.code, material.name, period, passed, verdict, body)
        db.update_run(conn, run_id, status="done" if passed else "failed", step=None, finished_at=db.now(),
                      error=None if passed else "研究核查未通过，不展示结论")


def calculate_valuation(value: dict, material: Material, *, replay: bool = False) -> dict:
    """Optional evidence can be missing; a broken computation must not reach publication."""
    comparison = {"status": "none", "years": {}}
    if "not_priced" not in value:
        if replay:
            comparison = {"status": "unavailable", "reason": "历史快照重放不获取新的卖方预测"}
        else:
            try:
                response = sources.report_rc_window(material.market_date, code=material.code)
            except sources.ReportRCUnavailable as exc:
                comparison = {"status": "unavailable", "reason": str(exc)}
            else:
                comparison = valuation.consensus(response["rows"], valuation.years(material.table),
                                                 material.market_date, coverage=response)
                if response.get("reason"):
                    comparison["reason"] = response["reason"]
    try:
        refs = {key: next((row["values"].get(material.market_date) for row in material.table
                          if row["id"] == f"M.pe_ttm_5y_{key}"), None) for key in ("p30", "p50", "p70")}
        reference = {k: float(v) for k, v in refs.items()} if all(v is not None for v in refs.values()) else None
        return valuation.compute(value, material.table, material.market_date, pe_reference=reference, consensus=comparison)
    except valuation.CalculationError as exc:
        log.warning("valuation %s failed: %s", material.code, exc)
        return {"rule": valuation.RULE, "error": str(exc)}


def stance_calc(stance: dict, calc: dict | None, market_date: str) -> dict:
    """Freeze what the stance will be scored against: the program's wait price and its expiry."""
    out = {"action": stance["action"]}
    if stance["action"] == "等价格":
        out["price"] = ((calc or {}).get("v2") or {}).get("support_below")
        day = date.fromisoformat(market_date)
        month = day.month - 1 + stances.WAIT_MONTHS
        out["valid_until"] = date(day.year + month // 12, month % 12 + 1, min(day.day, 28)).isoformat()
    elif stance["action"] == "现在分批" and "add_trigger" in stance:
        out["add_trigger"] = deepcopy(stance["add_trigger"])
    return out


def _coverage_period(material: Material) -> str:
    periods = (p for row in material.table if row["id"].startswith("T.") for p in row["values"])
    return max(material.doc.period, max(periods, default=material.doc.period))


def _causes(exc: BaseException | None):
    while exc is not None:
        yield exc
        exc = exc.__cause__ or exc.__context__


def _request_question(request: report_body.RunRequest, payload: dict) -> str:
    """The question a fresh run asks; replays keep the one frozen in their material."""
    if isinstance(request, (report_body.BatchScreenRun, report_body.EventReviewRun, report_body.DiscoveryScreenRun)):
        # Pre-v32 server-rendered prompts are read back from the stored payload, never part of the blind request.
        question = payload.get("question")
        if question is not None and not isinstance(question, str):
            raise ResearchError("已存研究问题格式无效")
        if isinstance(request, report_body.DiscoveryScreenRun) and request.trigger:
            trigger = request.trigger.model_dump(mode="json", exclude_defaults=True)
            return render_prompt("discovery_question.j2", event=trigger, trap=trigger.get("windfall"),
                                 one_off=request.trigger.one_off).strip()
        return question or ""
    if isinstance(request, (report_body.UserQuestionRun, report_body.ContinuationRun, report_body.FeedbackRun,
                            report_body.CapitalFollowupRun)):
        return request.question
    return ""


@dataclass
class _Attempt:
    """What a failed execution keeps: its identity, the material once accepted and the session once opened."""
    identity: dict
    material: Material | None = None
    session: ResearchSession | None = None


@dataclass(frozen=True)
class _Restored:
    """What research and publication need from the stored request; the raw payload stays in _restore."""
    replay_of: int | None
    parent_id: int | None
    active: model_profile.ActiveProfile
    deadline: float


def _restore(conn, run_id: int, run, attempt: _Attempt, replay_of: int | None) -> _Restored:
    """Restore the typed request and build the run's material; it is kept only after replay checks pass."""
    try:
        payload = json.loads(run["request"] or "{}")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("研究请求须为对象")
        request = report_body.stored_run_request(run["intent"], payload)
    except ValueError:
        raise runner_process.RunnerError("pipeline_error", "已存研究请求格式无效，请重新发起。") from None
    question_run = isinstance(request, (report_body.UserQuestionRun, report_body.ContinuationRun, report_body.FeedbackRun))
    parent_id = request.parent_report_id if question_run else None
    holdings = question_run and request.holdings_context
    if question_run and holdings != (request.holdings_snapshot is not None):
        raise ResearchError("研究请求的输入模式与持仓快照不一致")
    try:
        active = model_profile.load_active()
    except (OSError, ValueError) as exc:
        raise runner_process.RunnerError("pipeline_error", f"模型配置无效：{exc}") from exc
    prior_sha = attempt.identity.get("profile_sha256")
    if prior_sha and prior_sha != active.sha256:
        raise runner_process.RunnerError("pipeline_error", "研究中断期间模型配置已变更，为避免混用模型请重新发起。")
    deadline = time.monotonic() + active.profile.limits.run_seconds
    attempt.identity = model_profile.run_identity(
        active.profile.limits.model_calls, profile=active.profile, profile_sha256=active.sha256) | {
        "replay_of": replay_of, "material_sha256": None}
    started_at = run["started_at"] or db.now()
    db.update_run(conn, run_id, status="running", step="gather", started_at=started_at,
                  identity=json.dumps(attempt.identity))
    with runner_process.time_left(deadline):
        loaded = replay_material(conn, replay_of) if replay_of is not None else gather(run["code"])
    if replay_of is not None:
        # Checked before the run keeps the material: a blind run must never hold a position snapshot.
        source_mode = research_queries.input_mode(loaded.extra)
        run_mode = "holdings_context" if holdings else "blind"
        if source_mode != run_mode or (not holdings and loaded.extra.get("holdings_snapshot") is not None):
            raise ResearchError(f"重放任务的输入模式（{run_mode}）与来源任务 {replay_of} 的材料快照"
                                f"（{source_mode}）不一致；请按来源模式创建任务")
        if isinstance(request, report_body.BlindSecondCheckRun) and (
                loaded.intent != request.intent or loaded.extra.get("prior") is not None
                or loaded.extra.get("context") != [] or loaded.extra.get("feedback") is not None):
            raise ResearchError("独立二检只能重放无前报、纠错及研究上下文的二检材料")
    attempt.material = material = loaded
    material.intent = request.intent
    if stock_codes.normalize_key(material.code) != run["company_key"] or material.doc.code != material.code:
        raise ResearchError("重放材料与目标公司不一致")
    if replay_of is None:
        if holdings:
            # The frozen acceptance snapshot joins the hashed material; replays restore it from there.
            material.extra["holdings_context"] = True
            material.extra["holdings_snapshot"] = request.holdings_snapshot
        material.extra["question"] = _request_question(request, payload)
        material.extra["feedback"] = request.feedback if isinstance(request, report_body.FeedbackRun) else None
        independent = isinstance(request, report_body.BlindSecondCheckRun)
        material.extra["context"] = [] if independent else _research_context(
            conn, material.code, parent_id, holdings=holdings)
        if not isinstance(request, report_body.FeedbackRun) and not (
                isinstance(request, report_body.UserQuestionRun) and parent_id is not None):
            if not independent and (prior := _prior_report(conn, material.code, run_id, holdings=holdings, parent_id=parent_id)):
                material.extra["prior"] = prior
                material.extra["prior_source_urls"] = _prior_source_urls(conn, prior["report_id"])
                if not material.extra["question"]:
                    material.extra["question"] = prior_question(prior)
            with runner_process.time_left(deadline):
                frozen = (request.events if isinstance(request, (report_body.EventReviewRun, report_body.DiscoveryScreenRun))
                          else [])
                events = scan_events(conn, material, [event.model_dump() for event in frozen])
            if events:
                material.extra["events"] = events
                if not material.extra["question"]:
                    material.extra["question"] = EVENT_QUESTION
            if (prior := material.extra.get("prior")) and (anchor := prior.get("valuation_anchor")):
                anchor["same_period_no_events"] = _coverage_period(material) == prior["period"] and not events
        material.extra["method_catalog"] = run_method_catalog(conn, before=started_at, cards_dir=method_cards_dir())
    db.update_run(conn, run_id, code=material.code, name=material.name)
    return _Restored(replay_of=replay_of, parent_id=parent_id, active=active, deadline=deadline)


def _research(conn, run_id: int, attempt: _Attempt, restored: _Restored) -> dict:
    """Run the agent and its independent review over the saved material; replays stay bound to the source hash."""
    material = attempt.material
    source_sha = None
    if restored.replay_of is not None:
        source_sha = conn.execute("SELECT json_extract(material, '$.sha256') FROM runs WHERE id=?",
                                  (restored.replay_of,)).fetchone()[0]
    db.save_material(conn, run_id, material.snapshot())
    recorded = conn.execute("SELECT count(*) FROM calls WHERE run_id=?", (run_id,)).fetchone()[0]
    attempt.session = session = ResearchSession(
        conn, run_id, material, ReviewLedger(), deadline=restored.deadline, replay_sha256=source_sha,
        effective_model_call_limit=max(0, restored.active.profile.limits.model_calls - recorded),
        active_profile=restored.active)
    runner_process.run_research(session, replay_of=restored.replay_of)
    return session.result()


def _publish_session(session: ResearchSession, state: dict, restored: _Restored, identity: dict) -> None:
    """Assemble the report body from the finished session and publish it with its review binding."""
    conn, run_id, material, ledger = session.conn, session.run_id, session.material, session.ledger
    report, problems, reviewed = state["draft"], state["problems"], state["reviewed"]
    material_sha256 = db.save_material(conn, run_id, material.snapshot())
    period = _coverage_period(material)
    body = {
        "code": material.code, "name": material.name, "period": period,
        "document": material.doc.info(),
        "pages": sorted(material.pages), "table": material.table, "market_date": material.market_date,
        "calls": conn.execute("SELECT count(*) FROM calls WHERE run_id=?", (run_id,)).fetchone()[0],
        "review_audit": ledger.snapshot(),
        "review_binding": {"draft_sha256": digest(report), "material_sha256": material_sha256,
                           "completed": reviewed,
                           "pending_issue_ids": [i["id"] for i in ledger.pending()]},
        "stop_reasons": material.extra.get("stop_reasons", []),
        "question": material.extra.get("question", ""), "parent_report_id": restored.parent_id,
        "sources": {k: {"document": v["document"], "pages": sorted(map(int, v["pages"]))}
                    for k, v in material.extra.get("sources", {}).items()},
        "gaps": material.extra.get("gaps", []) + (report.get("gaps", []) if isinstance(report.get("gaps"), list) else []),
        "tool_calls": len(material.extra.get("tools", [])),
        "announcement_searches": material.extra.get("announcement_searches", []),
        "methods_used": material.extra.get("methods_used", []),
        "replay_of": restored.replay_of, "material_sha256": material_sha256,
    }
    if "series" in material.extra:
        body["series"] = material.extra["series"]
    if prior := material.extra.get("prior"):
        body["prior"] = {"report_id": prior["report_id"], "period": prior["period"],
                         "question_added": (material.intent == "continuation"
                                            or material.extra.get("question") == prior_question(prior))}
    if events := material.extra.get("events"):
        body["events"] = events
    if (unanswered := open_questions(problems, reviewed)) is not None:
        # Shipped with the incomplete parts named; the ledger keeps them unresolved for audit.
        body["open_questions"] = [{"id": p["id"], "type": p["type"], "where": p["where"], "problem": p["problem"]}
                                  for p in unanswered]
        body["gaps"] = body["gaps"] + [f"{'复核指出遗漏' if p['type'] == 'omission' else '复核认为尚未完成'}：{p['problem']}"
                                       for p in unanswered]
        problems = []
    if problems:
        body["failure"] = {"stage": "review" if reviewed or any(p.get("type") == "review_format" for p in problems) else "check",
                           "category": "review_format" if any(p.get("type") == "review_format" for p in problems)
                           else "source_input" if any(p.get("type") == "source_input" for p in problems)
                           else "substantive_review" if reviewed else "citation_calculation"}
        body |= {"facts": _verified_facts(report, problems, reviewed=reviewed),
                 "facts_reviewed": reviewed, "problems": problems}
    else:
        body |= published(report)
        body["answer"] = report.get("answer", [])
        if material.extra.get("feedback"):
            body["methods"] = report["methods"]
        if report.get("sources"):
            registry = material.source_registry()
            for source in report["sources"]:
                if disposition := source.get("disposition"):
                    key = source["id"]
                    if key == "D0":
                        body["sources"][key] = {"document": body["document"], "pages": body["pages"]}
                    elif key not in body["sources"]:
                        body["sources"][key] = {"document": registry[key]["document"], "pages": registry[key]["read_pages"]}
                    body["sources"][key]["disposition"] = disposition
        if events:
            # The per-event outcome and the sources actually read, judged from the final body.
            body["events"] = [e | {"evidence": report_body.event_evidence(body, e)} for e in events]
        if "valuation" in report:
            with runner_process.time_left(session.deadline):
                body["valuation_calc"] = calculate_valuation(report["valuation"], material,
                                                             replay=restored.replay_of is not None)
        if "stance" in report:
            body["stance_calc"] = stance_calc(report["stance"], body.get("valuation_calc"), material.market_date)
    publish(conn, run_id, material, period, not problems, None if problems else report["verdict"], body,
            judgment=model_profile.judgment_identity(identity))


def execute(conn, run_id: int, *, replay_of: int | None = None) -> None:
    run = conn.execute("SELECT code, company_key, intent, request, started_at, identity FROM runs WHERE id = ?",
                       (run_id,)).fetchone()
    attempt = _Attempt(identity=json.loads(run["identity"]) if run["identity"] else {})
    try:
        restored = _restore(conn, run_id, run, attempt, replay_of)
        state = _research(conn, run_id, attempt, restored)
        _publish_session(attempt.session, state, restored, attempt.identity)
    except Exception as exc:
        _record_failure(conn, run_id, attempt, exc)


def _record_failure(conn, run_id: int, attempt: _Attempt, exc: Exception) -> None:
    """Classify the failure and keep the identity, review audit and accepted material in one transaction."""
    session, material, identity = attempt.session, attempt.material, attempt.identity
    stage = session.stage if session is not None else "gather"
    if isinstance(exc, sources.SourceError | evidence.EvidenceError):
        log.warning("run %s source input failed at %s: %s", run_id, stage, market.redact_error(exc))
    elif not isinstance(exc, ScopeError | ResearchError | runner_process.RunnerError):
        log.exception("run %s failed", run_id)
    category = (exc.category if isinstance(exc, runner_process.RunnerError)
                else "out_of_scope" if isinstance(exc, ScopeError)
                else "source_input" if isinstance(exc, evidence.EvidenceError | sources.SourceError) or stage == "gather"
                else "pipeline_error")
    # Errors whose text this code writes itself are actionable and kept. SourceError can wrap provider
    # text, and model/transport exceptions can contain internal details; those get the generic notice.
    own = isinstance(exc, ScopeError | ResearchError | evidence.EvidenceError | runner_process.RunnerError) and str(exc)
    upstream = next((e for e in _causes(exc) if isinstance(e, TushareHTTPError)), None)
    failure = {"stage": stage, "category": category,
               "message": str(exc) if own else str(upstream) if upstream
               else "来源输入未能完成，请核对已保存资料。" if category == "source_input"
               else "研究阶段未能完成；请核对阶段记录，不自动重试。"}
    if isinstance(exc, runner_process.RunnerError) and exc.kind:
        failure["kind"] = exc.kind
    if session is not None and session.failure:
        failure = session.failure
    identity["failure"] = failure
    if session is not None:
        identity["review_audit"] = session.ledger.snapshot()
    with db.transaction(conn):
        db.update_run(conn, run_id, status="failed", finished_at=db.now(), error=failure["message"],
                      identity=json.dumps(identity, ensure_ascii=False))
        if material is not None:
            db.save_material(conn, run_id, material.snapshot())


def _replay_target(conn, source_run: int) -> tuple[str, int, report_body.RunRequest]:
    """The company and input mode one replay needs; the page texts are released until execute reloads them."""
    material = replay_material(conn, source_run)
    # A replay keeps the source's input mode so readers, gates and scoring classify it the same way.
    mode = {key: material.extra[key] for key in ("holdings_context", "holdings_snapshot") if key in material.extra}
    intent, request = conn.execute("SELECT intent, request FROM runs WHERE id=?", (source_run,)).fetchone()
    return material.code, source_run, report_body.stored_run_request(intent, (json.loads(request or "null") or {}) | mode)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Research one or more companies and store the reports.")
    parser.add_argument("codes", nargs="*", help="6-digit codes; default: the eval set")
    parser.add_argument("--question", default="", help="a research question, also available on the web and API")
    parser.add_argument("--replay", type=int, nargs="+", metavar="RUN_ID",
                        help="reuse complete material snapshots from this database; never fetch fresh data")
    args = parser.parse_args()
    if args.replay and (args.codes or args.question):
        parser.error("codes/question and --replay cannot be combined")
    database = db.DATA / "app.db"
    conn = db.open(database) if args.replay or database.exists() else db.migrate_database(database)
    if args.replay:
        try:
            # Every source is validated before the first run is created.
            targets = [_replay_target(conn, run) for run in args.replay]
        except (ResearchError, KeyError, TypeError, ValueError) as exc:
            parser.error(str(exc))
    else:
        request = report_body.UserQuestionRun(question=args.question) if args.question else report_body.ContinuationRun()
        targets = [(code, None, request) for code in args.codes or EVAL_SET]
    run_ids = []
    for code, replay_of, request in targets:
        started = time.monotonic()
        # Never 'queued', so a worker cannot also pick it up.
        run_id = db.create_run(conn, code, status="running", **request.db_fields())
        run_ids.append(run_id)
        execute(conn, run_id, replay_of=replay_of)
        run = conn.execute("SELECT status, error FROM runs WHERE id = ?", (run_id,)).fetchone()
        report = conn.execute("SELECT verdict, body FROM reports WHERE run_id = ?", (run_id,)).fetchone()
        body = report_body.load(report["body"]) if report else {}
        print(f"{code} run={run_id} {run['status']} {time.monotonic() - started:.0f}s "
              f"calls={body.get('calls')} {report['verdict'] if report else ''} "
              f"{run['error'] or body.get('summary', '')}", flush=True)
    eval_report.report_runs(run_ids)


if __name__ == "__main__":
    main()
