"""Multiples and payouts on the basis the scenarios use: deducted profit as first disclosed, dividends still to come."""
import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from a_share_research import material, research, sources, valuation
from a_share_research.workspace import evidence_files
from support.reports import MATERIAL
from support.templates import render as render_template
from support.valuation import BODY, RECORD, assumptions

CODE = "600519"


def deducted(*rows):
    return pd.DataFrame([{"ts_code": "600519.SH", "ann_date": a, "end_date": e, "update_flag": "1", "profit_dedt": p}
                         for a, e, p in rows])


BASE = [("2024-04-20", "2023-12-31", 80e8), ("2024-04-20", "2024-03-31", 20e8), ("2025-04-20", "2024-12-31", 100e8),
        ("2025-04-20", "2025-03-31", 30e8)]


def history(days=600, start="2025-04-21", cap=2000e4):
    return pd.DataFrame({"ts_code": "600519.SH", "trade_date": pd.bdate_range(start, periods=days).strftime("%Y-%m-%d"),
                         "pe_ttm": 1.0, "total_mv": cap})


def totals(rows, **columns):
    known = material.deducted_ttm(deducted(*rows).assign(**columns))
    return {day.date().isoformat(): None if pd.isna(v) else round(v / 1e8, 2) for day, v in zip(known["announced"], known["ttm"])}


def test_the_rolling_profit_uses_only_what_was_disclosed_by_each_day():
    # 30 + 100 − 20 once both the annual and the first quarter are out; a correction counts from its own date.
    assert totals(BASE) == {"2024-04-20": None, "2025-04-20": 110.0}
    assert totals([*BASE, ("2025-06-01", "2024-12-31", 90e8)]) == {"2024-04-20": None, "2025-04-20": 110.0, "2025-06-01": 100.0}
    late_annual = [*BASE[:2], ("2025-04-28", "2024-12-31", 100e8), ("2025-04-20", "2025-03-31", 30e8)]
    assert totals(late_annual) == {"2024-04-20": None, "2025-04-20": None, "2025-04-28": 110.0}
    pe = material._core_pe(history(start="2024-05-01"), deducted(*BASE)).set_index("trade_date")["pe_ttm"]
    assert pd.isna(pe["2025-04-18"]) and pe["2025-04-21"] == pytest.approx(2000 / 110)


def test_versions_filed_under_one_date_blank_the_history_whichever_order_they_arrive():
    # 000858: the first half of 2025 carries 194.80 and, from a 2026 correction, 46.12 under the same announcement date.
    rows = [("2025-04-28", "2024-12-31", 317.4e8), ("2025-04-28", "2024-06-30", 188.6e8),
            ("2025-08-28", "2025-06-30", 194.8e8), ("2025-08-28", "2025-06-30", 46.12e8)]
    for order in (rows, rows[:2] + rows[:1:-1]):
        assert totals(order)["2025-08-28"] is None
    assert totals([*rows[:3], ("2025-08-28", "2025-06-30", 194.8e8)])["2025-08-28"] == 323.6


def test_a_restated_or_missing_year_earlier_figure_gives_no_total_and_no_multiple():
    # 000657: the disclosed bases imply +50%, the source reports +100% on a base restated by a merger.
    rate = [None, None, None, 50.0]
    assert totals(BASE, dt_netprofit_yoy=rate)["2025-04-20"] == 110.0
    restated = deducted(*BASE).assign(dt_netprofit_yoy=[None, None, None, 100.0])
    market = {"trade_date": "2025-05-06", "total_mv": 2000e4}
    assert material.core_pe_row(market, restated) is None
    assert material.core_pe_row(market, deducted(*BASE[2:])) is None  # Just listed: no first quarter a year earlier.
    row = material.core_pe_row(market, deducted(*BASE))
    assert row is not None and row["values"] == {"2025-05-06": "18.18"}


WULIANGYE = json.loads((Path(__file__).parent / "data" / "financial-series-captures.json").read_text())["companies"]["000858"]["financials"]
# (deducted, attributable) year-on-year rates of the same fina_indicator rows, which that capture did not keep.
RATES = {("2025-03-31", 4417458056.53): (-68.53, -68.5563), ("2025-06-30", 4611552206.91): (-75.65, -75.7365),
         ("2025-06-30", 19479643890.31): (2.86, 2.2832), ("2025-09-30", 6458238128.8): (-73.99, -74.0299),
         ("2026-03-31", 8036134136.04): (81.92, 82.5678), ("2026-06-30", 8483289707.34): (83.96, 89.2999),
         ("2026-09-30", 9440688403.06): (46.18, 49.9818)}
# What the reports of 2025-04-26 and 2025-10-31 first printed; TuShare has overwritten both.
ORIGINALS = [("2025-04-26", "2025-03-31", 14861410760.60, 5.86, 5.80), ("2025-10-31", "2025-09-30", 21494962886.91, -13.44, -13.72)]
HINDSIGHT = (221.207243, 174.146978, 133.676155)


