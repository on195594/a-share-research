"""Memo submissions: line citations through the existing checks, frozen copies, classifier routing, input modes.

The disclosure page is the first page of 中国电信 2026 三季报 (run 335), cut to its key figures table.
"""
import json
from copy import deepcopy

import pytest

from a_share_research import db, memo, research, research_mcp, research_queries, workspace
from a_share_research.material import Material
from a_share_research.report import BlindSecondCheckRun, UserQuestionRun
from a_share_research.research_mcp import ResearchSession
from a_share_research.research_tools import calculate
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
    items = request["context"]["state"]["items"]

    def answer(key: str, question: dict) -> dict:
        if question["type"] == "bool":
            return {"type": "bool", "probability": uncited}
        c, a = (contradicted, absent) if only in items[key]["claim"] else (0.02, 0.02)
        return {"type": "choice", "choice": "consistent", "confidence": 0.5,
                "probabilities": {"consistent": 1 - c - a, "contradicted": c, "absent": a}}
    return {"answers": {k: answer(k, q) for k, q in request["context"]["questions"].items()},
            "stop_reason": "stop", "usage": {"input": 1}, "seconds": 0.1, "identity": {"model": "gpt-6-luna", "pi_version": "1.9.1"}}


def failed_classifier() -> dict:
    return {"answers": None, "stop_reason": "error", "error": "down", "usage": None, "seconds": 0.1, "identity": {}}


def asked(receipt: dict, sentence: str) -> str:
    """The evidence sent to the classifier with the one cited claim containing `sentence`."""
    states = [r["context"]["state"] for r in receipt["requests"]]
    [found] = [item["evidence"] for s in states for item in s["items"].values() if sentence in item["claim"]]
    return found


def test_table_evidence_names_the_subject_and_what_each_date_covers(session):
    # 工业富联: correct cumulative margins were called a conflict because the row gave only period-end dates.
    session.material.table += [
        {"id": "T.gross_margin", "label": "毛利率", "unit": "%",
         "values": {"2026-03-31": "7.35", "2026-06-30": "7.15", "2026-09-30": "7.09"}},
        {"id": "T.revenue_q", "label": "营业总收入（单季，本期累计减上季累计）", "unit": "亿元", "values": {"2026-09-30": "1210.89"}},
        {"id": "T.inventory", "label": "存货", "unit": "亿元", "values": {"2026-09-30": "35.20"}}]
    margin = "今年一季度、上半年、前三季度累计毛利率为 7.35%、7.15%、7.09%。"
    mixed = "第三季度收入 1210.89 亿元，期末存货 35.20 亿元。"
    receipt = submit(session, memo_text().replace(
        "## 经营\n", f"## 经营\n{margin}[T.gross_margin]\n{mixed}[T.revenue_q 2026-09-30; T.inventory 2026-09-30]\n"))
    lines = asked(receipt, margin)
    assert "中国电信·毛利率" in lines
    for covered, value in (("2026年一季度累计", "7.35"), ("2026年上半年累计", "7.15"), ("2026年前三季度累计", "7.09")):
        assert any(covered in part and value in part for part in lines.split("；"))
    quarter, balance = asked(receipt, mixed).splitlines()
    assert "2026年第三季度单季" in quarter and "2026-09-30 期末" in balance and "累计（" not in balance


SUBSIDIARY = """被担保人为公司全资子公司沪士泰国。
单位：万元
项目        2026年1-11月    2026年1-6月
营业收入      210,000.00      90,000.00
净利润         51,234.56      18,449.79"""


