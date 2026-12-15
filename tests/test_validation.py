"""V0 judgment validation: entry day, dedup and excess return on real TuShare rows and production report metadata."""
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from support.continuation import insert_captured_report
from a_share_research import validation

DATA = json.loads(Path(__file__).with_name("data").joinpath("validation_v0.json").read_text(encoding="utf-8"))
REPORTS = {r["id"]: r for r in DATA["reports"]}
CAL = DATA["trade_cal"]


def test_opportunity_replay_uses_frozen_joint_blockers_and_never_guesses_old_confirmations():
    # 002594, 2026-12-09 (#9). Today's independent check must not rewrite yesterday's blockers.
    item = dict(code="002594", thresholds=[70.4085178139415, 70.33506513782018], ready=False,
                confirmation="缺独立二检", period_cards=[{"stance_action": "等价格"}] * 2)
    assert validation.opportunity_reason(item, 71.56, {}) == "价格未到＋缺独立二检"
    assert validation.opportunity_reason(item, 70, {}) == "缺独立二检"
    assert validation.opportunity_reason(item, 80, {}) is None
    del item["confirmation"]
    assert validation.opportunity_reason(item, 71.56, {}) == "价格未到＋确认未记录"
    assert validation.opportunity_reason(item, 70, {}) == "未就绪原因未记录"
    item.update(confirmation="已独立二检", stance_actions=["等价格", "回避"])
    assert validation.opportunity_reason(item, 70, {}) == "立场不支持"
    item.update(ready=True, stance_actions=["等价格", "等价格"])
    assert validation.opportunity_reason(item, 70, {}) == "无逐股试算记录"
    assert validation.opportunity_reason(item, 70, {'buy_policy_status': {'allowed': False}}) == '政策停买'
    item['opening'] = {'framework': None}
    assert validation.opportunity_reason(item, 70, {}) == '开仓框架未确认'
    item['opening']['framework'] = 'A通用'
    plans = {"blocked_buys": [dict(kind="cash_buy", code="002594", reason_code="insufficient_cash")]}
    assert validation.opportunity_reason(item, 70, plans) == "现金方案不足一手"
    plans["sell_then_buy"] = [dict(buy_code="002594")]
    assert validation.opportunity_reason(item, 70, plans) == "已就绪未选"


def _completed(report_id: int) -> datetime:
    return datetime.fromisoformat(REPORTS[report_id]["created_at"])


@pytest.mark.parametrize(("intent", "blind_source"), [
    ("user_question", "active"), ("continuation", "active"), ("event_review", "active"),
    ("discovery_screen", "active"), ("blind_second_check", "active"), ("capital_followup", "active"),
    ("batch_screen", "active"), ("feedback", None), ("price", None), ("diagnostic", None),
])
def test_source_separates_intents_and_holdings_context(intent, blind_source):
    assert validation.source(intent, False) == blind_source
    assert validation.source(intent, True) == ("holdings_context" if blind_source else None)


def test_batch_source_uses_the_frozen_question_to_distinguish_deep_dives_from_seat_fills():
    assert validation.source("batch_screen", False, batch_question=True) == "batch"
    assert validation.source("batch_screen", False, batch_question=False) == "active"


def test_entry_is_first_full_session_after_completion():
    assert validation.entry_day(_completed(29), CAL) == "20261026"  # Saturday evening → Monday
    assert validation.entry_day(_completed(38), CAL) == "20261028"  # finished mid-session: that day is not full
    assert validation.entry_day(_completed(36), CAL) == "20261027"  # after the close → next session
    assert validation.entry_day(_completed(47), CAL[:9]) is None  # calendar ends before the next session


def test_first_report_per_source_code_and_month_is_kept():
    reports = [{"id": i, "code": REPORTS[i]["code"], "source": "active",
                "completed": _completed(i)} for i in (38, 34, 35, 36)]
    assert [r["id"] for r in validation.first_per_month(reports)] == [34, 36]


def test_excess_matches_tushare_back_adjusted_bars():
    stock = {d: DATA["daily"][d] * DATA["adj_factor"][d] for d in DATA["daily"]}
    result = validation.excess(stock, DATA["benchmark"], "20261026", "20261030")
    assert result is not None
    hfq = DATA["pro_bar_hfq"]
    independent = hfq["20261030"] / hfq["20261026"] - 1 - (DATA["benchmark"]["20261030"] / DATA["benchmark"]["20261026"] - 1)
    assert result["excess"] == pytest.approx(independent, abs=1e-3)  # pro_bar rounds hfq closes to 2 decimals
    assert result["excess"] < validation.LEFT_TAIL / 2


