"""Program comparison of a continuation's assumptions with the report it follows. Numbers follow runs 372 and 341."""
import json
from copy import deepcopy

from a_share_research import reading, research, research_mcp, revisions
from a_share_research.workspace import Submission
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


def test_a_changed_multiple_price_and_forecast_are_listed_and_the_rest_named_unchanged():
    result = compare(report(checkpoints=[forecast(205, 241)]),
                     report(30.2439, 7.4, checkpoints=[forecast(207.0, 239.0)], payout_pct=55.0))
    assert result["changed"] == [
        {"item": "中性情景退出市盈率", "before": "8 倍", "after": "7.4 倍"},
        {"item": "期望回报门槛价", "before": "31.25 元", "after": "30.24 元"},
        {"item": "2026-12-31 归母净利润预测", "before": "205 至 241 亿元", "after": "207 至 239 亿元"}]
    assert "派息率" in result["unchanged"] and result["compared"] and not result["hurdle_only"]


def test_a_price_that_only_moved_with_time_is_not_reported_as_a_changed_assumption():
    result = compare(report(22.2816), report(22.4, checkpoints=[forecast(1, 2)]))
    assert result["hurdle_only"] and [c["item"] for c in result["changed"]] == ["期望回报门槛价"]


def test_a_forecast_for_a_period_disclosed_in_between_is_settled_not_revised():
    assert compare(report(checkpoints=[forecast(1, 2, period="2026-09-30")]), report(checkpoints=[forecast(3, 4)]))["changed"] == []


def test_dropping_the_price_shows_and_a_missing_record_is_never_read_as_unchanged():
    unpriced = {"valuation": {"not_priced": {"text": "亏损"}, "next_evidence": "年报"}, "checkpoints": []}
    assert compare(report(), unpriced)["changed"] == [{"item": "定价", "before": "已定价", "after": "不定价"}]
    legacy = report()
    del legacy["valuation"]["scenarios"]["中性"]["probability"]
    result = compare(legacy, report())
    assert not result["compared"] and result["changed"] == result["unchanged"] == []


def test_reviewer_reads_the_comparison_and_a_first_report_has_none(monkeypatch):
    material = deepcopy(MATERIAL)
    draft = report(neutral_pe=7.4)
    monkeypatch.setattr(research_mcp.valuation, "program_summary", lambda *_: {"hurdle_price": 30.24})
    submission = Submission("稿件", json.dumps({}), "0" * 64)

    def prompt(**kwargs):
        return research_mcp.review_prompt(material, submission, draft=draft, doubts=[], **kwargs)["prompt"]
    assert "与上次报告的假设对比" not in prompt()
    material.extra["prior"] = {"report_id": 1, "period": "2026-09-30", **revisions.terms(report())}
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
