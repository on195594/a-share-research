"""Memo submissions: line citations through the existing checks, frozen copies, classifier routing, input modes.

The disclosure page is the first page of 中国电信 2026 三季报 (run 335), cut to its key figures table.
"""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from a_share_research import db, memo, research, research_mcp, research_queries, workspace
from a_share_research.contract import JUDGMENT_CONTRACT
from a_share_research.drafts import open_questions
from a_share_research.material import Material
from a_share_research.report import BlindSecondCheckRun, UserQuestionRun
from a_share_research.research_mcp import ResearchSession
from a_share_research.sources import Document
from support import memos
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
前三季度扣非归母净利润 232.77 亿元，同比下降 18.89%。[{core_cite}]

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
    assert result.draft["summary"] == "前三季度扣非归母净利润 232.77 亿元，同比下降 18.89%。"
    quote = result.draft["body"][0]["cites"][0]["quote"]
    assert "扣除非经常性损益" in quote and "23,277,230,794.55" in quote

    # Citing the 归母 lines for a 扣非 figure: the number is not in the cited lines.
    _, problems = parsed(memo_text(core_cite=NET_PROFIT_LINES))
    assert any("232.77" in p["problem"] for p in problems)

    # A line range that does not exist on the page, and a malformed marker, are refused by the parser.
    _, problems = parsed(memo_text(core_cite="D1 p1 L40-41"))
    assert any("没有第 40–41 行" in p["problem"] for p in problems)
    for invalid in ("D1 p1 L15-17; D1 第一页", "D1 第一页; D1 p1 L15-17", "D1 第一页"):
        _, problems = parsed(memo_text(core_cite=invalid))
        assert any("格式无效" in p["problem"] for p in problems)
    assert memo.parse_marks("[待核]", material()) == ("[待核]", [], [])


def test_verdict_belongs_only_in_the_decision_not_a_second_memo_label(session):
    decision = DECISION | {"verdict": "值得继续研究"}
    text = memo_text()
    for label in ("需要谨慎：", "暂不值得: ", "值得继续研究："):
        receipt = submit(session, text.replace("## 结论\n", "## 结论\n" + label), decision)
        assert receipt["status"] == "rejected" and receipt["stage"] == "check"
        assert [p["where"] for p in receipt["problems"]] == ["summary"]
        assert "verdict" in receipt["problems"][0]["problem"]

    prose = text.replace("## 结论\n", "## 结论\n需要谨慎看待利润降幅：")
    assert submit(session, prose, decision)["status"] == "classify"
    assert session.draft["verdict"] == decision["verdict"] and session.draft["memo"] == prose
    assert session.draft["summary"].startswith("需要谨慎看待利润降幅：")


def test_empty_conclusion_still_requires_a_reason():
    text = memo_text()
    _, problems = parsed(text.replace(text.splitlines()[1], ""))
    assert [p["where"] for p in problems] == ["summary"]


def test_memo_needs_the_required_headings_and_forecast_targets():
    text = memo_text().replace("## 风险", "## 隐患").replace("## 检查点", "## 其他")
    _, problems = parsed(text)
    assert any("## 风险" in p["problem"] and "## 检查点" in p["problem"] for p in problems)
    _, problems = parsed(memo_text(), DECISION | {"forecasts": [DECISION["forecasts"][0] | {"checkpoint": 3}]})
    assert any("第 3 条检查点" in p["problem"] for p in problems)
    _, problems = parsed(memo_text(), DECISION | {"forecasts": DECISION["forecasts"] * 2})
    assert any("预测重复" in p["problem"] for p in problems)


def test_user_request_requires_one_nonempty_answer_without_duplicate_rejections():
    mat = material()
    mat.request = UserQuestionRun(question="如何验证收入？")
    _, missing = parsed(memo_text(), m=mat)
    assert [p["where"] for p in missing] == ["memo"] and memo.HEADINGS["answer"] in missing[0]["problem"]
    _, empty = parsed(memo_text() + f"\n## {memo.HEADINGS['answer']}\n", m=mat)
    assert [p["where"] for p in empty] == ["answer"]


def test_answer_keeps_its_intro_and_checks_evidence_sentence_by_sentence(session):
    session.material.request = UserQuestionRun(question="如何验证收入？")
    intro = "下文分项讨论。"
    fact = "年报营业总收入为 5235.69 亿元。[T.revenue 2025-12-31]"
    text = memo_text() + f"\n## 回答\n{intro}\n\n{fact}"
    receipt = submit(session, text)
    assert receipt["status"] == "classify"
    review = session._classify_result(memos.classified(receipt))
    assert review["status"] == "review" and any(d["sentence"] == intro for d in session.doubts)
    assert session._review(memos.APPROVE)["status"] == "complete"
    draft, problems, reviewed = session.finish()
    assert reviewed and not problems
    assert draft["evidence_index"][-2]["text"] == intro
    assert draft["answer"][0]["cites"] == [{"ref": "T.revenue", "period": "2025-12-31"}]

    # The next sentence cites the same value, but the first one has no supporting evidence.
    receipt = submit(session, text.replace(fact, "上年收入也是 5235.69 亿元。" + fact))
    assert receipt["status"] == "rejected"
    assert any(p["where"] == "answer[0]" and p["problem"] == "没有出处" for p in receipt["problems"])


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