def test_calculation_evidence_reaches_the_source_of_every_input(session):
    # 沪电股份: eleven months less the first half is July to November, but the evidence showed two bare amounts.
    m = session.material
    m.extra["sources"]["D1"]["pages"][2] = m.extra["sources"]["D1"]["raw_pages"][2] = SUBSIDIARY
    line = {"source": "D1", "page": 2, "line": 5, "unit": "万元"}
    m.table.append(calculate(m.table, "差额用途", "difference", line | {"value": "51234.56", "label": "泰国净利润", "period": "前11月"},
                             line | {"value": "18449.79", "label": "泰国净利润", "period": "上半年"}, material=m))
    m.table.append(calculate(m.table, "占比用途", "ratio_pct", {"ref": "C.1"}, {"ref": "T.net_profit", "period": "2026-09-30"}, material=m))
    assert m.table[-2]["values"] == {"result": "32784.77"}
    claim, share = "泰国子公司 7—11 月净利润 32784.77 万元。", "这相当于前三季度归母净利润的 1.25%。"
    receipt = submit(session, memo_text().replace("## 经营\n", f"## 经营\n{claim}[C.1]\n{share}[C.2]\n"))
    shown = asked(receipt, claim)
    result, left, right = shown.index("32784.77"), shown.index("left：51234.56万元"), shown.index("right：18449.79万元")
    assert result < left < right
    for operand in (shown[left:right], shown[right:]):
        # The header and subject come from the disclosure; the author's own period is marked as a claim.
        assert "2026年1-11月    2026年1-6月" in operand and "沪士泰国" in operand and "2026年第三季度报告》第2页" in operand
        assert "作者标注「泰国净利润，" in operand
    assert "差额用途" not in shown
    # A calculation built on another one carries that one's inputs too.
    chained = asked(receipt, share)
    assert "中国电信·归母净利润，2026年前三季度累计" in chained and "left：51234.56万元" in chained


def test_a_wider_population_with_the_same_figure_is_still_judged_and_reaches_the_reviewer(session):
    # 万辰集团: a figure about members who bought in the month was written as one about all members.
    source = "第三季度各月交易会员的人均购买次数均超过 3 次，同比增长 14.84%。"
    m = session.material
    m.extra["sources"]["D1"]["pages"][2] = m.extra["sources"]["D1"]["raw_pages"][2] = source
    claim = "三季度全体会员人均每月购买超过 3 次，同比增长 14.84%。"
    receipt = submit(session, memo_text().replace("## 经营\n", f"## 经营\n{claim}[D1 p2 L1]\n"))
    assert receipt["status"] == "classify" and source in asked(receipt, claim)
    receipt = session._classify_result({"results": [answers(r, contradicted=0.9, only=claim) for r in receipt["requests"]]})
    [doubt] = session.doubts
    assert doubt["sentence"] == claim and doubt["reason"] == "contradicted"
    assert source in receipt["prompt"] and memo_text().splitlines()[1] in receipt["prompt"]


def test_uncited_figure_cannot_borrow_its_neighbours_citation(session):
    # 262.07 is in the lines the item cites, but as net profit, so the number check alone lets this sentence through.
    claim = "新增订单 262.07 亿元。"
    receipt = submit(session, memo_text().replace("\n\n## 检查点", f"{claim}\n\n## 检查点"))
    receipt = session._classify_result({"results": [answers(r, uncited=0.9) for r in receipt["requests"]]})
    assert any(claim in line and research_mcp.DOUBT_TEXTS["uncited"] in line for line in receipt["prompt"].splitlines())


def test_classifier_failure_turns_every_sentence_into_a_doubt(session, conn):
    # The checkpoint restates the draft's own forecast bound: a figure without a citation that passes the checks.
    prose, own_figure = "公司已完成核心网改造。", "本次预测下限为 5000 亿元。"
    text = memo_text().replace("## 经营\n", f"## 经营\n{prose}\n")
    receipt = submit(session, text.rstrip("\n") + own_figure + "\n")
    assert receipt["status"] == "classify"
    asked = [s for r in receipt["requests"] for s in r["context"]["state"].get("sentences", {}).values()]
    assert {prose, own_figure} <= set(asked)
    receipt = session._classify_result({"results": [failed_classifier() for _ in receipt["requests"]]})
    assert receipt["status"] == "review"
    assert session.classify_paths == ["support:error_all_doubtful"]
    cited = [e.text for e in session.parsed.entries if e.cites]
    assert cited and sorted(d["sentence"] for d in session.doubts) == sorted([*cited, prose, own_figure])
    assert prose in receipt["prompt"] and own_figure in receipt["prompt"]
    assert {d["reason"] for d in session.doubts} == {"unverified"}
    assert research_mcp.DOUBT_TEXTS["unverified"] in receipt["prompt"]
    errors = conn.execute("SELECT error FROM calls WHERE run_id=? AND step='classify'", (session.run_id,)).fetchall()
    assert errors and all(e[0] for e in errors)