def test_suspended_stock_keeps_last_close_and_missing_entry_is_unscored():
    stock = {d: DATA["daily"][d] * DATA["adj_factor"][d] for d in ("20261026", "20261027")}
    # Unconfirmed missing close must never silently carry forward the prior bar.
    assert validation.value_on(stock, "20261030") is None
    assert validation.excess(stock, DATA["benchmark"], "20261026", "20261030") is None
    # Only a confirmed full-day suspension carries forward the latest valid close on or after entry.
    carried = validation.excess(stock, DATA["benchmark"], "20261026", "20261030", code="601877", halted_on=lambda day: {"601877"})
    assert carried is not None
    assert carried["stock"] == pytest.approx(stock["20261027"] / stock["20261026"] - 1)
    # Missing entry day is never substituted even when both entry and exit are confirmed full-day halts.
    assert validation.excess(stock, DATA["benchmark"], "20261028", "20261030", code="601877", halted_on=lambda day: {"601877"}) is None
    # Pre-entry closes must never carry across entry when stock_start is supplied.
    assert validation.excess({"20261026": stock["20261026"]}, DATA["benchmark"], "20261028", "20261030",
                             stock_start=stock["20261026"], code="601877", halted_on=lambda day: {"601877"}) is None
    # An invalid (non-positive / NaN) close on the target day never falls back to a prior close.
    assert validation.value_on(stock | {"20261030": 0.0}, "20261030", suspended=True) is None
    assert validation.value_on(stock | {"20261030": float("nan")}, "20261030", suspended=True) is None


@pytest.fixture
def scoring_market(monkeypatch):
    """Captured first two closes, with a gap on the benchmark's last day."""
    frames = {
        "index_daily": pd.DataFrame(DATA["benchmark"].items(), columns=["trade_date", "close"]),
        "daily": pd.DataFrame([(d, DATA["daily"][d]) for d in ("20261026", "20261027")], columns=["trade_date", "close"]),
        "adj_factor": pd.DataFrame(DATA["adj_factor"].items(), columns=["trade_date", "adj_factor"]),
        "daily_basic": pd.DataFrame({"total_mv": [5000000.0]}),
        "suspend_d": pd.DataFrame([dict(ts_code="601877.SH", trade_date="20261030", suspend_type="S", suspend_timing=None)]),
    }
    calls = []

    def query(pro, api, **params):
        if api == "suspend_d":
            calls.append(params)
        return frames[api]

    monkeypatch.setattr(validation.market, "trade_days", lambda *args: [d for d in CAL if d <= "20261030"])
    monkeypatch.setattr(validation.market, "retrying_query", query)
    reports = [dict(code=code, completed=_completed(29), source="active") for code in ("601877.SH", "600900.SH")]
    return frames, calls, reports


@pytest.mark.parametrize(("day", "kind", "timing", "expected"), [
    ("20261030", "S", None, True),
    ("20261030", "S", "", True),
    ("20261030", "S", "13:00-13:30", False),
    ("20261030", "R", None, False),
    ("20261029", "S", None, False),
    (None, "S", None, False),
    (None, None, None, False),
])
def test_score_only_carries_confirmed_full_day_halts(scoring_market, day, kind, timing, expected):
    frames, calls, reports = scoring_market
    frames["suspend_d"] = pd.DataFrame([dict(ts_code="601877.SH", trade_date=day, suspend_type=kind,
                                             suspend_timing=timing)] if kind else [])
    first, other = validation.score(None, reports, datetime(2026, 10, 30).date())
    assert calls == [{"trade_date": "20261030", "suspend_type": "S"}]
    assert other["returns"] == {}
    if expected:
        adjusted = {d: DATA["daily"][d] * DATA["adj_factor"][d] for d in ("20261026", "20261027")}
        assert first["returns"]["latest"]["date"] == "20261030"
        assert first["returns"]["latest"]["stock"] == pytest.approx(adjusted["20261027"] / adjusted["20261026"] - 1)
    else:
        assert first["returns"] == {}


@pytest.mark.parametrize("bars", ["complete", "missing_entry", "empty"])
def test_score_skips_halt_lookup_without_a_usable_gap(scoring_market, bars):
    frames, calls, reports = scoring_market
    daily = pd.DataFrame(DATA["daily"].items(), columns=["trade_date", "close"])
    frames["daily"] = {"complete": daily, "missing_entry": daily[daily.trade_date != "20261026"],
                       "empty": pd.DataFrame()}[bars]
    rows = validation.score(None, reports, datetime(2026, 10, 30).date())
    assert not calls
    assert all(("latest" in row["returns"]) == (bars == "complete") for row in rows)


@pytest.mark.parametrize("api,field", [("daily", "close"), ("adj_factor", "adj_factor"), ("index_daily", "close")])
def test_invalid_scoring_prices_are_not_halts(scoring_market, api, field):
    frames, _, reports = scoring_market
    frames[api][field] = 0.0
    with pytest.raises(validation.market.ScreenError, match="无效"):
        validation.score(None, reports, datetime(2026, 10, 30).date())


def test_overflowing_adjusted_price_is_invalid(scoring_market):
    frames, _, reports = scoring_market
    frames["daily"]["close"] = 1e308
    frames["adj_factor"]["adj_factor"] = 1e10
    with pytest.raises(validation.market.ScreenError, match="收盘价或复权因子无效"):
        validation.score(None, reports, datetime(2026, 10, 30).date())


