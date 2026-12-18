"""Memo submissions: line citations through the existing checks, frozen copies, classifier routing, input modes.

The disclosure page is the first page of 中国电信 2026 三季报 (run 335), cut to its key figures table.
"""
import json
from copy import deepcopy

import pytest

from a_share_research import db, memo, research, research_mcp, workspace
from a_share_research.material import Material
from a_share_research.report import BlindSecondCheckRun, UserQuestionRun
from a_share_research.research_mcp import ResearchSession
from a_share_research.sources import Document
from support.reports import MATERIAL as MOUTAI

PAGE = """一、主要财务数据

（一） 主要会计数据和财务指标
                                                                    单位：元 币种：人民币
                                        本报告期比                                年初至报告
                                        上年同期增                                期末比上年
        项目         本报告期                                  年初至报告期末
                                        减变动幅度                                同期增减变
                                          (%)                                动幅度(%)
 营业收入           121,089,471,259.05             (3.01)   380,099,809,550.08       (3.59)
 利润总额             8,605,048,309.61            (12.68)    34,368,224,900.88      (12.88)
 归属于上市公司股东的
                  6,619,719,086.88            (14.65)    26,207,460,755.24      (14.84)
 净利润
 归属于上市公司股东的
 扣除非经常性损益的净       5,787,510,768.39            (17.04)    23,277,230,794.55      (18.89)
 利润"""
NET_PROFIT_LINES = "D1 p1 L12-14"  # 归属于上市公司股东的净利润
CORE_PROFIT_LINES = "D1 p1 L15-17"  # 归属于上市公司股东的扣除非经常性损益的净利润
ANNUAL = Document(code="601728.SH", name="中国电信", title="2025年年度报告", period="2025-12-31",
                  announced="2026-03-20", url="https://static.cninfo.com.cn/a.pdf", sha256="a" * 64)
Q3 = Document(code="601728.SH", name="中国电信", title="2026年第三季度报告", period="2026-09-30",
              announced="2026-10-22", url="https://static.cninfo.com.cn/q3.pdf", sha256="b" * 64)


def material() -> Material:
    rows = [("T.revenue", "营业总收入", {"2025-09-30": "3942.39", "2025-12-31": "5235.69", "2026-09-30": "3800.99"}),
            ("T.net_profit", "归母净利润", {"2025-09-30": "307.73", "2025-12-31": "330.12", "2026-09-30": "262.07"})]
    return Material(
        code="601728.SH", name="中国电信", doc=ANNUAL, pages={}, raw_pages={}, market_date="2026-12-17",
        table=[{"id": i, "label": label, "unit": "亿元", "values": values} for i, label, values in rows],
        extra={"catalog": {"D0": ANNUAL.info(), "D1": Q3.info()}, "gaps": [],
               "sources": {"D1": {"document": Q3.info(), "pages": {1: PAGE}, "raw_pages": {1: PAGE}}}})


DECISION = {"verdict": "需要谨慎", "valuation": {"not_priced": True, "next_evidence": "2026 年年报的扣非利润与资本开支"},
            "stance": {"action": "回避"},
            "forecasts": [{"checkpoint": 1, "metric": "T.revenue", "period": "2026-12-31", "low": 5000, "high": 5200,
                           "confidence": 75}]}


def memo_text(core_cite: str = CORE_PROFIT_LINES) -> str:
    return f"""## 结论
需要谨慎：前三季度扣非归母净利润 232.77 亿元，同比下降 18.89%。[{core_cite}]

## 经营
前三季度营业收入 3800.99 亿元。[T.revenue 2026-09-30]

## 立场
利润仍在下滑，暂不建仓。[{NET_PROFIT_LINES}]

## 估值
利润降幅未止，尚难给出正常化利润。[{NET_PROFIT_LINES}]

## 风险
- 前三季度归母净利润 262.07 亿元，同比下降 14.84%。[{NET_PROFIT_LINES}]

## 检查点
- 观察年报营业总收入，低于上年的 5235.69 亿元则下调判断。[T.revenue 2025-12-31]
"""


def parsed(text: str, decision: dict = DECISION, m: Material | None = None) -> tuple[memo.Parsed, list[dict]]:
    m = m or material()
    result = memo.parse(text, decision, m)
    return result, result.problems + research_mcp.check(result.draft, m)