def test_doubts_go_to_review_with_their_evidence(session):
    receipt = submit(session, memo_text().replace("## 经营\n", "## 经营\n公司已完成核心网改造。\n"))
    receipt = session._classify_result({"results": [answers(r, 0.1, 0.6, uncited=0.9) for r in receipt["requests"]]})
    assert receipt["status"] == "review"
    reasons = [d["reason"] for d in session.doubts]
    assert reasons.count("uncited") == 1 and len(reasons) == 1 + len([e for e in session.parsed.entries if e.cites])
    # The reviewer reads what each doubt cites, and from which document, without opening the files.
    assert "23,277,230,794.55" in receipt["prompt"] and research_mcp.DOUBT_TEXTS["uncited"] in receipt["prompt"]
    assert "季度报告》第" in receipt["prompt"]


def test_frozen_submission_and_review_binding(session):
    receipt = submit(session, memo_text())
    session._classify_result({"results": [answers(r) for r in receipt["requests"]]})
    frozen = (session.workspace.review / "submission" / "report.md").read_text(encoding="utf-8")
    # Editing the workspace after submit changes neither the reviewed copy nor what would publish.
    (session.workspace.author / "report.md").write_text("改过", encoding="utf-8")
    assert (session.workspace.review / "submission" / "report.md").read_text(encoding="utf-8") == frozen

    receipt = session._review({"agree": False, "critique": "扣非口径有误", "issues": [
        {"text": "扣非利润数字取错期间", "evidence": f"[{CORE_PROFIT_LINES}]"}]})
    assert receipt["status"] == "rejected" and receipt["stage"] == "review"
    assert session.reviewed_seq == session.draft_seq == 1

    # A new submission gets a new digest; the earlier review no longer covers it.
    receipt = submit(session, memo_text().replace("暂不建仓", "暂不建仓，等待年报"))
    assert session.draft_seq == 2 and session.reviewed_seq is None
    session.problems = []
    with pytest.raises(ValueError, match="缺少独立复核"):
        session.finish()


def _review_round(session, turn, agree, *issues):
    receipt = submit(session, memo_text().replace("暂不建仓", "暂不建仓" + "，再等等" * turn))
    session._classify_result(memos.classified(receipt))
    return session._review({"agree": agree, "critique": "基本同意", "issues": [{"text": t, "evidence": ""} for t in issues]})


def test_a_review_without_issues_publishes_even_when_the_reviewer_disagrees(session):
    # Disagreement belongs in the critique the reader sees; only errors to correct go back.
    assert _review_round(session, 0, False)["status"] == "complete"
    report, problems, reviewed = session.finish()
    assert reviewed and not problems
    assert report["memo"].startswith("## 结论") and report["evidence_index"] and "business" not in report and "financial" not in report
    assert session.review_audit()["classify_paths"] == ["support:classified"]


@pytest.mark.parametrize("agree", [True, False])
def test_every_issue_the_reviewer_files_goes_back(session, agree):
    # Runs 412, 423 and 376 shipped errors the reviewer had filed, because a second model called them something else.
    first = _review_round(session, 0, agree, "漏掉回购占用的现金", "门槛价下调另有原因")
    assert first["status"] == "rejected" and [p["id"] for p in first["problems"]] == ["R1.1", "R1.2"]
    assert all(p["blocking"] for p in session.finish()[1])
    assert _review_round(session, 1, agree)["status"] == "complete"


def test_the_run_fails_when_two_revisions_leave_an_error(session):
    assert [_review_round(session, turn, True, "期间取错")["status"] for turn in range(3)] == ["rejected", "rejected", "failed"]