def answers(request: dict, contradicted: float = 0.02, absent: float = 0.02, uncited: float = 0.1, only: str = "") -> dict:
    """The given verdict for cited sentences containing `only`, consistent for the others."""
    claims = request["context"]["state"].get("claims", {})

    def answer(key: str, question: dict) -> dict:
        if question["type"] == "bool":
            return {"type": "bool", "probability": uncited}
        c, a = (contradicted, absent) if only in claims[key] else (0.02, 0.02)
        return {"type": "choice", "choice": "consistent", "confidence": 0.5,
                "probabilities": {"consistent": 1 - c - a, "contradicted": c, "absent": a}}
    return {"answers": {k: answer(k, q) for k, q in request["context"]["questions"].items()},
            "stop_reason": "stop", "usage": {"input": 1}, "seconds": 0.1, "identity": {"model": "gpt-6-luna", "pi_version": "1.9.1"}}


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
    assert {d["reason"] for d in session.doubts} == {"unverified"}
    assert research_mcp.DOUBT_TEXTS["unverified"] in receipt["prompt"]
    errors = conn.execute("SELECT error FROM calls WHERE run_id=? AND step='classify'", (session.run_id,)).fetchall()
    assert errors and all(e[0] for e in errors)


@pytest.mark.parametrize("contradicted,absent,reason", [
    (0.98, 0.01, "contradicted"), (0.4, 0.1, "contradicted"), (0.1, 0.5, "absent"), (0.39, 0.49, None)])
def test_classifier_only_points_the_reviewer_at_a_sentence(session, contradicted, absent, reason):
    wrong = "前三季度营业收入低于上年同期的 3942.39 亿元。"
    receipt = submit(session, memo_text().replace("## 经营\n", f"## 经营\n{wrong}[T.revenue]\n"))
    receipt = session._classify_result({"results": [answers(r, contradicted, absent, only=wrong) for r in receipt["requests"]]})
    assert receipt["status"] == "review"  # however sure, it never sends the draft back itself
    expected = [(wrong, reason)] if reason else []
    assert [(d["sentence"], d["reason"]) for d in session.doubts] == expected


def test_doubts_go_to_review_with_their_evidence(session):
    receipt = submit(session, memo_text().replace("## 经营\n", "## 经营\n公司已完成核心网改造。\n"))
    receipt = session._classify_result({"results": [answers(r, 0.1, 0.6, uncited=0.9) for r in receipt["requests"]]})
    assert receipt["status"] == "review"
    reasons = [d["reason"] for d in session.doubts]
    assert reasons.count("uncited") == 1 and len(reasons) == 1 + len([e for e in session.parsed.entries if e.cites])
    # The reviewer reads what each doubt cites, and from which document, without opening the files.
    assert "23,277,230,794.55" in receipt["prompt"] and research_mcp.DOUBT_TEXTS["uncited"] in receipt["prompt"]
    assert "季度报告》第" in receipt["prompt"]


def test_items_are_classified_sentence_by_sentence(session):
    """A checkpoint's fact and its forecast are separate claims."""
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
    receipt = session._classify_result({"results": [answers(r, 0.9, only="上半年") for r in receipt["requests"]]})
    assert receipt["status"] == "review"
    assert {d["where"] for d in session.doubts} == {"checkpoints[0]"}


def test_frozen_submission_and_review_binding(session):
    receipt = submit(session, memo_text())
    session._classify_result({"results": [answers(r) for r in receipt["requests"]]})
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
    session._classify_result({"results": [answers(r) for r in receipt["requests"]]})
    receipt = session._review({"agree": True, "critique": "基本同意", "issues": [
        {"text": "中性情景利润可能偏乐观", "evidence": ""}, {"text": "可补充分红政策", "evidence": ""}]})
    picks = {"i0_category": "judgment", "i1_category": "gap"}
    answers_ = {k: {"type": "choice", "choice": v, "probabilities": {v: 0.8}, "confidence": 0.8} for k, v in picks.items()}
    receipt = session._classify_result({"results": [
        {"answers": answers_, "stop_reason": "stop", "usage": None, "seconds": 0.1, "identity": {}}]})
    assert receipt["status"] == "complete"
    report, problems, reviewed = session.finish()
    assert reviewed and not any(p["blocking"] for p in problems)
    assert report["memo"].startswith("## 结论") and report["evidence_index"] and "business" not in report and "financial" not in report
    assert session.review_audit()["classify_paths"] == ["support:classified", "issues:classified"]


def test_partial_issue_classification_cannot_authorize_publication(session):
    receipt = submit(session, memo_text())
    session._classify_result(memos.classified(receipt))
    issues = [{"text": "中性利润偏高", "evidence": ""}, {"text": "基期有误", "evidence": "[T.revenue]"}]
    receipt = session._review(memos.APPROVE | {"issues": issues})
    partial = memos.classified(receipt, "judgment", "basis")
    del partial["results"][0]["answers"]["i1_category"]
    result = session._classify_result(partial)
    assert result["status"] == "rejected"
    assert [p["problem"] for p in result["problems"]] == [i["text"] for i in issues]
    assert all(p["blocking"] for p in session.finish()[1])


def _restored(conn, monkeypatch, request):
    monkeypatch.setattr(research, "gather", lambda code: _moutai())
    monkeypatch.setattr(research, "scan_events", lambda conn, material, frozen: [])
    monkeypatch.setattr(research.workspace, "preload", lambda material: None)
    run_id = db.create_run(conn, "600519.SH", request_id=f"frozen-{request.intent}", status="queued", **request.db_fields())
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
    followup = _restored(conn, monkeypatch, UserQuestionRun(question="如何验证收入？"))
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


