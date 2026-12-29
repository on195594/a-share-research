"""Program comparison of a continuation's assumptions with the report it follows. Numbers follow runs 372 and 341."""
import json
from copy import deepcopy

from a_share_research import db, reading, research, research_mcp, revisions, valuation
from a_share_research.workspace import Submission, evidence_files
from support import memos
from support.continuation import BODY
from support.reports import MATERIAL

TABLE = [{"id": "T.net_profit", "label": "归母净利润", "unit": "亿元", "values": {}}]


def forecast(low, high, metric="T.net_profit", period="2026-12-31"):
    return {"text": "看年报", "forecast": {"metric": metric, "period": period, "low": low, "high": high, "confidence": 75}}


def report(hurdle=31.2472, neutral_pe=8, checkpoints=(), **valuation):
    def scenario(profit, pe, probability):
        return {"profit": profit, "exit_pe": pe, "probability": probability}
    return {"valuation": {"basis": "net_profit", "years": [2026, 2027, 2028], "payout_pct": 55, "scenarios": {
                "保守": scenario([207, 175, 155], 6.5, 30), "中性": scenario([223, 230, 250], neutral_pe, 50),
                "乐观": scenario([240, 275, 310], 10.5, 20)}} | valuation,
            "valuation_calc": {"v2": {"support_below": hurdle}}, "checkpoints": list(checkpoints)}


def compare(before, after):
    return revisions.compare(revisions.terms(before), revisions.terms(after), TABLE)


def test_only_numbers_that_differ_are_listed():
    result = compare(report(checkpoints=[forecast(205, 241)]),
                     report(30.2439, 7.4, checkpoints=[forecast(207.0, 239.0)], payout_pct=55.0))
    assert result == {"not_compared": [], "changed": [
        {"item": "中性情景退出市盈率", "before": "8 倍", "after": "7.4 倍"},
        {"item": "期望回报门槛价", "before": "31.25 元", "after": "30.24 元"},
        {"item": "2026-12-31 归母净利润预测", "before": "205 至 241 亿元（把握 75%）", "after": "207 至 239 亿元（把握 75%）"}]}


def test_inputs_closer_than_the_usual_rounding_and_a_changed_confidence_still_show():
    result = compare(report(30.5, 14.596, checkpoints=[forecast(1, 2)]),
                     report(30.51, 14.603, checkpoints=[{"forecast": forecast(1, 2)["forecast"] | {"confidence": 90}}]))
    assert [c["item"] for c in result["changed"]] == ["中性情景退出市盈率", "期望回报门槛价", "2026-12-31 归母净利润预测"]


def test_profit_is_matched_by_calendar_year_when_the_forecast_years_roll():
    result = compare(report(), report(years=[2027, 2028, 2029]))
    assert {c["item"]: (c["before"], c["after"]) for c in result["changed"]}["中性情景 2027–2028 年利润"] == ("230 / 250 亿元", "223 / 230 亿元")


def test_another_profit_basis_is_named_instead_of_comparing_its_multiples():
    result = compare(report(), report(basis="core_profit", payout_pct=40))
    assert [c["item"] for c in result["changed"]] == ["利润口径"] and "口径不同" in result["not_compared"][0]


def test_a_forecast_for_a_period_disclosed_in_between_is_settled_not_revised():
    assert compare(report(checkpoints=[forecast(1, 2, period="2026-09-30")]), report(checkpoints=[forecast(3, 4)]))["changed"] == []


def test_dropping_the_price_shows_and_incomplete_old_records_are_never_read_as_unchanged():
    unpriced = {"valuation": {"not_priced": {"text": "亏损"}, "next_evidence": "年报"}, "checkpoints": []}
    assert compare(report(), unpriced)["changed"] == [{"item": "定价", "before": "已定价", "after": "不定价"}]
    legacy = report(checkpoints=[{"text": "看年报", "forecast": {"metric": "T.net_profit", "period": "2026-12-31"}}])
    del legacy["valuation"]["scenarios"]["中性"]["probability"]
    assert compare(legacy, report(checkpoints=[forecast(1, 2)])) == {"changed": [], "not_compared": ["上次或本次没有可比的估值记录"]}