def test_score_opportunities_applies_same_full_day_halt_gate(monkeypatch, scoring_market):
    frames, _, _ = scoring_market
    sample = dict(id=9, code="601877.SH", name="正泰电器", close_day="2026-10-24",
                  completed=_completed(29), source="未建议开仓", reason="已就绪未选",
                  close=25.0, thresholds=[24.0], confirmation="已独立二检")
    monkeypatch.setattr(validation, "opportunity_samples", lambda db_path: ([dict(sample)], []))
    frames["suspend_d"]["suspend_timing"] = "13:00-13:30"
    short = validation.score_opportunities(None, "unused.db", datetime(2026, 10, 30).date())
    assert short["rows"][0]["returns"] == {} and short["summary"] == []
    frames["suspend_d"]["suspend_timing"] = None
    full = validation.score_opportunities(None, "unused.db", datetime(2026, 10, 30).date())
    assert "latest" in full["rows"][0]["returns"] and full["summary"][0]["n"] == 1


def test_horizons_only_when_matured():
    days = validation.horizon_dates(CAL, "20261026", "20261030")
    assert days == {"latest": "20261030"}
    assert validation.horizon_dates(CAL, "20261030", "20261030") == {}


def test_summary_counts_beat_and_left_tail_per_group():
    rows = [{"source": "batch", "verdict": "需要谨慎", "returns": {"latest": {"excess": e}}} for e in (-0.35, 0.02, 0.10)]
    (group,) = validation.summarize(rows, "verdict")
    assert group["n"] == 3 and group["beat"] == pytest.approx(2 / 3) and group["left_tail"] == pytest.approx(1 / 3)
    assert group["median"] == pytest.approx(0.02)


# ---------- V1: checkpoint forecasts ----------

from a_share_research import forecasts  # noqa: E402
from a_share_research.checking import check  # noqa: E402
from tests.support.reports import MATERIAL, report  # noqa: E402

TABLE = DATA["forecast_table"]  # T.* rows of production report 49 (东方电缆, through 2026-09-30)


def _forecast(**changes):
    return {"metric": "T.revenue", "period": "2026-12-31", "low": 130, "high": 150, "confidence": 75} | changes


def test_next_period_rolls_quarters_and_years():
    assert forecasts.next_period("2026-09-30") == "2026-12-31"
    assert forecasts.next_period("2026-12-31") == "2027-03-31"
    assert forecasts.base_period(TABLE) == "2026-09-30"


def test_forecast_structure_problems():
    assert forecasts.problems(_forecast(), TABLE) == []
    assert len(forecasts.problems(_forecast(period="2026-09-30"), TABLE)) == 1  # must be the next period
    assert len(forecasts.problems(_forecast(metric="M.close"), TABLE)) == 1  # market rows cannot be scored
    assert len(forecasts.problems(_forecast(low=160), TABLE)) == 1
    assert len(forecasts.problems(_forecast(high=True), TABLE)) == 1
    assert len(forecasts.problems(_forecast(confidence=70), TABLE)) == 1
    assert forecasts.problems("130-150", TABLE) == ["forecast 必须是对象"]


def test_check_requires_forecasts_and_validates_them():
    assert check(report(), MATERIAL) == []
    plain = report()
    del plain["checkpoints"][0]["forecast"]
    assert [p["where"] for p in check(plain, MATERIAL)] == ["checkpoints"]
    wrong = report()
    wrong["checkpoints"][0]["forecast"]["period"] = "2025-12-31"
    assert [p["where"] for p in check(wrong, MATERIAL)] == ["checkpoints[0]"]
    two = report()
    two["checkpoints"].append({"text": "下一期营业总收入是否继续低于1720.54亿元。", "cites": [{"ref": "T.revenue", "period": "2025-12-31"}]})
    assert [p["problem"] for p in check(two, MATERIAL)] == ["至少 2 条检查点须带 forecast（当前 1 条）"]


def test_score_on_real_disclosed_quarter():
    rows = {r["id"]: r for r in TABLE}
    # As if written on the half-year report: forecast the Q3 cumulative figures that were later disclosed.
    revenue = forecasts.score(_forecast(period="2026-09-30", low=95, high=105), "2026-06-30", rows["T.revenue"],
                              rows["T.revenue"])
    assert revenue["status"] == "scored" and revenue["hit"] is True
    # Naive: 2025-09-30 × (2026-06-30 / 2025-06-30)
    v = {p: float(x) for p, x in rows["T.revenue"]["exact_values"].items()}
    assert revenue["baseline"] == pytest.approx(v["2025-09-30"] * v["2026-06-30"] / v["2025-06-30"])
    assert revenue["beat_baseline"] == (abs(100 - v["2026-09-30"]) < abs(revenue["baseline"] - v["2026-09-30"]))
    margin = forecasts.score(_forecast(metric="T.gross_margin", period="2026-09-30", low=0, high=1), "2026-06-30",
                             rows["T.gross_margin"], rows["T.gross_margin"])
    assert margin["hit"] is False and margin["baseline"] == pytest.approx(float(rows["T.gross_margin"]["exact_values"]["2026-06-30"]))
    assert forecasts.score(_forecast(), "2026-09-30", rows["T.revenue"], rows["T.revenue"]) == {"status": "pending"}