def test_line_citation_must_hold_the_figure_it_supports():
    result, problems = parsed(memo_text())
    assert problems == []
    assert result.draft["summary"].startswith("需要谨慎：前三季度扣非")
    quote = result.draft["body"][0]["cites"][0]["quote"]
    assert "扣除非经常性损益" in quote and "23,277,230,794.55" in quote

    # Citing the 归母 lines for a 扣非 figure: the number is not in the cited lines.
    _, problems = parsed(memo_text(core_cite=NET_PROFIT_LINES))
    assert any("232.77" in p["problem"] for p in problems)

    # A line range that does not exist on the page, and a malformed marker, are refused by the parser.
    _, problems = parsed(memo_text(core_cite="D1 p1 L40-41"))
    assert any("没有第 40–41 行" in p["problem"] for p in problems)
    _, problems = parsed(memo_text(core_cite="D1 p1 L15-17; D1 第一页"))
    assert any("格式无效" in p["problem"] for p in problems)


def test_memo_needs_the_required_headings_and_forecast_targets():
    text = memo_text().replace("## 风险", "## 隐患").replace("## 检查点", "## 其他")
    _, problems = parsed(text)
    assert any("## 风险" in p["problem"] and "## 检查点" in p["problem"] for p in problems)
    _, problems = parsed(memo_text(), DECISION | {"forecasts": [DECISION["forecasts"][0] | {"checkpoint": 3}]})
    assert any("第 3 条检查点" in p["problem"] for p in problems)


def test_decision_values_may_be_restated_only_in_decision_sections():
    """Valuation, stance and checkpoint prose may repeat the host-validated decision values without a source;
    any other figure, or the same figure in another section, still needs one."""
    bounds = "预计全年营业总收入落在 5000–5200 亿元，置信 75%。"
    checkpoint = "- 观察年报营业总收入，低于上年的 5235.69 亿元则下调判断。[T.revenue 2025-12-31]"
    text = memo_text().replace(checkpoint, checkpoint + bounds)
    assert parsed(text)[1] == []
    _, problems = parsed(text.replace("5200", "5300"))
    assert [p["where"] for p in problems] == ["checkpoints[0]"]
    _, problems = parsed(memo_text().replace("## 经营\n", "## 经营\n" + bounds + "\n"))
    assert problems and {p["where"] for p in problems} == {"body[1]"} and problems[0]["problem"] == "没有出处"
    # One citation at the end of a semicolon-joined sentence covers both clauses.
    text = memo_text().replace("同比下降 18.89%。", "；同比下降 18.89%。")
    result, problems = parsed(text)
    assert problems == [] and any("；同比下降" in e.text for e in result.entries)
    # Decimal bounds written with a trailing zero are the same machine value.
    decimal = deepcopy(DECISION)
    decimal["forecasts"][0] |= {"low": 4999.9, "high": 5200.1}
    text = memo_text().replace(checkpoint, checkpoint + bounds.replace("5000–5200", "4999.90–5200.10"))
    assert parsed(text, decimal)[1] == []


@pytest.fixture
def session(conn):
    m = material()
    run_id = db.create_run(conn, m.code, status="running")
    db.save_material(conn, run_id, m.snapshot())
    return ResearchSession(conn, run_id, m)


def submit(session, text: str, decision: dict = DECISION):
    (session.workspace.author / "report.md").write_text(text, encoding="utf-8")
    (session.workspace.author / "decision.json").write_text(json.dumps(decision, ensure_ascii=False), encoding="utf-8")
    return session._submit({})


def answers(probability: float, request: dict, fact: float = 0.9) -> dict:
    """Support questions get `probability`; is-it-a-fact questions get `fact`."""
    return {"answers": {k: {"type": "bool", "probability": fact if k.endswith("_fact") else probability}
                        for k in request["context"]["questions"]},
            "stop_reason": "stop", "usage": {"input": 1}, "seconds": 0.1, "identity": {"model": "gpt-6-luna"}}


def routed(request: dict, support: float, derived: str) -> dict:
    """Every support question gets `support`; the is-it-a-direct-reading question says no for sentences
    containing `derived`, the way the classifier marks a comparison or a condition."""
    result = answers(support, request)
    statements = request["context"]["state"].get("statements", {})
    for key, text in statements.items():
        if derived in text:
            result["answers"][key]["probability"] = 0.1
    return result


def failed_classifier() -> dict:
    return {"answers": None, "stop_reason": "error", "error": "down", "usage": None, "seconds": 0.1, "identity": {}}