@pytest.mark.parametrize("change", ["author", "review", "material", "request", "revision_budget", "calls", "time"])
def test_resume_only_restores_the_frozen_same_run_with_remaining_budget(conn, tmp_path, monkeypatch, change):
    from a_share_research import worker

    monkeypatch.setenv("GIT_COMMIT", "frozen-version")
    session = _restored(conn, monkeypatch, BlindSecondCheckRun())
    run = session.run_id
    memos.write(session)
    saved = (session.workspace.author / "decision.json").read_text()
    db.log_call(conn, run, "author", identity={"pi_version": "1.9.1"})
    first = session._submit({})
    session._classify_result(memos.classified(first))
    verdict = session._review(memos.APPROVE | {"issues": [{"text": "核实口径", "evidence": "[T.op_cash]"}]})
    assert session._classify_result(memos.classified(verdict, "basis"))["status"] == "rejected"
    worker.recover(conn)
    (session.workspace.author / "report.md").write_text("未提交改动")
    (session.workspace.author / "decision.json").write_text("{}")
    (session.workspace.author / "prior.json").write_text("不应存在的旧文件")
    if change == "review":
        (session.workspace.review / "submission" / "report.md").write_text("篡改复核副本")
    elif change == "material":
        conn.execute("UPDATE runs SET material=json_set(material,'$.data.market_date','1999-01-01') WHERE id=?", (run,))
    elif change == "request":
        db.update_run(conn, run, request=" { } ")
    elif change == "calls":
        for _ in range(session.active_profile.profile.limits.model_calls - 1):
            db.log_call(conn, run, "review", identity={"pi_version": "1.9.1"})
    elif change == "revision_budget":
        conn.execute("UPDATE runs SET material=json_set(material,'$.workspace.rejections',0) WHERE id=?", (run,))
    elif change == "time":
        now = research.time.time() + session.active_profile.profile.limits.run_seconds + 1
        monkeypatch.setattr(research.time, "time", lambda: now)

    def fresh_review(resumed):
        assert change == "author" and resumed.run_id == run
        assert resumed.effective_model_call_limit == session.active_profile.profile.limits.model_calls - 1
        assert resumed.review_rejections == 1
        assert (resumed.workspace.author / "report.md").read_text() == memos.TEXT
        assert (resumed.workspace.author / "decision.json").read_text() == saved
        assert not (resumed.workspace.author / "prior.json").exists()
        with pytest.raises(ValueError, match="缺少独立复核"):
            resumed.finish()
        receipt = resumed._submit({})
        review = resumed._classify_result(memos.classified(receipt))
        assert "核实口径" in review["prompt"]
        resumed._review(memos.APPROVE)

    monkeypatch.setattr(research, "gather", lambda code: pytest.fail("must use frozen material"))
    monkeypatch.setattr(research.runner_process, "run_research", fresh_review)
    research.execute(conn, run)
    status, error = conn.execute("SELECT status, error FROM runs WHERE id=?", (run,)).fetchone()
    report = conn.execute("SELECT body FROM reports WHERE run_id=?", (run,)).fetchone()
    if change == "author":
        assert (status, error) == ("done", None)
        assert json.loads(report[0])["memo"] == memos.TEXT
        assert len(json.loads(report[0])["review_audit"]["rounds"]) == 2
    else:
        assert status == "failed" and report is None
        assert ("已用尽" if change in ("calls", "time") else "不一致") in error


@pytest.mark.parametrize("case", [
    "same_version", "code_commit", "post_submit_commit", "pi_version", "post_submit_pi_version",
    "unknown_pi", "call_pi_mismatch", "missing_identity", "missing_call", "classifier_drift",
    "calls", "time", "torn_submission", "unrecovered", "unknown_code",
])
def test_pre_submit_and_failed_resume_preserve_identity_budget_and_original_deadline(conn, pi_pointer, monkeypatch, case):
    from a_share_research import worker

    if case == "unknown_code":
        monkeypatch.delenv("GIT_COMMIT", raising=False)
    else:
        monkeypatch.setenv("GIT_COMMIT", "commit-a")
    session = _restored(conn, monkeypatch, BlindSecondCheckRun())
    run = session.run_id
    limits = session.active_profile.profile.limits
    db.log_call(conn, run, "author", identity={"pi_version": "1.9.1"})
    db.log_call(conn, run, "author", identity={"pi_version": "1.9.1"})
    db.log_call(conn, run, "classify", identity={"pi_version": "1.9.1"})
    if case in ("post_submit_commit", "post_submit_pi_version"):
        memos.write(session)
        first = session._submit({})
        session._classify_result(memos.classified(first))
        verdict = session._review(memos.APPROVE | {"issues": [{"text": "核实口径", "evidence": "[T.op_cash]"}]})
        assert session._classify_result(memos.classified(verdict, "basis"))["status"] == "rejected"
    if case == "unknown_pi":
        conn.execute("UPDATE runs SET identity=json_remove(identity,'$.pi_version') WHERE id=?", (run,))
    original_row = conn.execute("SELECT started_at, identity FROM runs WHERE id=?", (run,)).fetchone()
    original_started_at = original_row["started_at"]
    original_identity = json.loads(original_row["identity"])
    assert original_identity["code_commit"] == (None if case == "unknown_code" else "commit-a")
    assert original_identity.get("pi_version") == (None if case == "unknown_pi" else "1.9.1")

    if case != "unrecovered":
        worker.recover(conn)
    if case in ("code_commit", "post_submit_commit"):
        monkeypatch.setenv("GIT_COMMIT", "commit-b")
    elif case in ("pi_version", "post_submit_pi_version"):
        pi_pointer.write_text("1.10.0\n")
    elif case == "missing_call":
        conn.execute("UPDATE calls SET identity=NULL WHERE run_id=? AND step='author'", (run,))
    elif case == "classifier_drift":
        conn.execute("UPDATE calls SET identity=json_set(identity,'$.pi_version','1.10.0') WHERE run_id=? AND step='classify'", (run,))
    elif case == "call_pi_mismatch":
        conn.execute("UPDATE calls SET identity=? WHERE id=(SELECT min(id) FROM calls WHERE run_id=? AND step='author')",
                     (json.dumps({"pi_version": "1.8.0"}), run))
    elif case == "missing_identity":
        db.update_run(conn, run, identity=None)
    elif case == "calls":
        for _ in range(limits.model_calls - 2):
            db.log_call(conn, run, "author", identity={"pi_version": "1.9.1"})
    elif case == "time":
        expired = research.time.time() + limits.run_seconds + 1
        # Material is not the authority for extending the original time limit.
        conn.execute("UPDATE runs SET material=json_set(material,'$.expires',?) WHERE id=?", (expired + 600, run))
        monkeypatch.setattr(research.time, "time", lambda: expired)
    elif case == "torn_submission":
        memos.write(session)
        session.workspace.freeze()
    elif case == "same_version":
        later = research.time.time() + 120
        monkeypatch.setattr(research.time, "time", lambda: later)

    gathered = []
    if case == "same_version":
        monkeypatch.setattr(research, "gather", lambda code: (gathered.append(code), _moutai())[1])
    else:
        monkeypatch.setattr(research, "gather", lambda code: pytest.fail("must not re-gather when recovery check fails"))

    def run_agent(resumed):
        assert case == "same_version"
        assert resumed.effective_model_call_limit == limits.model_calls - 2
        ctx = resumed._context()
        assert 0 < ctx["remaining_ms"] <= (limits.run_seconds - 120) * 1000 + 2000
        assert "上次复核退回" not in ctx["prompt"]
        memos.reviewed(resumed)

    monkeypatch.setattr(research.runner_process, "run_research", run_agent)
    research.execute(conn, run)

    after = conn.execute("SELECT status, error, started_at, finished_at, identity FROM runs WHERE id=?", (run,)).fetchone()
    report = conn.execute("SELECT body FROM reports WHERE run_id=?", (run,)).fetchone()
    assert after["started_at"] == original_started_at
    if case == "same_version":
        assert len(gathered) == 1
        assert (after["status"], after["error"]) == ("done", None)
        assert report is not None
        assert json.loads(after["identity"])["pi_version"] == "1.9.1"
    else:
        assert after["status"] == "failed" and report is None
        saved_identity = json.loads(after["identity"])
        if case != "missing_identity":
            assert saved_identity["code_commit"] == original_identity["code_commit"]
            assert saved_identity.get("pi_version") == original_identity.get("pi_version")
            for key in ("profile_sha256", "contract", "author", "reviewer", "effective_model_call_limit"):
                assert saved_identity[key] == original_identity[key]
        assert ("已用尽" if case in ("calls", "time") else "不一致") in after["error"]

    # Terminal runs (done or failed) must never re-gather, enter runner or overwrite terminal audit fields.
    frozen_after = dict(after)
    monkeypatch.setattr(research, "gather", lambda code: pytest.fail("terminal run must not gather"))
    monkeypatch.setattr(research.runner_process, "run_research", lambda s: pytest.fail("terminal run must not run"))
    research.execute(conn, run)
    assert dict(conn.execute("SELECT status, error, started_at, finished_at, identity FROM runs WHERE id=?", (run,)).fetchone()) == frozen_after