def test_naive_baseline_stays_on_the_table_the_report_was_written_on():
    rows = {r["id"]: r for r in TABLE}
    later = rows["T.revenue"]
    # The report was written before the half-year figure was restated: its frozen copy carries the old value.
    written = later | {"exact_values": later["exact_values"] | {"2026-06-30": str(float(later["exact_values"]["2026-06-30"]) * 0.9)}}
    v = {p: float(x) for p, x in written["exact_values"].items()}
    result = forecasts.score(_forecast(period="2026-09-30", low=95, high=105), "2026-06-30", later, written)
    assert result["baseline"] == pytest.approx(v["2025-09-30"] * v["2026-06-30"] / v["2025-06-30"])
    assert result["restated"] is True
    assert forecasts.score(_forecast(period="2026-09-30", low=95, high=105), "2026-06-30", later, later)["restated"] is False


def test_forecast_summary_reports_calibration_and_baseline_share():
    scored = [{"code": c, "first": True, "forecast": {"confidence": 75, "period": "2026-12-31"},
               "result": {"status": "scored", "hit": h, "beat_baseline": b, "restated": False}}
              for c, h, b in (("A", True, True), ("A", False, None), ("B", True, False))] + [
             {"code": "C", "first": True, "forecast": {"confidence": 90, "period": "2026-12-31"}, "result": {"status": "pending"}},
             {"code": "B", "first": False, "forecast": {"confidence": 90, "period": "2026-12-31"},
              "result": {"status": "scored", "hit": False, "beat_baseline": False}}]
    s = validation.summarize_forecasts(scored)
    assert s["scored"] == 3 and s["pending"] == 1 and s["updates"] == 1
    assert s["companies"] == 3 and s["periods"] == 1
    assert s["by_confidence"] == {75: {"n": 3, "hit": pytest.approx(2 / 3)}}
    assert s["beat_baseline"] == 0.5 and s["compared"] == 2


def test_first_forecast_per_company_metric_and_period():
    def item(report, created, metric="T.revenue", period="2026-12-31", code="300750.SZ"):
        return {"report": report, "created": created, "index": 0, "code": code,
                "forecast": {"metric": metric, "period": period}}
    items = validation.mark_first([item(9, "2026-11-20"), item(3, "2026-11-01"), item(5, "2026-11-05", metric="T.op_cash"),
                                   item(7, "2026-11-10", period="2027-03-31"), item(8, "2026-11-12", code="600900.SH")])
    assert {i["report"]: i["first"] for i in items} == {3: True, 9: False, 5: True, 7: True, 8: True}


def test_report_item_shows_forecast_with_row_label_and_unit():
    from support.templates import ENV
    rows = {r["id"]: r for r in TABLE}
    entry = {"text": "观察第四季度收入。", "cites": [], "forecast": _forecast()}
    html = str(ENV.get_template("_macros.html").module.item(entry, 0, rows, {}, "checkpoints", ""))
    assert "预测 · 营业总收入" in html and "130–150</span>亿元，把握 75%" in html
    del entry["forecast"]
    assert "预测" not in str(ENV.get_template("_macros.html").module.item(entry, 0, rows, {}, "checkpoints", ""))


# ---------- V2: single-stock relative call removed from write path; historical display kept ----------

def test_output_schema_does_not_contain_relative():
    from a_share_research.prompts import output_schema
    schema = output_schema(MATERIAL)
    assert '"relative"' not in schema
    feedback = MATERIAL.__class__(**{**MATERIAL.__dict__, "extra": {"feedback": {"location": "risks[0]", "text": "x"}}})
    assert '"relative"' not in output_schema(feedback)


def test_repair_patch_rejects_relative_call():
    from a_share_research.research_mcp import VALIDATORS
    from jsonschema import ValidationError

    with pytest.raises(ValidationError, match="relative") as rejected:
        VALIDATORS["submit_patch"].validate({"patch": {"relative": {"call": "跑赢", "confidence": 55}}})
    assert rejected.value.json_path == "$.patch"


def test_report_header_shows_relative_call():
    from support.templates import ENV
    template = (Path(__file__).resolve().parents[1] / "a_share_research/templates/report.html").read_text()
    line = next(line_text for line_text in template.splitlines() if 'class="relative-call"' in line_text)
    html = ENV.from_string(line).render(body={"relative": {"call": "跑输", "confidence": 65}})
    assert "6 个月相对判断：跑输中证800全收益，把握 65%" in html
    assert "记分" not in html  # single relative calls are no longer scored
    assert ENV.from_string(line).render(body={}).strip() == ""


def test_passed_report_saves_checkpoints_and_strips_extra_relative():
    from a_share_research.drafts import published
    draft = report(relative={"call": "跑输", "confidence": 60})
    assert check(draft, MATERIAL) == []
    saved = published(draft)
    assert "relative" not in saved and saved["checkpoints"][0]["forecast"]
    legacy = report()
    del legacy["checkpoints"]
    assert "checkpoints" not in published(legacy)