def test_classifier_failure_turns_every_cited_sentence_into_a_doubt(session, conn):
    receipt = submit(session, memo_text())
    assert receipt["status"] == "classify"
    receipt = session._classify_result({"results": [failed_classifier() for _ in receipt["requests"]]})
    assert receipt["status"] == "review"
    assert session.classify_paths == ["support:error_all_doubtful"]
    cited = [e.where for e in session.parsed.entries if e.cites]
    assert [d["where"] for d in session.doubts] == cited and cited
    assert "决策模型不可用" in receipt["prompt"]
    errors = conn.execute("SELECT error FROM calls WHERE run_id=? AND step='classify'", (session.run_id,)).fetchall()
    assert errors and all(e[0] for e in errors)


def test_classifier_routes_unsupported_direct_facts_back_and_comparisons_to_review(session):
    receipt = submit(session, memo_text().replace("## 经营\n", "## 经营\n前三季度营业收入低于上年同期的 3942.39 亿元。[T.revenue]\n"))
    results = [routed(request, 0.05, "低于上年同期") for request in receipt["requests"]]
    receipt = session._classify_result({"results": results})
    assert receipt["status"] == "rejected" and receipt["stage"] == "support"
    rejected = {p["where"] for p in receipt["problems"]}
    comparison = next(e.where for e in session.parsed.entries if "低于" in e.text)
    assert comparison not in rejected and rejected

    # A sentence citing a calculation is derived whatever the classifier says about it.
    calc, row = (memo.Entry("body[0]", "t", "t", [{"ref": ref}]) for ref in ("C.1", "T.revenue"))
    assert research_mcp.support_route(calc, 0.05, 0.9) == "doubt"
    assert research_mcp.support_route(row, 0.05, 0.9) == "reject"

    receipt = submit(session, memo_text())
    receipt = session._classify_result({"results": [answers(0.4, r) for r in receipt["requests"]]})
    assert receipt["status"] == "review" and len(session.doubts) == len([e for e in session.parsed.entries if e.cites])


def test_low_support_judgments_go_to_review_with_their_evidence(session):
    receipt = submit(session, memo_text().replace("## 经营\n", "## 经营\n公司已完成核心网改造。\n"))
    results = [answers(0.05, r, fact=0.2) | {"answers": answers(0.05, r, fact=0.2)["answers"] | {
        k: {"type": "bool", "probability": 0.9} for k in r["context"]["questions"] if k.startswith("u")}}
        for r in receipt["requests"]]
    receipt = session._classify_result({"results": results})
    assert receipt["status"] == "review"
    reasons = [d["reason"] for d in session.doubts]
    assert reasons.count("未注出处的事实句") == 1
    assert all(r.startswith("判断、比较") for r in reasons if r != "未注出处的事实句")
    # The reviewer reads what each doubt cites without opening the files.
    assert "23,277,230,794.55" in receipt["prompt"] and "所引内容" in receipt["prompt"]


def test_items_are_classified_sentence_by_sentence(session):
    """A checkpoint's fact and its forecast are separate claims; a conditional risk is never a direct fact."""
    text = memo_text().replace(
        "- 观察年报营业总收入，低于上年的 5235.69 亿元则下调判断。[T.revenue 2025-12-31]",
        "- 上半年营业总收入 3800.99 亿元。[T.revenue 2026-09-30] 预计全年收入继续下降，若跌破区间下沿则下调判断。",
    ).replace("- 前三季度归母净利润 262.07 亿元，同比下降 14.84%。",
              "- 若利润降幅不收窄，派息与估值都要下修。")
    receipt = submit(session, text)
    claims = [e for e in session.parsed.entries if e.cites]
    checkpoint = [e for e in claims if e.where == "checkpoints[0]"]
    assert [e.text for e in checkpoint] == ["上半年营业总收入 3800.99 亿元。"]
    assert session.draft["checkpoints"][0]["forecast"]["metric"] == "T.revenue"
    receipt = session._classify_result({"results": [routed(r, 0.05, "若") for r in receipt["requests"]]})
    assert receipt["status"] == "rejected"
    rejected = {p["where"] for p in receipt["problems"]}
    assert "checkpoints[0]" in rejected and "risks[0]" not in rejected