@pytest.mark.parametrize("change", ["same", "changed", "missing"])
def test_regather_after_a_call_never_substitutes_new_evidence_for_the_original(conn, monkeypatch, change):
    from a_share_research import facts, worker

    monkeypatch.setenv("GIT_COMMIT", "same-version")
    first = _restored(conn, monkeypatch, BlindSecondCheckRun())
    run = first.run_id
    original = first.material.extra[workspace.INITIAL_EVIDENCE]
    db.log_call(conn, run, "author", identity={"pi_version": first.pi_runtime.version})
    if change == "missing":
        del first.material.extra[workspace.INITIAL_EVIDENCE]
        db.save_material(conn, run, first.material.snapshot())
    worker.recover(conn)
    material = _moutai()
    if change == "changed":
        material.extra["gaps"].append("重采时披露不可用")
    monkeypatch.setattr(research, "gather", lambda code: material)
    monkeypatch.setattr(research.runner_process, "run_research", memos.reviewed)
    research.execute(conn, run)
    row = conn.execute("SELECT status, material FROM runs WHERE id=?", (run,)).fetchone()
    assert row["status"] == "done"
    extra = facts.load_material(conn, row["material"])["data"]["extra"]
    assert original and extra[workspace.INITIAL_EVIDENCE] == (original if change == "same" else None)