@pytest.mark.parametrize("today,ended", [("2026-12-31", False), ("2027-01-01", True)])
def test_forecast_period_must_end_before_fetch(today, ended):
    # Every production forecast targets 2026-12-31 (reports 70-78); none can be disclosed before 2027.
    assert validation.period_ended("2026-12-31", datetime.fromisoformat(today).date()) is ended


def test_forecast_missing_disclosed_period_is_not_pending():
    # Real corrected row from the saved evaluation, not a new forecast outcome.
    from support.valuation import STORED
    row = next(r for r in STORED[1]['table'] if r['id'] == 'T.net_profit')
    f = _forecast(metric='T.net_profit', period='2025-03-31')
    result = forecasts.score(f, '2024-12-31', row, row)
    assert result['status'] == 'unavailable' and '更正' in result['reason']
    # Remove only explanatory metadata: later saved periods still prove this is not pending.
    without_reason = {k: v for k, v in row.items() if k != 'unavailable'}
    assert forecasts.score(f, '2024-12-31', without_reason, row)['status'] == 'unavailable'
    summary = validation.summarize_forecasts([{'first': True, 'code': '000858', 'forecast': f, 'result': result}])
    assert summary['pending'] == 0 and summary['unavailable'] == 1 and summary['compared'] == 0
    # Unknown future values remain pending; a missing baseline must not hide a known actual.
    assert forecasts.score(_forecast(), '2026-09-30', row, row)['status'] == 'pending'
    known = forecasts.score(_forecast(metric='T.net_profit', period='2026-09-30'), '2026-06-30', row, {})
    assert known['status'] == 'scored' and known['baseline'] is None


# ---------- V4 stance scoring ----------

LOWS = {bar["trade_date"]: bar["low"] for bar in
        json.loads(Path(__file__).with_name("data").joinpath("600900-61d.json").read_text())["stock"]}


def test_price_wait_hits_on_first_touching_low_and_misses_only_after_expiry():
    # 600900 captured unadjusted lows: the window minimum is 27.51 on 2026-08-07.
    assert validation.price_wait(LOWS, 27.55, "20260720", "2027-01-20", "20261020") == {"status": "hit", "date": "20260807"}
    assert validation.price_wait(LOWS, 27.51, "20260720", "2027-01-20", "20261020")["date"] == "20260807"
    # Touching after the validity window does not count; an open window is pending, a closed one missed.
    assert validation.price_wait(LOWS, 27.55, "20260720", "2026-08-06", "20261020") == {"status": "missed"}
    assert validation.price_wait(LOWS, 27.50, "20260720", "2027-01-20", "20261020") == {"status": "pending"}
    assert validation.price_wait(LOWS, 27.50, "20260720", "2026-10-20", "20261020") == {"status": "missed"}
    # Entry-day low counts; lows before entry never do.
    assert validation.price_wait(LOWS, 27.55, "20260808", "2027-01-20", "20261020")["status"] == "pending"


@pytest.mark.parametrize(("source", "contract"), [("holdings_context", 12), ("active", 11)])
def test_price_wait_cutoff_is_independent_per_mode_and_contract(monkeypatch, source, contract):
    import pandas as pd

    def daily(pro, api, *, ts_code, start_date, end_date, fields):
        assert (api, ts_code, fields) == ("daily", "600900.SH", "trade_date,low")
        return pd.DataFrame([(day, low) for day, low in LOWS.items() if start_date <= day <= end_date],
                            columns=["trade_date", "low"])

    monkeypatch.setattr(validation.market, "retrying_query", daily)
    # Replay the same price wait with observations ending either side of its first touch.
    today = datetime(2026, 8, 7).date()
    blind = {"code": "600900.SH", "source": "active", "contract": 12, "stance": "等价格",
             "stance_calc": {"price": 27.55, "valid_until": "2027-01-20"}, "entry": "20260720",
             "returns": {"latest": {"date": "20260806"}}}
    other = blind | {"source": source, "contract": contract, "returns": {"latest": {"date": "20260807"}}}
    baseline, = validation.score_stances(None, [dict(blind)], today)
    pending, hit = validation.score_stances(None, [blind, other], today)
    assert pending["stance_outcome"] == baseline["stance_outcome"] == {"status": "pending"}
    assert hit["stance_outcome"] == {"status": "hit", "date": "20260807"}


@pytest.mark.parametrize("lows", [[], [0], [float("nan")]])
def test_expired_wait_requires_valid_lows(monkeypatch, lows):
    import pandas as pd

    bars = pd.DataFrame({"trade_date": ["20260807"] * len(lows), "low": lows})
    monkeypatch.setattr(validation.market, "retrying_query", lambda *a, **kw: bars)
    row = dict(code="600900.SH", source="active", stance="等价格", entry="20260807",
               stance_calc=dict(price=27.55, valid_until="2026-08-07"), returns={"latest": {"date": "20260807"}})
    with pytest.raises(validation.market.ScreenError, match="最低价"):
        validation.score_stances(None, [row], datetime(2026, 8, 7).date())


