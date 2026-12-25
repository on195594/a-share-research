"""Multiples and payouts on the basis the scenarios use: deducted profit as first disclosed, dividends still to come."""
from copy import deepcopy
from decimal import Decimal

import pandas as pd
import pytest

from a_share_research import material, research, sources, valuation
from support.reports import MATERIAL
from support.valuation import BODY, assumptions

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