def wuliangye(rates=True, originals=()):
    indicator = pd.DataFrame(WULIANGYE["deducted"])
    if rates:
        found = [RATES.get((end, profit), (None, None)) for end, profit in zip(indicator["end_date"], indicator["profit_dedt"])]
        indicator[["dt_netprofit_yoy", "netprofit_yoy"]] = pd.DataFrame(found, dtype=float)
    columns = ["ann_date", "end_date", "profit_dedt", "dt_netprofit_yoy", "netprofit_yoy"]
    return pd.concat([indicator, pd.DataFrame(list(originals), columns=columns)], ignore_index=True) if originals else indicator


def by_day(indicator, income=None):
    known = material.deducted_ttm(indicator, income)
    return {str(day.date()): None if pd.isna(v) else round(v / 1e8, 6) for day, v in zip(known["announced"], known["ttm"])}


@pytest.mark.parametrize(("case", "expected"), [
    # Q1 and Q3 are on file only as corrected; the first half still has the row first published.
    ({}, [None, 322.827895, None, 124.34312]),
    # Originals recovered from the reports are used on their own day; the correction still waits for 2026-04-30.
    ({"originals": ORIGINALS}, [325.646771, 322.827895, 284.043402, 124.34312]),
    # Without growth rates nothing shows which version a row is, nor which base 2026 was compared with.
    ({"rates": False}, [None, None, None, None])])
def test_a_correction_never_reaches_back_to_the_date_it_is_filed_under(case, expected):
    income, indicator = pd.DataFrame(WULIANGYE["income"]), wuliangye(**case)
    series = by_day(indicator, income)
    assert [series[day] for day in ("2025-04-26", "2025-08-28", "2025-10-31", "2026-04-30")] == expected
    assert not {v for day, v in series.items() if day < "2026-04-30"} & set(HINDSIGHT)
    for seed in range(5):
        assert by_day(indicator.sample(frac=1, random_state=seed), income.sample(frac=1, random_state=seed + 5)) == series
    prices = history(260, "2025-10-31").assign(ts_code="000858.SZ")
    pe = material._core_pe(prices, indicator, income).set_index("trade_date")["pe_ttm"]
    assert pd.isna(pe["2026-04-29"]) == (expected[2] is None) and pd.isna(pe["2026-04-30"]) == (expected[3] is None)


def test_a_year_earlier_figure_filed_later_proves_nothing_about_the_past():
    # Against this 2026 base the first-quarter income of 2025 would give the growth filed beside the corrected figure.
    late = {**next(r for r in WULIANGYE["income"] if r["end_date"] == "2024-03-31"), "ann_date": "2026-04-30",
            "f_ann_date": "2026-04-30", "n_income_attr_p": 14860265752.48 / (1 - 0.685563)}
    series = by_day(wuliangye(), pd.DataFrame([*WULIANGYE["income"], late]))
    assert series["2025-04-26"] is None and series["2025-08-28"] == 322.827895


def test_every_correction_of_a_year_ends_the_figures_before_it():
    def row(announced, actual, end, profit):
        return {"ann_date": announced, "f_ann_date": actual, "end_date": end, "n_income_attr_p": profit}
    income = [row("2024-04-20", "2024-04-20", "2024-03-31", 20e8), row("2025-04-20", "2025-04-20", "2025-03-31", 30e8),
              row("2025-04-20", "2025-06-02", "2025-03-31", 27e8)]
    indicator = deducted(*BASE).assign(netprofit_yoy=[None, None, None, 50.0])
    once = by_day(indicator, pd.DataFrame(income))
    twice = by_day(indicator, pd.DataFrame([*income, row("2025-04-20", "2025-07-02", "2025-03-31", 25e8)]))
    assert once == {"2024-04-20": None, "2025-04-20": 110.0, "2025-06-02": None}
    assert twice == {**once, "2025-07-02": None}


def test_a_restated_base_is_used_only_when_the_disclosed_growth_confirms_it():
    # 000657: the third quarter of 2025 reports +407.52% on a 2024 base restated from 1.741 to 1.538 (亿元).
    rows = [("2024-10-26", "2024-09-30", 174113940.12), ("2025-04-25", "2024-12-31", 162411681.14),
            ("2025-10-27", "2025-09-30", 780769573.90)]
    base = ("2025-10-27", "2024-09-30", 153840917.65)

    def total(rows, *rates):
        frame = deducted(*rows).assign(dt_netprofit_yoy=pd.Series(rates, dtype=float))
        results = {by_day(frame.sample(frac=1, random_state=seed))["2025-10-27"] for seed in range(5)}
        assert len(results) == 1
        return results.pop()
    assert total(rows, None, None, 407.52) is None
    assert total([*rows, base], None, None, 407.52, None) == round((780769573.90 + 162411681.14 - 153840917.65) / 1e8, 6)
    assert total([*rows, base], None, None, None, None) is None
    # One profit filed twice: a rounded rate agrees with the exact one, a contradictory rate settles nothing.
    assert total([*rows, base, rows[2]], None, None, 407.52, None, 407.5174) == 7.893403
    assert total([*rows, base, rows[2]], None, None, 407.52, None, 348.42) is None