def quoted(day, close="35.36", cap="7016.87103162"):
    return [{"id": "T.net_profit", "label": "归母净利润", "unit": "亿元", "values": {"2025-12-31": "352.86"}},
            {"id": "M.close", "label": "收盘价", "unit": "元", "values": {day: str(close)}},
            {"id": "M.total_mv", "label": "总市值", "unit": "亿元", "values": {day: str(cap)}}]


def priced(neutral_pe=15.0, payout=36, probabilities=(25, 55, 20), conservative=(537, 495, 420), years=(2026, 2027, 2028)):
    """工业富联 #358: 2026-12-25 close and frozen scenario inputs."""
    scenarios = {name: {"profit": list(profit), "exit_pe": pe, "probability": p} for name, profit, pe, p in zip(
        ("保守", "中性", "乐观"), (conservative, (584, 651, 714), (611, 792, 924)), (10, neutral_pe, 14), probabilities)}
    return {"valuation": {"basis": "net_profit", "years": list(years), "payout_pct": payout, "scenarios": scenarios,
                          "rationale": [{"text": "依据"}]}, "checkpoints": []}


DAY = "2026-12-25"


def restore(before, after, table=None):
    # The frozen hurdle plays no part here: every price is recomputed at this draft's close.
    return revisions.restorations(revisions.terms(before, 1), revisions.terms(after, 1), table or quoted(DAY), DAY)


def test_restoring_one_multiple_shows_the_hurdle_crossed_in_either_direction():
    high = {"hurdle_price": 40.16, "annual_return_pct": 16.13, "meets": True}
    low = {"hurdle_price": 34.62, "annual_return_pct": 9.01, "meets": False}
    assert restore(priced(11.5), priced(15)) == {"current": high, "items": [
        {"item": "中性情景退出市盈率", "before": "11.5 倍", "after": "15 倍", "outcome": low, "crosses": True}]}
    back = restore(priced(15), priced(11.5))
    assert back["current"] == low and back["items"][0]["outcome"] == high and back["items"][0]["crosses"]


def test_crossing_is_judged_before_rounding():
    calc = valuation.compute_validated(priced()["valuation"], quoted(DAY), DAY)
    # The same shown price and return on both sides of the line.
    cap = 7016.87103162 * calc["v2"]["support_below"] / 35.36 * 1.00001
    result = restore(priced(payout=36.05), priced(), quoted(DAY, cap=cap))
    [item] = result["items"]
    shown = {"hurdle_price": 35.36, "annual_return_pct": 10.0}
    assert result["current"] == shown | {"meets": False}
    assert item["outcome"] == shown | {"meets": True} and item["crosses"]


def test_each_changed_assumption_goes_back_alone_and_probabilities_together():
    before = priced(14, 40, (40, 45, 15), (480, 450, 300))
    result = restore(before, priced())
    assert [(i["item"], i["before"], i["after"]) for i in result["items"]] == [
        ("派息率", "40%", "36%"),
        ("三情景概率", "保守 40% / 中性 45% / 乐观 15%", "保守 25% / 中性 55% / 乐观 20%"),
        ("保守情景 2026–2028 年利润", "480 / 450 / 300 亿元", "537 / 495 / 420 亿元"),
        ("中性情景退出市盈率", "14 倍", "15 倍")]
    for item, alone in zip(result["items"], (priced(payout=40), priced(probabilities=(40, 45, 15)),
                                             priced(conservative=(480, 450, 300)), priced(14)), strict=True):
        v2 = valuation.compute_validated(alone["valuation"], quoted(DAY), DAY)["v2"]
        assert item["outcome"]["hurdle_price"] == round(v2["support_below"], 2)
        assert item["outcome"]["annual_return_pct"] == round(v2["annual_return"] * 100, 2)
    assert restore(priced(), priced())["items"] == []


def test_restoring_all_profits_can_cross_even_if_individual_scenarios_do_not():
    before = priced()
    for scenario in before["valuation"]["scenarios"].values():
        scenario["profit"][-1] *= 0.85
    result = restore(before, priced())
    assert [i["item"] for i in result["items"] if i["crosses"]] == ["三情景 2026–2028 年利润"]