@pytest.mark.parametrize("full_halt", [True, False])
def test_price_wait_miss_needs_coverage_through_expiry(monkeypatch, full_halt):
    import pandas as pd

    def query(pro, api, **params):
        if api == "daily":
            return pd.DataFrame([{"trade_date": "20260806", "low": 28}])
        assert api == "suspend_d"
        return pd.DataFrame([dict(ts_code="600900.SH", trade_date="20260807", suspend_type="S",
                                  suspend_timing=None if full_halt else "13:00-13:30")])

    monkeypatch.setattr(validation.market, "trade_days", lambda *args: ["20260806", "20260807"])
    monkeypatch.setattr(validation.market, "retrying_query", query)
    row = dict(code="600900.SH", source="active", stance="等价格", entry="20260806",
               stance_calc=dict(price=27.55, valid_until="2026-08-07"), returns={"latest": {"date": "20260807"}})
    if full_halt:
        scored, = validation.score_stances(None, [row], datetime(2026, 8, 7).date())
        assert scored["stance_outcome"] == {"status": "missed"}
    else:
        with pytest.raises(validation.market.ScreenError, match="最低价"):
            validation.score_stances(None, [row], datetime(2026, 8, 7).date())


def test_evidence_wait_reads_disclosed_table_text():
    row = next(r for r in DATA["forecast_table"] if r["id"] == "T.revenue")  # 2026-09-30 = '101.00'
    trigger = {"metric": "T.revenue", "period": "2026-09-30", "op": ">=", "value": 100}
    today = datetime(2026, 11, 4).date()
    assert validation.evidence_wait(trigger, row, today) == {"status": "met", "actual": "101.00"}
    assert validation.evidence_wait(trigger | {"value": 101.01}, row, today)["status"] == "not_met"
    assert validation.evidence_wait(trigger | {"op": "<="}, row, today)["status"] == "not_met"
    assert validation.evidence_wait(trigger | {"period": "2026-12-31"}, row, today) == {"status": "pending"}
    assert validation.evidence_wait(trigger, {"values": {}}, today)["status"] == "pending"


def test_stance_summary_groups_outcomes_with_latest_excess():
    rows = [{"stance": "等价格", "stance_outcome": {"status": "missed"}, "returns": {"latest": {"excess": 0.08}}},
            {"stance": "等价格", "stance_outcome": {"status": "missed"}, "returns": {"latest": {"excess": -0.02}}},
            {"stance": "等价格", "stance_outcome": {"status": "hit", "date": "20261101"}, "returns": {}},
            {"stance": "现在分批", "returns": {"latest": {"excess": 0.01}}}]
    summary = validation.summarize_stances(rows)
    assert summary["等价格·missed"] == {"n": 2, "scored": 2, "mean_excess": pytest.approx(0.03)}
    assert summary["等价格·hit"] == {"n": 1, "scored": 0, "mean_excess": None}
    assert summary["现在分批"]["mean_excess"] == pytest.approx(0.01)


def test_frozen_add_checkpoint_and_legacy_wait_share_disclosure_scoring():
    table = {r['id']: r for r in DATA['forecast_table']}
    trigger = {'metric': 'T.revenue', 'period': '2026-09-30', 'op': '>=', 'value': 100}
    today = datetime(2026, 11, 4).date()
    for action, field in [('现在分批', 'add_trigger'), ('等证据', 'trigger')]:
        row = {'stance': action, 'stance_calc': {field: trigger}, 'trigger': trigger | {'value': 101.01}}
        assert validation.checkpoint_outcome(row, table, today) == {'status': 'met', 'actual': '101.00'}
        row['stance_calc'][field] = trigger | {'value': 101.01}
        assert validation.checkpoint_outcome(row, table, today)['status'] == 'not_met'
        row['stance_calc'][field] = trigger | {'period': '2026-12-31'}
        assert validation.checkpoint_outcome(row, table, today)['status'] == 'pending'
    assert validation.checkpoint_outcome({'stance': '现在分批'}, table, today) == {}


def test_load_legacy_wait_and_new_frozen_add_without_migration():
    from a_share_research import db
    captured = json.loads(Path(__file__).with_name('data').joinpath('legacy-stance-20261104.json').read_text())
    with db.migrate_database() as conn:
        run = db.create_run(conn, captured['code'], status='done')
        insert_captured_report(conn, run, captured['code'], captured['name'], captured['body']['document']['period'],
                       True, captured['verdict'], captured['body'])
        loaded = validation.load_reports(str(db.DATA / 'app.db'))
        assert loaded[0]['stance'] == '等证据'
        assert loaded[0]['trigger'] == captured['body']['stance_calc']['trigger']
        assert loaded[0]['add_trigger'] is None
        body = captured['body']
        # Contract migration of the same captured threshold, not a new financial observation.
        body['stance'] = {k: v for k, v in body['stance'].items() if k != 'trigger'} | {
            'action': '现在分批', 'add_trigger': loaded[0]['trigger']}
        body['stance_calc'] = {'action': '现在分批', 'add_trigger': loaded[0]['trigger']}
        conn.execute('UPDATE reports SET body=? WHERE run_id=?', (json.dumps(body), run))
        loaded = validation.load_reports(str(db.DATA / 'app.db'))
        assert loaded[0]['stance'] == '现在分批' and loaded[0]['add_trigger'] == body['stance_calc']['add_trigger']


