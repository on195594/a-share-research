"""Program comparison of a continuation's assumptions with the report it follows. Numbers follow runs 372 and 341."""
import json
from copy import deepcopy

from a_share_research import reading, research, research_mcp, revisions
from a_share_research.workspace import Submission, evidence_files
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


def test_reviewer_reads_the_comparison_and_a_first_report_has_none(monkeypatch):
    material = deepcopy(MATERIAL)
    draft = report(neutral_pe=7.4)
    monkeypatch.setattr(research_mcp.valuation, "program_summary", lambda *_: {"hurdle_price": 30.24})
    submission = Submission("稿件", json.dumps({}), "0" * 64)

    def prompt(**kwargs):
        return research_mcp.review_prompt(material, submission, draft=draft, doubts=[], **kwargs)["prompt"]
    assert "与上次报告的数字对比" not in prompt()
    material.extra["prior"] = {"report_id": 1, "period": "2026-09-30", **revisions.terms(report())}
    material.extra["context"] = [{"report_id": 2, "request": {"question": "旧提问"},
                                  "claims_to_recheck": {"memo": "旧稿"}, "checkpoints": ["核实回款"]}]
    files = evidence_files(material)
    assert json.loads(files["prior.json"]) == {"report_id": 1, "period": "2026-09-30"}
    assert "旧稿" not in files["company.md"] and "旧提问" not in files["company.md"]
    assert "核实回款" in files["company.md"]
    for text in (prompt(), prompt(previous=[])):
        assert "中性情景退出市盈率：8 倍 → 7.4 倍" in text and "期望回报门槛价：31.25 元 → 30.24 元" in text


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