def test_resumed_author_receives_only_last_public_rejection_and_revises_for_fresh_review(conn, tmp_path, monkeypatch):
    from a_share_research import worker

    monkeypatch.setenv("GIT_COMMIT", "same-version")
    question = "营业收入和现金流是否同向变化？"
    session = _restored(conn, monkeypatch, UserQuestionRun(question=question))
    run = session.run_id
    memos.write(session)
    db.log_call(conn, run, "author", identity={"pi_version": "1.9.1"})
    first = session._submit({})
    assert session._classify_result({"results": [answers(r, contradicted=0.95) for r in first["requests"]]})["status"] == "review"
    round1 = session._review({
        "agree": False,
        "critique": "首轮旧退回意见。",
        "issues": [
            {"text": "首轮口径问题", "evidence": "[T.revenue]"},
            {"text": "PRIVATE_JUDGMENT_NOTE", "evidence": "[T.revenue]"},
        ],
    })
    assert session._classify_result(memos.classified(round1, "basis", "judgment"))["status"] == "rejected"

    revised1 = memos.TEXT.replace("现金流波动", "经营现金流波动")
    memos.write(session, revised1)
    second = session._submit({"responses": [{"issue": "R1.1", "reply": "已核对收入口径。[T.revenue]"}]})
    assert session._classify_result({"results": [answers(r, contradicted=0.95) for r in second["requests"]]})["status"] == "review"
    round2 = session._review({
        "agree": False,
        "critique": "现金流期间与合并口径不符。",
        "issues": [
            {"text": "把上年同期现金流写成本期", "evidence": "[T.op_cash]"},
            {"text": "PRIVATE_GAP_NOTE", "evidence": ""},
        ],
    })
    rejected2 = session._classify_result(memos.classified(round2, "fact", "gap"))
    assert rejected2["status"] == "rejected"

    worker.recover(conn)
    monkeypatch.setattr(research, "gather", lambda code: pytest.fail("must use frozen material"))

    def revise_after_resume(resumed):
        assert question in (resumed.workspace.author / "company.md").read_text()
        assert "question" not in resumed.material.snapshot()["data"]["extra"]
        ctx = resumed._context()
        assert ctx["system_prompt"] == research_mcp.author_prompt(resumed.material)["system_prompt"]
        assert rejected2["critique"] in ctx["prompt"]
        assert all(p["problem"] in ctx["prompt"] for p in rejected2["problems"])
        assert "现金流期间与合并口径不符。" in ctx["prompt"]
        assert "R2.1" in ctx["prompt"] and "把上年同期现金流写成本期" in ctx["prompt"] and "[T.op_cash]" in ctx["prompt"]

        author_files = "".join(
            p.read_text(encoding="utf-8") for p in resumed.workspace.author.rglob("*") if p.is_file()
        )
        exposed = json.dumps(ctx, ensure_ascii=False) + "\n" + author_files
        for secret in (
            "PRIVATE_JUDGMENT_NOTE", "PRIVATE_GAP_NOTE", "R1.1", "R1.2", "R2.2",
            "首轮旧退回意见", "首轮口径问题", research_mcp.DOUBT_TEXTS["contradicted"],
        ):
            assert secret not in exposed

        with pytest.raises(ValueError, match="缺少独立复核"):
            resumed.finish()
        memos.write(resumed, revised1.replace("经营现金流波动", "本期合并经营现金流波动"))
        receipt = resumed._submit({"responses": [{"issue": "R2.1", "reply": "已按本期合并现金流修正。[T.op_cash]"}]})
        review3 = resumed._classify_result(memos.classified(receipt))
        assert "R2.1" in review3["prompt"] and "已按本期合并现金流修正" in review3["prompt"]
        assert resumed._review(memos.APPROVE)["status"] == "complete"

    monkeypatch.setattr(research.runner_process, "run_research", revise_after_resume)
    research.execute(conn, run)
    status, error = conn.execute("SELECT status, error FROM runs WHERE id=?", (run,)).fetchone()
    body = research.report_body.load_report_body(
        conn.execute("SELECT body FROM reports WHERE run_id=?", (run,)).fetchone()[0], conn,
    )
    assert (status, error) == ("done", None)
    assert body["question"] == question and body["answer"]
    assert "本期合并经营现金流波动" in body["memo"]
    assert len(body["review_audit"]["rounds"]) == 3


@pytest.mark.parametrize("kind", ["author", "classify", "after_review"])
def test_research_keeps_wrong_pi_usage_but_never_publishes(conn, monkeypatch, kind):
    run = db.create_run(conn, "600519.SH", **BlindSecondCheckRun().db_fields())
    monkeypatch.setattr(research, "gather", lambda code: _moutai())

    def drift(session):
        call = {"step": "author", "usage": {"input": 5}, "seconds": 0.1, "error_kind": None,
                "stop_reason": "toolUse", "identity": {"pi_version": "1.10.0" if kind == "author" else "1.9.1"}}
        session._record_call(call)
        memos.write(session)
        result = memos.classified(session._submit({}))
        if kind == "classify":
            result["results"][0]["identity"].clear()
        session._classify_result(result)
        assert session._review(memos.APPROVE)["status"] == "complete"
        assert kind == "after_review"
        conn.execute("UPDATE calls SET identity=NULL WHERE run_id=? AND step='classify'", (run,))

    monkeypatch.setattr(research.runner_process, "run_research", drift)
    research.execute(conn, run)
    status, error = conn.execute("SELECT status,error FROM runs WHERE id=?", (run,)).fetchone()
    assert status == "failed" and ("Pi 版本" in error or "不一致" in error)
    assert not conn.execute("SELECT 1 FROM reports WHERE run_id=?", (run,)).fetchone()
    assert conn.execute("SELECT json_extract(usage,'$.input') FROM calls WHERE run_id=?", (run,)).fetchone()[0] == 5
    if kind == "classify":
        audit = conn.execute("SELECT identity FROM calls WHERE run_id=? AND step='classify'", (run,)).fetchone()
        assert "pi_version" not in json.loads(audit[0])


def test_partial_classifier_reply_keeps_uncited_and_cited_doubts(session):
    text = memo_text().replace("## 经营", "## 经营\n该业务已经退出。")
    receipt = submit(session, text)
    partial = memos.classified(receipt)
    partial["results"][0]["answers"].popitem()
    assert session._classify_result(partial)["status"] == "review"
    assert "该业务已经退出。" in [d["sentence"] for d in session.doubts]
    assert len(session.doubts) == len(session.parsed.entries) + len(session.parsed.uncited)