def test_a_report_without_its_profit_ends_the_old_total_and_a_blank_duplicate_does_not():
    blank = ("2025-08-20", "2025-06-30", None)
    assert totals([*BASE, blank]) == {"2024-04-20": None, "2025-04-20": 110.0, "2025-08-20": None}
    pe = material._core_pe(history(), deducted(*BASE, blank)).set_index("trade_date")["pe_ttm"]
    assert pe["2025-08-19"] > 0 and pe["2025-08-20":].isna().all()
    # The income statement alone shows the report is out when the indicator table lags.
    income = pd.DataFrame([{"ann_date": "2025-08-20", "f_ann_date": "2025-08-20", "end_date": "2025-06-30", "n_income_attr_p": 60e8}])
    assert by_day(deducted(*BASE), income)["2025-08-20"] is None
    half = [("2024-08-20", "2024-06-30", 45e8), ("2025-08-20", "2025-06-30", 60e8)]
    for rows in ([*BASE, *half, blank], [*BASE, blank, *half]):
        assert totals(rows)["2025-08-20"] == 115.0


def test_the_sample_needs_250_distinct_days_and_tells_losses_from_missing_evidence():
    day = history(250)["trade_date"].iloc[-1]
    source = material.core_pe_quantile_rows(history(250), deducted(*BASE), CODE, day)[0]["source"]
    assert (source["trading_days"], source["samples"], source["loss_days"], source["missing_days"]) == (250, 250, 0, 0)
    assert (source["first_valid_date"], source["last_valid_date"]) == ("2025-04-21", day)
    short = history(249)
    with pytest.raises(sources.SourceError, match="仅 249 个交易日，少于 250"):
        material.core_pe_quantile_rows(pd.concat([short, short]), deducted(*BASE), CODE, day)
    # A year of losses, ten days without a total, then profits: each is counted for what it is.
    rows = [("2023-04-20", "2022-12-31", -5e8), ("2024-04-08", "2024-03-31", 20e8), ("2024-04-22", "2023-12-31", 80e8),
            ("2024-04-22", "2023-03-31", 10e8), ("2025-04-20", "2024-12-31", 100e8)]
    source = material.core_pe_quantile_rows(history(600, "2023-04-20"), deducted(*rows), CODE, "2025-08-06")[0]["source"]
    assert source["trading_days"] == source["samples"] + source["loss_days"] + source["missing_days"] == 600
    assert (source["loss_days"], source["missing_days"], source["first_valid_date"]) == (252, 10, "2024-04-22")
    frame = history(251).assign(pe_ttm=[None, *[float(n) for n in range(1, 251)]])
    clash = pd.concat([frame, frame.assign(pe_ttm=None), frame], ignore_index=True)
    result = sources.pe_quantiles(clash, CODE, frame["trade_date"].iloc[-1])
    assert result["n"] == 250 and result == sources.pe_quantiles(clash[::-1], CODE, frame["trade_date"].iloc[-1])


def test_authors_and_readers_see_what_the_percentiles_leave_out(monkeypatch):
    case, day = deepcopy(MATERIAL), history(600)["trade_date"].iloc[-1]
    # The last report is of 2026-04-20: after 366 days without another its total no longer stands.
    case.table = material.core_pe_quantile_rows(history(600), deducted(*BASE, ("2026-04-20", "2025-12-31", 120e8)), CODE, day)
    note = case.table[0]["note"]
    assert "窗口内行情 600 天" in note and "剔除亏损 0 天" in note and "当时利润无法核实 77 天" in note
    assert note in "\n".join(evidence_files(case).values())
    reference = {"p30": 1.0, "p50": 2.0, "p70": 3.0, "basis": "core_profit"}
    monkeypatch.setattr(sources, "report_rc_window", lambda *a, **k: (_ for _ in ()).throw(sources.ReportRCUnavailable("离线")))
    monkeypatch.setattr(valuation, "compute", lambda *a, pe_reference, **k: pe_reference)
    case.market_date = day
    frozen = research.calculate_valuation({"basis": "core_profit"}, case)
    assert frozen["sample"] == note
    monkeypatch.undo()
    value = assumptions()
    body = deepcopy(BODY) | {"valuation": value, "valuation_calc": valuation.compute(
        value, BODY["table"], BODY["market_date"], pe_reference=reference | {"sample": note})}
    page = render_template("report.html", report=RECORD | {"body": body}, body=body, feedback=None, feedback_label="", replay_of=None,
                           rows={r["id"]: r for r in body["table"]}, price=None, followups=[], comparison={}, market=case.table, fin=[])
    assert page.count(note) == 2 and "当时利润无法核实的日子" in page
    # daily_basic leaves losses blank, so its own history cannot tell the two apart.
    assert "数据源留空（含亏损） 0 天" in material.pe_quantile_rows(history(600), CODE, day)[0]["note"]