def test_future_checkpoint_is_pending_without_fetching_financials():
    captured = json.loads(Path(__file__).with_name('data').joinpath('legacy-stance-20261104.json').read_text())
    for action, field in [('等证据', 'trigger'), ('现在分批', 'add_trigger')]:
        row = {'stance': action, 'stance_calc': {field: captured['body']['stance']['trigger']},
               'trigger': captured['body']['stance']['trigger'], 'returns': {}, 'code': captured['code']}
        assert validation.score_stances(None, [row], datetime(2026, 11, 4).date())[0]['stance_outcome'] == {'status': 'pending'}


def test_stance_dedup_ignores_earlier_same_month_unrecorded_report(tmp_path, monkeypatch):
    import sys
    from a_share_research import db
    captured = json.loads(Path(__file__).with_name('data').joinpath('legacy-stance-20261104.json').read_text())
    recorded_body = captured['body']
    unrecorded_body = {k: v for k, v in recorded_body.items() if k not in ('stance', 'stance_calc')}
    request = json.dumps({'question': '现金流变化', 'feedback': None})
    path = tmp_path / 'stance-dedup.db'
    with db.migrate_database(path) as conn:
        for report_id, created, body in (
            (1, '2026-11-01T10:00:00+08:00', unrecorded_body),
            (2, '2026-11-05T10:00:00+08:00', recorded_body),
        ):
            run_id = db.create_run(conn, captured['code'], status='done')
            conn.execute('UPDATE runs SET created_at=?, request=? WHERE id=?', (created, request, run_id))
            insert_captured_report(conn, run_id, captured['code'], captured['name'],
                           recorded_body['document']['period'], True, captured['verdict'], body)
            conn.execute('UPDATE reports SET id=?, created_at=? WHERE run_id=?', (report_id, created, run_id))
        conn.commit()
    assert [r['id'] for r in validation.load_reports(str(path))] == [1]

    monkeypatch.setattr(validation.market, 'client', lambda: None)
    monkeypatch.setattr(validation, 'score', lambda pro, rows, today: [
        row | {'entry': '20261106', 'mv': 500.0, 'size': '中', 'returns': {'latest': {'excess': 0.02}}}
        for row in rows
    ])
    v0_out = tmp_path / 'v0.json'
    monkeypatch.setattr(sys, 'argv', ['validation', '--database', str(path), '--json', str(v0_out)])
    with patch.object(validation, '_load_eligible_reports', wraps=validation._load_eligible_reports) as load:
        validation.main()
    load.assert_called_once_with(str(path), None)
    v0_data = json.loads(v0_out.read_text())
    assert [r['id'] for r in v0_data['rows']] == [1]
    assert [r['id'] for r in v0_data['stance_rows']] == [2]
    assert v0_data['summary']['stance'][0]['stance'] == '等证据'

    stance_out = tmp_path / 'stances.json'
    monkeypatch.setattr(validation, 'score_stances', lambda pro, rows, today: [
        row | {'stance_outcome': {'status': 'pending'}} for row in rows
    ])
    monkeypatch.setattr(sys, 'argv', ['validation', '--database', str(path), '--stances', '--json', str(stance_out)])
    validation.main()
    stance_data = json.loads(stance_out.read_text())
    assert [r['id'] for r in stance_data['rows']] == [2]
    assert '等证据·pending' in stance_data['summary']


@pytest.mark.parametrize("api", ["daily", "adj_factor", "index_daily", "daily_basic"])
def test_scoring_market_joins_reject_duplicates(scoring_market, api):
    frames, _, reports = scoring_market
    frames[api] = pd.concat([frames[api], frames[api].head(1)])
    with pytest.raises(validation.market.ScreenError, match="重复"):
        validation.score(None, reports, datetime(2026, 10, 30).date())


@pytest.mark.parametrize("days", [[], ["20261026", "20990101"]])
def test_missing_factor_cannot_be_replaced_by_another_date(scoring_market, days):
    frames, _, reports = scoring_market
    frames["adj_factor"] = pd.DataFrame({"trade_date": days, "adj_factor": [1.0] * len(days)})
    with pytest.raises(validation.market.ScreenError, match="收盘价或复权因子无效"):
        validation.score(None, reports, datetime(2026, 10, 30).date())


def test_repeated_calendar_date_cannot_shift_horizons(monkeypatch):
    frame = pd.DataFrame({"cal_date": ["20261026", "20261026", "20261027"]})
    monkeypatch.setattr(validation.market, "retrying_query", lambda *a, **kw: frame)
    with pytest.raises(validation.market.ScreenError, match="重复交易日"):
        validation.market.trade_days(None, "20261026", "20261027")