def test_classifier_answers_are_kept_with_what_they_were_about(session, conn):
    assert _review_round(session, 0, True)["status"] == "complete"
    kept = [json.loads(r[0]) for r in conn.execute("SELECT identity FROM calls WHERE run_id=? ORDER BY id", (session.run_id,))]
    subjects = {k: v for call in kept for k, v in call["subjects"].items()}
    assert set(subjects.values()) == {e.where for e in session.parsed.entries if e.cites} | {e.where for e in session.parsed.uncited}
    assert all(call["answers"].keys() == call["subjects"].keys() and call["draft_seq"] == 1 for call in kept)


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
        assert not any("hurdle_price" in (role / f).read_text(encoding="utf-8") for f in files)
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
    assert session._review(memos.APPROVE | {"issues": [{"text": "核实口径", "evidence": "[T.op_cash]"}]})["status"] == "rejected"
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
    "same_version", "code_commit", "post_submit_commit", "missing_identity", "calls", "time", "torn_submission", "unrecovered", "unknown_code",
])
def test_pre_submit_and_failed_resume_preserve_identity_budget_and_original_deadline(conn, monkeypatch, case):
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
    if case == "post_submit_commit":
        memos.write(session)
        first = session._submit({})
        session._classify_result(memos.classified(first))
        assert session._review(memos.APPROVE | {"issues": [{"text": "核实口径", "evidence": "[T.op_cash]"}]})["status"] == "rejected"
    original_row = conn.execute("SELECT started_at, identity FROM runs WHERE id=?", (run,)).fetchone()
    original_started_at = original_row["started_at"]
    original_identity = json.loads(original_row["identity"])
    assert original_identity["code_commit"] == (None if case == "unknown_code" else "commit-a")

    if case != "unrecovered":
        worker.recover(conn)
    if case in ("code_commit", "post_submit_commit"):
        monkeypatch.setenv("GIT_COMMIT", "commit-b")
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
    else:
        assert after["status"] == "failed" and report is None
        saved_identity = json.loads(after["identity"])
        if case != "missing_identity":
            assert saved_identity["code_commit"] == original_identity["code_commit"]
            for key in ("profile_sha256", "contract", "author", "reviewer", "effective_model_call_limit"):
                assert saved_identity[key] == original_identity[key]
        assert ("已用尽" if case in ("calls", "time") else "不一致") in after["error"]

    # Terminal runs (done or failed) must never re-gather, enter runner or overwrite terminal audit fields.
    frozen_after = dict(after)
    monkeypatch.setattr(research, "gather", lambda code: pytest.fail("terminal run must not gather"))
    monkeypatch.setattr(research.runner_process, "run_research", lambda s: pytest.fail("terminal run must not run"))
    research.execute(conn, run)
    assert dict(conn.execute("SELECT status, error, started_at, finished_at, identity FROM runs WHERE id=?", (run,)).fetchone()) == frozen_after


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
            {"text": "PRIVATE_EARLIER_NOTE", "evidence": "[T.revenue]"},
        ],
    })
    assert round1["status"] == "rejected"

    revised1 = memos.TEXT.replace("现金流波动", "经营现金流波动")
    memos.write(session, revised1)
    second = session._submit({"responses": [{"issue": "R1.1", "reply": "已核对收入口径。[T.revenue]"}]})
    assert session._classify_result({"results": [answers(r, contradicted=0.95) for r in second["requests"]]})["status"] == "review"
    rejected2 = session._review({
        "agree": False,
        "critique": "现金流期间与合并口径不符。",
        "issues": [
            {"text": "把上年同期现金流写成本期", "evidence": "[T.op_cash]"},
        ],
    })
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
            "PRIVATE_EARLIER_NOTE", "R1.1", "R1.2",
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


def test_an_uncorrected_error_fails_the_report_without_endorsing_any_of_it(tmp_path, monkeypatch):
    conn = db.migrate_database(tmp_path / "isolated.db")
    run = db.create_run(conn, MOUTAI.code)
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MOUTAI))

    def reviewed(session):
        for turn in range(3):
            memos.write(session, memos.TEXT.replace("现金流波动", "现金流" + "仍" * turn + "波动"))
            assert session._classify_result(memos.classified(session._submit({})))["status"] == "review"
            result = session._review(memos.APPROVE | {"issues": [{"text": "期间取错", "evidence": "[T.revenue]"}]})
            assert result["status"] == ("rejected" if turn < 2 else "failed")

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run)
    status, passed, body = conn.execute("SELECT r.status, p.passed, p.body FROM runs r JOIN reports p ON p.run_id = r.id").fetchone()
    body = json.loads(body)
    from a_share_research.model_profile import judgment_identity
    assert body["judgment"] == judgment_identity(json.loads(conn.execute("SELECT identity FROM runs WHERE id=?", (run,)).fetchone()[0]))
    assert len(body["review_audit"]["rounds"]) == 3 and body["review_audit"]["rounds"][-1]["issues"][0]["where"].startswith("memo[")
    assert body["facts"] == {} and body["facts_reviewed"] is True
    assert not {"memo", "risks", "checkpoints", "verdict", "open_questions"} & body.keys()
    assert (status, passed) == ("failed", 0) and body["failure"]["category"] == "substantive_review"
    conn.close()
