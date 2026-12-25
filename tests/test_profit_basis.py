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


def history(days=600, start="2024-05-01", cap=2000e4):
    return pd.DataFrame({"ts_code": "600519.SH", "trade_date": pd.bdate_range(start, periods=days).strftime("%Y-%m-%d"),
                         "pe_ttm": 1.0, "total_mv": cap})


def test_the_rolling_profit_changes_only_when_disclosed_and_ignores_later_restatements():
    rows = [*BASE, ("2026-04-20", "2024-12-31", 1e8)]
    known = material.deducted_ttm(deducted(*rows)).set_index("period")["ttm"]
    assert known.to_dict() == {"2023-12-31": 80e8, "2025-03-31": 110e8}  # 30 + 100 − 20
    pe = material._core_pe(history(), deducted(*rows)).set_index("trade_date")["pe_ttm"]
    assert pe["2025-04-18"] == pytest.approx(25) and pe["2025-04-21"] == pytest.approx(2000 / 110)


def test_a_missing_year_earlier_figure_keeps_the_last_known_total_but_not_as_todays_multiple():
    listed = deducted(("2025-04-20", "2024-12-31", 100e8), ("2025-04-28", "2025-03-31", 30e8))
    assert list(material.deducted_ttm(listed)["period"]) == ["2024-12-31"]
    assert material.core_pe_row({"trade_date": "2025-05-06", "total_mv": 2000e4}, listed) is None
    row = material.core_pe_row({"trade_date": "2025-05-06", "total_mv": 2000e4}, deducted(*BASE))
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


def test_only_the_first_forecast_years_gone_dividends_are_marked_and_the_price_is_untouched():
    ttm = {"value": Decimal("3"), "events": [{"period": "2025-12-31", "restated": Decimal("2"), "ex_date": "2026-07-01", "cash": Decimal("2")},
                                             {"period": "2026-06-30", "restated": Decimal("1"), "ex_date": "2026-10-01", "cash": Decimal("1")}]}
    row = material.paid_dividend_row(ttm, 2026, BODY["market_date"])
    assert row["values"] == {BODY["market_date"]: "1.00"} and "2026 年度" in row["label"]
    value = assumptions()
    before = valuation.compute(value, BODY["table"], BODY["market_date"])
    after = valuation.compute(value, [*BODY["table"], row], BODY["market_date"])
    # 297.18 亿元 ÷ 36.03 元 = 8.2481 亿股; × 1 元 ÷ (16.5 + 17.13) 亿元
    assert after.pop("paid_dividends") == pytest.approx({"year": 2026, "per_share": 1.0, "share_of_neutral": 297.18 / 36.03 / 33.63})
    assert after == before
    priced = valuation.pricing_inputs(value)
    last = valuation.program_rows(priced, [*BODY["table"], row], BODY["market_date"])[-1]
    assert last["values"] == {"result": "24.53"} and "不应包含" in last["label"]