def test_frozen_opportunity_reason_and_corruption_rejects_call_fallback(tmp_path):
    from decimal import Decimal
    from a_share_research import api_keys, capital_material, capital_recommendations as cap_rec, db, gate
    from a_share_research.policy import registry
    from support.policy import scoped_parameters as risk_policy

    # All ready trial reasons + watch reasons match frozen structured evidence.
    watch = cap_rec.CandidateEvidence(
        code='002594', name='比亚迪', ready=False, thresholds=[70.40, 70.33],
        stance_actions=['等价格', '等价格'], confirmation='缺独立二检', trial='not_ready',
    )
    assert validation.frozen_opportunity_reason(watch, 71.56) == '价格未到＋缺独立二检'
    assert validation.frozen_opportunity_reason(watch, 80.0) is None
    for trial, blocker, expected in (
        ('executable', None, '已就绪未选'),
        ('policy_halted', 'drawdown_halt', '政策停买'),
        ('framework_unconfirmed', None, '开仓框架未确认'),
        ('blocked', 'insufficient_cash', '现金方案不足一手'),
        ('blocked', 'single_position_risk', '试算受限：single_position_risk'),
        ('not_evaluated', None, '无逐股试算记录'),
    ):
        ev = cap_rec.CandidateEvidence(
            code='601899', name='紫金矿业', ready=True, thresholds=[26.0, 26.5],
            stance_actions=['等价格', '等价格'], confirmation='已独立二检', trial=trial, blocker_code=blocker,
        )
        assert validation.frozen_opportunity_reason(ev, 24.0) == expected

    # Corrupted snapshot.candidate_evidence must raise ValueError and NEVER fall back to calls.
    db_path = tmp_path / 'opp.db'
    with db.migrate_database(db_path) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner', role='owner'))
        params = risk_policy(max_position_risk_pct=9, max_portfolio_risk_pct=20) | dict(
            drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='opp-policy', reason='test')
        ev = cap_rec.CandidateEvidence(
            code='002594', name='比亚迪', ready=True, thresholds=[75.0, 74.5], stance_actions=['等价格', '等价格'],
            confirmation='已独立二检', trial='executable',
        )
        snap = cap_rec.Snapshot(
            as_of=datetime.fromisoformat('2026-12-15T15:00:00+08:00'), account_scope='real',
            cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
            candidate_closes={'002594': Decimal('71.56')}, ready_codes=('002594',), addable_codes=(),
            pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'), identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []}, candidate_evidence=(ev,),
        )
        keep = dict(decision='keep', holdings={}, changes=[], keep_reason='等待')
        saved = cap_rec.save(conn, request_id='opp-valid', created_by=owner.key_id, snapshot=snap,
                             proposal=keep, ruling=capital_material.rule(snap, params, []),
                             candidate_codes=snap.candidate_closes, close_day='2026-12-15')
        # Even if a valid-looking calls JSON exists, corrupted candidate_evidence fails loudly.
        fake_calls = json.dumps([{'messages': [{}, {'content': json.dumps({
            'close_day': '2026-12-15',
            'candidates': [{'code': '002594', 'name': '比亚迪', 'ready': True, 'thresholds': [75.0, 74.5],
                            'confirmation': '已独立二检', 'stance_actions': ['等价格', '等价格']}],
            'comparisons': {'cash_buys': [{'code': '002594'}]},
        })}]}])
        conn.execute("""INSERT INTO capital_decision_tasks
            (request_id, scope, close_day, created_by, created_at, status, recommendation_id, calls)
            VALUES ('opp-valid', 'real', '2026-12-15', ?, ?, 'done', ?, ?)""",
            (owner.key_id, db.now(), saved['id'], fake_calls))

        # First verify healthy replay with calls present/absent.
        samples, missing = validation.opportunity_samples(str(db_path))
        assert missing == [] and len(samples) == 1 and samples[0]['reason'] == '已就绪未选'

        # Single-card '已独立二检' even with matching content_hash -> rejected loudly, never falls back to calls!
        conn.execute("DROP TRIGGER capital_recommendations_no_update")
        one_card_snap = dict(saved['snapshot']) | {'candidate_evidence': [dict(
            code='002594', name='比亚迪', ready=True, thresholds=[75.0], stance_actions=['等价格'],
            confirmation='已独立二检', trial='executable', blocker_code=None,
        )]}
        one_card_hash = gate.digest(dict(snapshot=one_card_snap, proposal=saved['proposal'], ruling=saved['ruling']))
        conn.execute("UPDATE capital_recommendations SET snapshot=?, content_hash=? WHERE id=?",
                     (gate.canonical(one_card_snap), one_card_hash, saved['id']))
        conn.commit()
        with pytest.raises(ValueError, match='已独立二检'):
            validation.opportunity_samples(str(db_path))

        # Now corrupt candidate_evidence in-place (preserving valid content_hash): must raise, never fall back!
        bad_snap = dict(saved['snapshot']) | {'candidate_evidence': None}
        bad_hash = gate.digest(dict(snapshot=bad_snap, proposal=saved['proposal'], ruling=saved['ruling']))
        conn.execute("UPDATE capital_recommendations SET snapshot=?, content_hash=? WHERE id=?",
                     (gate.canonical(bad_snap), bad_hash, saved['id']))
    with pytest.raises(ValueError, match='冻结候选证据无效'):
        validation.opportunity_samples(str(db_path))