def test_an_unpriceable_or_incomparable_previous_number_is_never_read_as_no_crossing():
    [loss] = restore(priced(conservative=(-100, -200, -300)), priced())["items"]
    assert loss["outcome"] is None and not loss["crosses"]
    assert restore(priced(years=(2025, 2026, 2027)), priced()) is None
    other = priced()
    other["valuation"]["basis"] = "core_profit"
    assert restore(other, priced()) is None


def continuation(before):
    material = deepcopy(MATERIAL)
    material.market_date, material.table = DAY, material.table + quoted(DAY)
    material.extra["prior"] = {"report_id": 1, "researched": "2026-11-20", "period": "2026-09-30", **revisions.terms(before, 34.62)}
    return material


def review_text(material, draft, **kwargs):
    return research_mcp.review_prompt(material, Submission("稿件", json.dumps({}), "0" * 64), draft=draft, doubts=[], **kwargs)["prompt"]


def test_reviewer_reads_the_comparison_and_a_first_report_has_none():
    material, draft = continuation(priced(11.5)), priced()
    material.extra["context"] = [{"report_id": 2, "request": {"question": "旧提问"},
                                  "claims_to_recheck": {"memo": "旧稿"}, "checkpoints": ["核实回款"]}]
    files = evidence_files(material)
    assert json.loads(files["prior.json"]) == {"report_id": 1, "researched": "2026-11-20", "period": "2026-09-30"}
    assert "旧稿" not in files["company.md"] and "旧提问" not in files["company.md"]
    assert "核实回款" in files["company.md"]
    for text in (review_text(material, draft), review_text(material, draft, previous=[])):
        assert "中性情景退出市盈率：11.5 倍 → 15 倍" in text and "期望回报门槛价：34.62 元 → 40.16 元" in text
        [line] = [x for x in text.splitlines() if "【跨线】中性" in x]
        assert all(x in line for x in ("本稿 15 倍", "11.5 倍", "34.62 元", "9.01%")) and "2026-11-20" in text
    # Without a crossing there is nothing to attribute.
    assert "【跨线】" not in review_text(continuation(priced(14.9)), draft)
    del material.extra["prior"]
    assert "与上次报告的数字对比" not in review_text(material, draft)


def test_a_rejected_author_gets_the_errors_but_not_the_critique_of_previous_assumptions(conn):
    def rejected(before):
        material = continuation(before)
        run_id = db.create_run(conn, material.code, status="running")
        db.save_material(conn, run_id, material.snapshot())
        session = research_mcp.ResearchSession(conn, run_id, material)
        memos.write(session)
        assert session._classify_result(memos.classified(session._submit({})))["status"] == "review"
        receipt = session._review({"agree": False, "critique": "倍数从 11.5 倍上调缺依据",
                                   "issues": [{"text": "现金流期间有误", "evidence": "[T.op_cash]"}]})
        assert receipt["status"] == "rejected" and session.review_rounds[-1]["critique"] == "倍数从 11.5 倍上调缺依据"
        session._resumed = True
        return json.dumps(receipt, ensure_ascii=False), session._context()["prompt"]
    for text in rejected(priced(11.5)):
        assert "现金流期间有误" in text and "11.5" not in text and "34.62" not in text
    # A previous report without numbers leaves nothing to withhold.
    for text in rejected({"valuation": {"not_priced": {"text": "亏损"}}, "checkpoints": []}):
        assert "倍数从 11.5 倍上调缺依据" in text


def test_the_agenda_carries_forecasts_but_not_the_last_stance_and_readers_compare_frozen_reports(conn):
    prior = research._prior_report(conn, "600519.SH", 999)
    assert prior is not None and "forecasts" in prior and not {"stance", "action", "verdict"} & prior.keys()
    row = conn.execute("SELECT body FROM reports WHERE id=39").fetchone()
    body = reading.report_body.load_report_body(row["body"], conn)
    seen = reading.assumption_revisions(conn, body)
    assert seen is not None and seen["report_id"] == BODY[39]["prior"]["report_id"]
    first = reading.report_body.load_report_body(conn.execute("SELECT body FROM reports WHERE id=11").fetchone()["body"], conn)
    if not first["prior"]:
        assert reading.assumption_revisions(conn, first) is None