def test_frozen_submission_and_review_binding(session):
    receipt = submit(session, memo_text())
    session._classify_result({"results": [answers(0.95, r) for r in receipt["requests"]]})
    frozen = (session.workspace.review / "submission" / "report.md").read_text(encoding="utf-8")
    # Editing the workspace after submit changes neither the reviewed copy nor what would publish.
    (session.workspace.author / "report.md").write_text("改过", encoding="utf-8")
    assert (session.workspace.review / "submission" / "report.md").read_text(encoding="utf-8") == frozen

    receipt = session._review({"agree": False, "critique": "扣非口径有误", "issues": [
        {"text": "扣非利润数字取错期间", "evidence": f"[{CORE_PROFIT_LINES}]"}]})
    assert receipt["status"] == "classify"
    choice = {"i0_category": {"type": "choice", "choice": "fact", "probabilities": {"fact": 0.9}, "confidence": 0.9}}
    receipt = session._classify_result({"results": [
        {"answers": choice, "stop_reason": "stop", "usage": None, "seconds": 0.1, "identity": {}}]})
    assert receipt["status"] == "rejected" and receipt["stage"] == "review"
    assert session.reviewed_seq == session.draft_seq == 1

    # A new submission gets a new digest; the earlier review no longer covers it.
    receipt = submit(session, memo_text().replace("暂不建仓", "暂不建仓，等待年报"))
    assert session.draft_seq == 2 and session.reviewed_seq is None
    session.problems = []
    with pytest.raises(ValueError, match="缺少独立复核"):
        session.finish()


def test_review_issue_classification_decides_blocking(session):
    receipt = submit(session, memo_text())
    session._classify_result({"results": [answers(0.95, r) for r in receipt["requests"]]})
    receipt = session._review({"agree": True, "critique": "基本同意", "issues": [
        {"text": "中性情景利润可能偏乐观", "evidence": ""}, {"text": "可补充分红政策", "evidence": ""}]})
    picks = {"i0_category": "judgment", "i1_category": "gap"}
    answers_ = {k: {"type": "choice", "choice": v, "probabilities": {v: 0.8}, "confidence": 0.8} for k, v in picks.items()}
    receipt = session._classify_result({"results": [
        {"answers": answers_, "stop_reason": "stop", "usage": None, "seconds": 0.1, "identity": {}}]})
    assert receipt["status"] == "complete"
    report, problems, reviewed = session.finish()
    assert reviewed and not any(p["blocking"] for p in problems)
    assert report["memo"].startswith("## 结论") and report["business"] and report["financial"] == []
    assert session.review_audit()["classify_paths"] == ["support:classified", "issues:classified"]


def _restored(conn, monkeypatch, request):
    monkeypatch.setattr(research, "gather", lambda code: _moutai())
    monkeypatch.setattr(research, "scan_events", lambda conn, material, frozen: [])
    monkeypatch.setattr(research.workspace, "preload", lambda material: None)
    run_id = db.create_run(conn, "600519.SH", status="queued", **request.db_fields())
    row = conn.execute("SELECT code, company_key, intent, request, started_at, identity FROM runs WHERE id=?",
                       (run_id,)).fetchone()
    session, _ = research._restore(conn, run_id, row, research._Attempt(identity={}))
    return session


def _moutai() -> Material:
    m = deepcopy(MOUTAI)
    m.doc = Document(**(m.doc.info() | {"url": "https://static.cninfo.com.cn/moutai.pdf"}))
    m.extra = {"catalog": {"D0": m.doc.info()}, "sources": {}, "gaps": []}
    return m


def test_blind_second_check_workspace_has_no_prior_agenda_or_question(conn, monkeypatch):
    followup = _restored(conn, monkeypatch, UserQuestionRun())
    assert (followup.workspace.author / "prior.json").exists()
    assert "## 本次问题" in (followup.workspace.author / "company.md").read_text(encoding="utf-8")

    blind = _restored(conn, monkeypatch, BlindSecondCheckRun())
    for role in (blind.workspace.author, blind.workspace.review):
        files = {p.relative_to(role).as_posix() for p in role.rglob("*") if p.is_file()}
        assert "prior.json" not in files
        company = (role / "company.md").read_text(encoding="utf-8")
        assert "## 本次问题" not in company and "待核查上下文" not in company
        assert not any("valuation_anchor" in (role / f).read_text(encoding="utf-8") for f in files)
    assert workspace.root(blind.run_id) != workspace.root(followup.run_id)