def test_memo_publication_and_links_through_tools_and_web(server, monkeypatch, tmp_path):
    from bs4 import BeautifulSoup
    from a_share_research import api_keys, reading, research_queries, service, web
    from a_share_research.tools import Context
    from a_share_research.tools.registry import invoke

    conn, client, _ = server
    m = material()
    m.table.append({"id": "M.close", "label": "收盘价", "unit": "元", "values": {m.market_date: "8.50"}})
    monkeypatch.setattr(research, "gather", lambda code: m)
    monkeypatch.setattr(workspace, "preload", lambda material: None)
    monkeypatch.setattr(web, "current_session", lambda request: "offline-owner")
    run = service.submit(conn, "601728", "memo-web", question="扣非利润的口径？")

    def reviewed(session):
        session._call("record_read", {"path": "disclosures/D1/p001.txt"})
        text = memo_text() + "\n## 回答\n扣非后的利润已剔除非经常性损益。[D1 p1 L15-17]\n"
        receipt = submit(session, text)
        assert session._classify_result(memos.classified(receipt))["status"] == "review"
        receipt = session._review({"agree": False, "critique": "短期**销量**待核。", "issues": [
            {"text": "扣非利润可持续性有分歧", "evidence": "[D1 p1 L16]"}]})
        assert session._classify_result(memos.classified(receipt, "judgment"))["status"] == "complete"

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run)
    report_id, raw = conn.execute("SELECT id,body FROM reports WHERE run_id=?", (run,)).fetchone()
    body = json.loads(raw)
    assert body["valuation_calc"] == {"not_priced": True, "close": 8.5, "as_of": m.market_date, "rule": "valuation-v1"}
    assert body["open_questions"][0]["where"] == "memo[0]"
    assert [i for i, p in enumerate(body["evidence_index"]) if p.get("question_ids")] == [0, 6]
    assert body["judgment"]["contract"] == JUDGMENT_CONTRACT and not {"business", "financial", "body"} & body.keys()
    assert research_queries.referenced_pdfs(conn) == [ANNUAL.sha256, Q3.sha256]
    principal = api_keys.authenticate(conn, api_keys.create(conn, "memo-tools"))
    ctx = Context(conn, tmp_path, principal)
    before = conn.total_changes
    compact = invoke(ctx, "research_report", {"report_id": report_id})["data"]
    report = compact["report"]
    assert report["schema_version"] == 3 and report["summary"] == body["summary"] and report["stance"] == body["stance"]
    assert report["review"] == {"agree": False, "critique": "短期**销量**待核。"}
    assert "memo" not in report and "evidence_index" not in report
    assert compact["diagnostics"]["review_binding"]["completed"]
    full = invoke(ctx, "research_report", {"report_id": report_id, "compact": False})["data"]
    assert full["report"]["memo"] == body["memo"]
    issue, = full["report"]["review_audit"]["issues"]
    assert issue["category"] == "judgment" and issue["where"] == "memo[0]" and not issue["blocking"]
    cite, = issue["cites"]
    assert (cite["source"], cite["page"], cite["first"], cite["last"]) == ("D1", 1, 16, 16)
    for view in (compact, full):
        source = view["evidence"]["sources"]["D1"]
        assert source["pages_available"] == source["read_pages"] == source["cited_pages"] == [1]
    assert invoke(ctx, "research_card", {"code": "601728"})["data"]["open_questions"] == body["open_questions"]
    hits = invoke(ctx, "research_search", {"q": "年报营业总收入", "section": "memo"})["data"]["items"]
    assert len(hits) == 1 and hits[0]["location"] == "memo[5]"
    assert hits[0]["path"] == reading.item_link(report_id, "memo[5]")
    all_hits, more = reading.search_items(conn, "年报营业总收入")
    assert not more and [h["location"] for h in all_hits] == ["memo[5]"]
    assert not reading.search_items(conn, "年报营业总收入", section="business")[0]
    library = client.get("/research-library", params={"q": "中国电信 年报营业总收入"})
    assert library.status_code == 200
    excerpt, = BeautifulSoup(library.text, "html.parser").select("a.hit-excerpt")
    assert excerpt["href"] == hits[0]["path"] and "研究备忘录" in excerpt.get_text()
    page = client.get(excerpt["href"])
    assert page.status_code == 200
    html = BeautifulSoup(page.text, "html.parser")
    assert html.select_one("#claim-memo-5 details[open]") and "预测" in html.select_one("#claim-memo-5").get_text()
    assert len(html.select("#memo #claim-memo-6")) == 1
    assert "已下载 1 页，已读页码 1，正文引用页码 1" in html.select_one("#research-scope").get_text()
    assert html.select_one('#summary .open-questions a')["href"] == reading.item_link(report_id, "memo[0]")
    chapters = [a["href"][1:] for a in html.select('nav[aria-label="报告章节"] a[href^="#"]')]
    assert {"memo", "risks", "checkpoints", "answer"} <= set(chapters)
    assert [tag["id"] for tag in html.select("article [id]") if tag["id"] in chapters] == chapters
    assert html.select_one('#stance a[href="#memo-stance"]') and html.select_one("#memo-stance")
    assert "扣非利润可持续性有分歧" in html.select_one("#claim-memo-0").get_text()
    assert "短期销量待核。" in html.get_text() and not html.select("#business")
    stock = client.get("/stock/601728.SH")
    assert stock.status_code == 200
    for pos in (0, 2, 4, 5):
        assert reading.item_link(report_id, f"memo[{pos}]") in stock.text
    assert conn.total_changes == before


def test_current_buy_publishes_host_valuation_and_stance(conn, monkeypatch):
    from a_share_research import service, valuation
    from support.valuation import assumptions, material as cable

    m = cable()
    m.extra["catalog"] = {"D0": m.doc.info()}
    m.table = [r for r in m.table if not r["id"].startswith("C.")]
    monkeypatch.setattr(research, "gather", lambda code: m)

    def unavailable(*args, **kwargs):
        raise research.sources.ReportRCUnavailable("离线未取数")

    monkeypatch.setattr(research.sources, "report_rc_window", unavailable)
    run = service.submit(conn, "603606", "memo-buy", independent=True)
    pricing = valuation.pricing_inputs(assumptions())

    def reviewed(session):
        computed = session._call("valuation", {"valuation": pricing}).structured_content["result"]
        row = next(r for r in computed if "现价隐含" in r["label"])
        text = memos.TEXT.replace("利润基期待核。[T.revenue]", f"以反推利润核实预期。[{row['id']}]")
        memos.reviewed(session, text, valuation=pricing)

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run)
    card = research_queries.company_card(conn, "603606")
    body = service.report_view(conn, card["report_id"])["report"]
    assert card["verdict"] == body["verdict"] == memos.decision(m)["verdict"]
    assert card["summary"] == body["summary"] == "现金转化仍需核对。"
    assert card["stance_calc"] == body["stance_calc"] == memos.decision(m)["stance"]
    assert card["stance_calc"]["action"] == "现在分批"
    assert card["valuation_calc"]["v2"]["support_below"] == valuation.compute(
        body["valuation"], m.table, m.market_date)["v2"]["support_below"]
    assert body["valuation"]["rationale"][0]["cites"][0]["ref"].startswith("C.")