def test_the_history_never_moves_the_price():
    results = []
    for reference in (None, {"p30": 5.0, "p50": 6.0, "p70": 7.0}, {"p30": 50.0, "p50": 60.0, "p70": 70.0}):
        result = valuation.compute(assumptions(), BODY["table"], BODY["market_date"], pe_reference=reference)
        assert result.pop("pe_reference", None) == reference
        results.append(result)
    assert results[0]["v2"]["support_below"] > 0 and results[0] == results[1] == results[2]


def test_percentiles_name_their_basis_and_a_loss_history_is_a_gap_not_the_other_basis():
    day = history()["trade_date"].iloc[-1]
    rows = material.core_pe_quantile_rows(history(), deducted(*BASE), CODE, day)
    assert [r["id"] for r in rows] == [f"M.core_pe_ttm_5y_p{p}" for p in (30, 50, 70)] and "扣非" in rows[0]["label"]
    assert "归母" in material.pe_quantile_rows(history(), CODE, day)[0]["label"]
    losses = deducted(*[(a, e, -p) for a, e, p in BASE])
    with pytest.raises(sources.SourceError, match="不能用归母口径代替"):
        material.core_pe_quantile_rows(history(), losses, CODE, day)
    assert material.core_pe_row({"trade_date": day, "total_mv": 2000e4}, losses) is None


@pytest.mark.parametrize(("basis", "expected"), [
    ("core_profit", {"p30": 21.0, "p50": 25.0, "p70": 29.0, "basis": "core_profit"}),
    ("net_profit", {"p30": 11.0, "p50": 15.0, "p70": 19.0, "basis": "net_profit"})])
def test_the_report_reference_follows_the_profit_basis_and_never_falls_back(monkeypatch, basis, expected):
    monkeypatch.setattr(sources, "report_rc_window", lambda *a, **k: (_ for _ in ()).throw(sources.ReportRCUnavailable("离线")))
    seen = []
    monkeypatch.setattr(valuation, "compute", lambda *a, pe_reference, **k: seen.append(pe_reference) or {})
    case = deepcopy(MATERIAL)

    def rows(prefix, base):
        return [{"id": f"{prefix}_5y_p{p}", "values": {case.market_date: str(base + p / 5 - 5)}} for p in (30, 50, 70)]
    case.table = rows("M.pe_ttm", 10) + rows("M.core_pe_ttm", 20)
    research.calculate_valuation({"basis": basis}, case)
    case.table = rows("M.core_pe_ttm" if basis == "net_profit" else "M.pe_ttm", 10)
    research.calculate_valuation({"basis": basis}, case)
    assert seen == [expected, None]


def event(cash, ex_date, *periods):
    return {"period": periods[0], "periods": set(periods), "restated": Decimal(cash), "ex_date": ex_date, "cash": Decimal(cash)}


def test_only_the_first_forecast_years_gone_dividends_are_marked_and_the_price_is_untouched():
    ttm = {"value": Decimal("3"), "events": [event("2", "2026-07-01", "2025-12-31"), event("1", "2026-10-01", "2026-06-30")]}
    row = material.paid_dividend_row(ttm, 2026, BODY["market_date"])
    assert row is not None and row["values"] == {BODY["market_date"]: "1.00"} and "2026 年度" in row["label"]
    value = assumptions()
    assert valuation.compute(value, [*BODY["table"], row], BODY["market_date"]) == valuation.compute(value, BODY["table"], BODY["market_date"])
    last = valuation.program_rows(valuation.pricing_inputs(value), [*BODY["table"], row], BODY["market_date"])[-1]
    # 297.18 亿元 ÷ 36.03 元 = 8.2481 亿股; × 1 元 ÷ (16.5 + 17.13) 亿元
    assert last["values"] == {"result": "24.53"} and last["calculation"]["metric"] == "paid_dividends"


def test_a_payout_filed_under_two_fiscal_years_is_left_out_rather_than_guessed():
    ttm = {"events": [event("0.05", "2026-01-20", "2025-09-30", "2026-01-07")]}
    assert material.paid_dividend_row(ttm, 2026, "2026-12-24") is None
    assert material.paid_dividend_row({"events": [event("0.05", "2025-12-20", "2024-12-31", "2025-06-30")]}, 2026, "2026-12-24") is not None