def test_failed_source_identity_is_recorded_without_overwriting_last_card(conn, monkeypatch):
    from a_share_research import service

    old = research_queries.company_card(conn, "600519")["report_id"]
    monkeypatch.setattr(research, "gather", lambda code: _moutai())
    run = service.submit(conn, "600519", "bad-source", independent=True)

    def bad_source(session):
        session.material.extra["catalog"]["D0"]["period"] = "2024-12-31"
        memos.write(session)
        assert session._submit({})["status"] == "failed"

    monkeypatch.setattr(research.runner_process, "run_research", bad_source)
    research.execute(conn, run)
    failed = conn.execute("SELECT passed, body FROM reports WHERE run_id=?", (run,)).fetchone()
    assert not failed["passed"] and json.loads(failed["body"])["failure"]["category"] == "source_input"
    assert research_queries.company_card(conn, "600519")["report_id"] == old


CAPTURED_OPEN_QUESTIONS = json.loads((Path(__file__).parent / "data/review-open-questions-20261105.json").read_text())


@pytest.mark.parametrize("report_id,extra", [
    ("106", None),
    ("108", None),
    ("108", {"type": "omission", "where": "risks[0]"}),
    ("108", {"type": "omission", "where": "missing"}),
    ("108", {"type": "omission", "where": "stance"}),
    ("108", {"type": "omission", "where": "valuation"}),
])
def test_reviewed_nonblocking_open_questions_ship(report_id, extra):
    problems = [p | {"blocking": False} | (extra or {}) for p in CAPTURED_OPEN_QUESTIONS[report_id]["problems"]]
    assert open_questions(problems, reviewed=True) == problems
    assert open_questions(problems, reviewed=False) is None
    if extra:
        problems[0]["id"] = None
        assert open_questions(problems, reviewed=True) is None


@pytest.mark.parametrize("problems,reviewed", [
    ([p | {"blocking": False} for p in CAPTURED_OPEN_QUESTIONS["108"]["problems"]], False),
    ([{"blocking": True} | {k: v for k, v in CAPTURED_OPEN_QUESTIONS["108"]["problems"][0].items() if k != "blocking"}], True),
    ([{"blocking": None} | {k: v for k, v in CAPTURED_OPEN_QUESTIONS["108"]["problems"][0].items() if k != "blocking"}], True),
    ([{"id": None, "blocking": False} | {k: v for k, v in CAPTURED_OPEN_QUESTIONS["108"]["problems"][0].items() if k not in ("id", "blocking")}], True),
    (CAPTURED_OPEN_QUESTIONS["108"]["problems"], True),
    ([{"where": "risks[0]", "problem": "引文不在所引页"}], False),
    ([], True),
])
def test_non_shippable_open_questions_block(problems, reviewed):
    assert open_questions(problems, reviewed=reviewed) is None


def _execute_open_questions(tmp_path, monkeypatch, problems, *, blocking=None, evidence=""):
    conn = db.migrate_database(tmp_path / "isolated.db")
    run = db.create_run(conn, MOUTAI.code)
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MOUTAI))

    def reviewed(session):
        issues = [{"text": p["problem"], "evidence": evidence} for p in problems]
        categories = [blocking if blocking and i == 1 else "omission" if p["type"] == "omission" else "judgment"
                      for i, p in enumerate(problems)]
        for turn in range(3 if blocking else 1):
            memos.write(session, memos.TEXT.replace("现金流波动", "现金流" + "仍" * turn + "波动"))
            receipt = session._submit({})
            assert session._classify_result(memos.classified(receipt))["status"] == "review"
            verdict = session._review(memos.APPROVE | {"issues": issues})
            result = session._classify_result(memos.classified(verdict, *categories))
            assert result["status"] == (("rejected" if turn < 2 else "failed") if blocking else "complete")

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run)
    row = conn.execute("SELECT r.status, p.passed, p.body FROM runs r JOIN reports p ON p.run_id = r.id").fetchone()
    from a_share_research.model_profile import judgment_identity
    frozen = json.loads(conn.execute("SELECT identity FROM runs WHERE id=?", (run,)).fetchone()[0])
    assert json.loads(row["body"])["judgment"] == judgment_identity(frozen)
    conn.close()
    return row["status"], row["passed"], json.loads(row["body"])


@pytest.mark.parametrize("report_id,where", [("106", None), ("108", None), ("108", "memo[2]")])
def test_open_questions_publish_the_report_with_named_gaps(tmp_path, monkeypatch, report_id, where):
    problems = deepcopy(CAPTURED_OPEN_QUESTIONS[report_id]["problems"])
    status, passed, body = _execute_open_questions(tmp_path, monkeypatch, problems, evidence="[T.revenue]" if where else "")
    assert [q["where"] for q in body["open_questions"]] == [where or "missing"] * len(problems)
    if where:
        assert body["evidence_index"][2]["question_ids"] == [q["id"] for q in body["open_questions"]]
        assert all("question_ids" not in p for i, p in enumerate(body["evidence_index"]) if i != 2)
    assert (status, passed) == ("done", 1) and "failure" not in body and "problems" not in body
    assert [q["id"] for q in body["open_questions"]] == [f"R1.{i+1}" for i in range(len(problems))]
    assert body["gaps"][-len(problems):] == [f"复核认为尚未完成：{p['problem']}" for p in problems]
    assert [q["type"] for q in body["open_questions"]] == ["question"] * len(problems)
    from a_share_research import service
    conn = db.migrate_database(tmp_path / "isolated.db")
    conn.execute('PRAGMA query_only=ON')
    before = conn.total_changes
    card = research_queries.company_card(conn, body["code"][:6])
    assert card["status"] == "有效" and card["open_questions"] == body["open_questions"]
    assert research_queries.card_or_none(conn, body["code"][:6])["open_questions"] == body["open_questions"]
    assert service.report_view(conn, card["report_id"], compact=True)["report"]["open_questions"] == body["open_questions"]
    assert conn.total_changes == before
    conn.close()


@pytest.mark.parametrize("blocking", ["fact", "basis", "calculation"])
def test_a_disputed_claim_still_fails_the_report(tmp_path, monkeypatch, blocking):
    problems = deepcopy(CAPTURED_OPEN_QUESTIONS["108"]["problems"])
    status, passed, body = _execute_open_questions(tmp_path, monkeypatch, problems, blocking=blocking)
    assert len(body["review_audit"]["rounds"]) == 3
    assert body["facts"] == {} and body["facts_reviewed"] is True
    assert not {"memo", "risks", "checkpoints", "verdict"} & body.keys()
    assert (status, passed) == ("failed", 0) and body["failure"]["category"] == "substantive_review"
    assert "open_questions" not in body


def test_an_unresolved_omission_publishes_with_its_label(tmp_path, monkeypatch):
    problems = deepcopy(CAPTURED_OPEN_QUESTIONS["108"]["problems"])
    problems[0] |= {"type": "omission", "where": "risks[0]"}
    status, passed, body = _execute_open_questions(tmp_path, monkeypatch, problems)
    assert (status, passed) == ("done", 1) and "failure" not in body
    assert body["open_questions"][0]["type"] == "omission"
    assert body["gaps"][-len(problems)] == f"复核指出遗漏：{problems[0]['problem']}"


def test_shared_evidence_failures_sync_facts_without_author_guidance(session, monkeypatch):
    import pandas as pd
    from a_share_research import conditions, sources

    monkeypatch.setattr(conditions, "query", lambda api, **params: pd.DataFrame(columns=["month", *conditions.MACRO["pmi"][1]]))
    monkeypatch.setattr(sources, "announcements", lambda code, query="", days=180, *, end=None: ([], {"truncated": True}))
    assert session._evidence_call("macro", {"series": "pmi"}).is_error
    assert not session._evidence_call("announcements", {"code": session.material.code[:6]}).is_error
    limit = sources.ANNOUNCEMENT_PAGE_SIZE * sources.ANNOUNCEMENT_MAX_PAGES
    for role in (session.workspace.author, session.workspace.review):
        text = (role / "company.md").read_text(encoding="utf-8")
        assert "cn_pmi" in text and f"超过{limit}条" in text
        assert not any(
            g in text for g in ("请检查", "请缩小", "请用", "commodities", "或换", "请换", "请记录", "read_disclosure")
        )


def test_doubt_wording_only_reaches_review_not_audit_even_on_partial_reply(session, tmp_path, monkeypatch):
    from a_share_research import prompts, reviewing

    custom = {
        "unverified": "提示资源：分类未完成",
        "contradicted": "提示资源：引文冲突",
        "absent": "提示资源：引文未覆盖",
        "uncited": "提示资源：缺少引证",
    }
    asset = tmp_path / "doubts.json"
    asset.write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps({k: v for k, v in custom.items() if k != "uncited"}, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        prompts.load_texts(str(bad_file), *research_mcp.DOUBT_REASONS)

    monkeypatch.setattr(research_mcp, "DOUBT_TEXTS", prompts.load_texts(str(asset), *research_mcp.DOUBT_REASONS))
    text = memo_text().replace("## 经营\n", "## 经营\n公司已投产二期项目。\n")
    receipt = submit(session, text)
    partial = [answers(r) for r in receipt["requests"]]
    del partial[0]["answers"][next(iter(partial[0]["answers"]))]
    fallback = session._classify_result({"results": partial})
    assert fallback["status"] == "review" and session.classify_paths[-1] == "support:error_all_doubtful"
    assert session.doubts and {d["reason"] for d in session.doubts} == {"unverified"}
    assert custom["unverified"] in fallback["prompt"]

    session._review({"agree": False, "critique": "补核引文", "issues": [{"text": "核实收入期间", "evidence": "[T.revenue]"}]})
    session._classify_result({"results": [{"answers": {"i0_category": {"choice": "fact", "probabilities": {"fact": 1.0}}},
                                           "stop_reason": "stop", "error": None, "usage": None, "seconds": 0.1, "identity": {}}]})
    (session.workspace.author / "report.md").write_text(text, encoding="utf-8")
    (session.workspace.author / "decision.json").write_text(json.dumps(DECISION, ensure_ascii=False), encoding="utf-8")
    receipt2 = session._submit({"responses": [{"issue": "R1.1", "reply": "已核实。[T.revenue 2026-09-30]"}]})
    classified = session._classify_result({"results": [answers(r, 0.7, 0.1, uncited=0.8) for r in receipt2["requests"]]})
    assert classified["status"] == "review"
    assert all(custom[key] in classified["prompt"] for key in ("contradicted", "uncited"))
    session._review(memos.APPROVE)
    monkeypatch.setattr(research_mcp, "DOUBT_TEXTS", {k: f"后续改版：{k}" for k in research_mcp.DOUBT_REASONS})
    projected_rounds = reviewing.audit_view(session.review_audit())["rounds"]
    assert {d["reason"] for d in projected_rounds[0]["doubts"]} == {"unverified"}
    assert {d["reason"] for d in projected_rounds[-1]["doubts"]} == {"contradicted", "uncited"}
    assert "提示资源：" not in json.dumps(session.review_audit(), ensure_ascii=False)
