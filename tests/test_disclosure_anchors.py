"""Forecast/express figures and market ratio notes registered as program facts, on captured TuShare rows.

Mutations below are explicitly marked variants of the captures; they never add financial facts.
"""
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from a_share_research.workspace import evidence_files
from a_share_research import checking, db, disclosure_checks, market, research, research_mcp
from a_share_research.material import Material, _page_offset, dividend_status, dividend_ttm, financial_table, mdna_pages
from a_share_research.research_tools import calculate
from a_share_research.sources import Document
from support.financials import FINANCIAL_DATA, frames
from support.reports import load_material

BASIS = json.loads((Path(__file__).parent / "data" / "market-ratio-basis.json").read_text())
CAPITAL = json.loads((Path(__file__).parent / "data" / "capital-return-capture.json").read_text())["companies"]

ROWS = json.loads((Path(__file__).parent / "data/disclosure-checks.json").read_text())["tushare"]
FORECAST, EXPRESS = "603960.SH", "605016.SH"


class Replay:
    """The captured rows of each endpoint, answered like the TuShare client."""

    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def query(self, api, **params):
        self.calls.append((api, params))
        rows = self.rows[api].get(params["ts_code"], [])
        if "period" in params:
            rows = [r for r in rows if r["end_date"] == params["period"]]
        return pd.DataFrame(rows)


def material(code):
    # An identity-only shell: the announcement rows are the only figures under test.
    doc = Document(code, code, "2025年年度报告", "2025-12-31", "2026-04-24", "")
    return Material(code, code, doc, {}, {}, [], "2026-04-30", {"catalog": {"D0": doc.info()}, "gaps": []})


def event(code, announced, title="2025年度业绩预告"):
    # Title is a marked variant carrying the captured rows' period; the date is the captured ann_date.
    return {"id": 1, "code": code[:6], "title": title, "announced": announced, "kind": "forecast",
            "url": f"https://static.cninfo.com.cn/finalpage/{announced}/1.PDF"}


def listed(tmp_path, monkeypatch, code, rows=ROWS, announced="2026-01-23", title="2025年度业绩预告"):
    client = Replay(rows)
    monkeypatch.setattr(market, "client", lambda: client)
    held = material(code)
    with closing(db.migrate_database(tmp_path / "app.db")) as conn:
        # Scan verdicts must never feed the research material: reading that table fails the test.
        conn.set_authorizer(lambda action, table, *_: sqlite3.SQLITE_DENY
                            if action == sqlite3.SQLITE_READ and table == "disclosure_checks" else sqlite3.SQLITE_OK)
        result, = research.scan_events(conn, held, [event(code, announced, title)])
    return held, result, client


def test_forecast_bounds_become_citable_rows(tmp_path, monkeypatch):
    held, item, client = listed(tmp_path, monkeypatch, FORECAST)
    facts = item["disclosure_facts"]
    assert "reason" not in facts and [f["value"] for f in facts["rows"]] == ["0.2691", "0.3341"]
    low, high = held.table
    assert [r["id"] for r in held.table] == [f["ref"] for f in facts["rows"]]
    assert low["id"] == "X.forecast.603960.2025-12-31.2026-01-23.net_profit_min"
    assert low["values"] == low["exact_values"] == {"2025-12-31": "0.2691"} and low["unit"] == "亿元"
    assert low["source"]["api"] == "forecast" and low["source"]["announced"] == "2026-01-23"
    assert "±0.0001 亿元" in low["note"] and "预减" in high["label"]
    width = calculate(held.table, "预告区间宽度", "difference", *({"ref": r["id"], "period": "2025-12-31"}
                                                            for r in (high, low)))
    assert Decimal(width["exact_values"]["result"]) == Decimal("0.0650")
    cites = [{"ref": r["id"], "period": "2025-12-31"} for r in (low, high)]
    draft = {"body": [{"text": "预告2,691万元至3,341万元。", "cites": cites}]}
    assert not [p for p in checking.check(draft, held) if p["where"] == "body[0]" or p.get("type") == "source_input"]
    assert low["note"] in "\n".join(evidence_files(held).values())
    # The year has no income query without an express row, and no scan judgment travels.
    assert [api for api, _ in client.calls] == ["forecast", "express"]
    assert not {"deviated", "missed", "inside"} & set(json.dumps(held.snapshot()).split('"'))
    assert load_material(json.loads(json.dumps(held.snapshot()))).table == held.table


def test_replay_keeps_only_the_forecast_rows_bound_to_the_frozen_event(tmp_path, monkeypatch):
    from scripts import replay_research

    held, item, _ = listed(tmp_path, monkeypatch, FORECAST)
    held.extra["events"] = [item]
    held.extra["replay_start"] = held.replay_start()
    initial = held.table.copy()
    held.table.extend([initial[0] | {"id": "X.other"}, initial[1] | {"id": "C.1"}])
    replayed, _ = replay_research.accepted(held.snapshot())
    assert replayed.table == initial


@pytest.mark.parametrize("variant,note", [(None, "口径：与营业总收入一致"), ("mismatch", "口径不符"),
                                          ("no-income", "口径未能核实")])
def test_express_points_carry_the_revenue_basis(tmp_path, monkeypatch, variant, note):
    rows = deepcopy(ROWS)
    if variant == "mismatch":  # Marked variant: operating revenue differs from total revenue.
        for row in rows["income"][EXPRESS]:
            row["revenue"] = row["total_revenue"] - 1
    if variant == "no-income":
        rows["income"][EXPRESS] = []
    held, item, _ = listed(tmp_path, monkeypatch, EXPRESS, rows, title="2025年度业绩快报")
    table = {r["source"]["field"]: r for r in held.table}
    assert table["n_income"]["exact_values"] == {"2025-12-31": "3.657832"}
    assert table["revenue"]["exact_values"] == {"2025-12-31": "13.790537"}
    assert note in table["revenue"]["note"] and note in item["disclosure_facts"]["rows"][1]["note"]


def test_same_identity_forecast_type_conflict_in_either_order(tmp_path, monkeypatch):
    rows = deepcopy(ROWS)
    variants = rows["forecast"][FORECAST]
    variants.append(variants[0] | {"type": "预增"})  # Same bounds, opposite classification.
    for _ in range(2):
        observation, = disclosure_checks.normalize_forecast(variants, FORECAST[:6])
        assert observation["type"] is None and observation["type_conflict"]
        held, item, _ = listed(tmp_path, monkeypatch, FORECAST, rows)
        assert not held.table and not item["disclosure_facts"]["rows"]
        assert disclosure_checks.IDENTITY_CONFLICT_REASON in item["disclosure_facts"]["reason"]
        variants.reverse()


def assert_original_available(held, item):
    """The evidence identifies the original. Only the author has the tool to fetch it."""
    assert not held.table and not item["disclosure_facts"]["rows"] and item["disclosure_facts"]["reason"]
    assert held.extra["catalog"][item["source"]]["url"] == item["url"]
    held.extra["events"] = [item]
    company = evidence_files(held)["company.md"]
    assert item["source"] in company and "read_disclosure" not in company
    assert "read_disclosure" in research_mcp.author_prompt(held)["prompt"]


def _conflict(rows):  # Marked variant: a second, different value under the same disclosure identity.
    rows["forecast"][FORECAST].append(rows["forecast"][FORECAST][0] | {"net_profit_min": 2692.0})


@pytest.mark.parametrize("code,announced,mutate,reason", [
    (FORECAST, "2026-01-24", None, "没有公告日 2026-01-24"),
    (FORECAST, "2026-01-23", _conflict, "同一披露版本内容冲突"),
    ("688082.SH", "2026-01-23", None, "未给出可用数值"),
])
def test_unmatched_or_unusable_estimates_add_no_figures(tmp_path, monkeypatch, code, announced, mutate, reason):
    rows = deepcopy(ROWS)
    if mutate:
        mutate(rows)
    held, item, _ = listed(tmp_path, monkeypatch, code, rows, announced)
    facts = item["disclosure_facts"]
    assert reason in facts["reason"]
    assert_original_available(held, item)
    assert held.extra["gaps"] == [] and item["financial_checks"]


@pytest.mark.parametrize("fault", ["network", "foreign-company"])
def test_unavailable_estimates_leave_a_gap_and_do_not_block(tmp_path, monkeypatch, fault):
    rows = deepcopy(ROWS)
    if fault == "network":
        def offline(self, api, **params):
            raise TimeoutError("TuShare unavailable")
        monkeypatch.setattr(Replay, "query", offline)
    else:  # Marked variant: the endpoint answers with another company's row.
        rows["forecast"][FORECAST] = ROWS["forecast"]["300024.SZ"]
    held, item, _ = listed(tmp_path, monkeypatch, FORECAST, rows)
    assert_original_available(held, item)
    assert held.extra["gaps"] == ["603960 2025-12-31：未能取得结构化预告/快报数据"]


@pytest.mark.parametrize("code,title", [(FORECAST, "2025年度业绩快报"), (EXPRESS, "2025年度业绩预增")])
def test_same_day_wrong_disclosure_kind_is_a_gap(tmp_path, monkeypatch, code, title):
    held, item, _ = listed(tmp_path, monkeypatch, code, title=title)
    assert_original_available(held, item)


def test_title_selects_its_kind_when_both_kinds_match(tmp_path, monkeypatch):
    rows = deepcopy(ROWS)
    # Same-day express variant alongside the captured forecast.
    rows["express"][FORECAST] = [rows["express"][EXPRESS][0] | {"ts_code": FORECAST}]
    for title, kind in [("2025年度业绩预告", "forecast"), ("2025年度业绩快报", "express")]:
        held, item, _ = listed(tmp_path, monkeypatch, FORECAST, rows, title=title)
        assert item["disclosure_facts"]["rows"] and {r["source"]["api"] for r in held.table} == {kind}
    held, item, _ = listed(tmp_path, monkeypatch, FORECAST, rows, title="2025年度业绩修正")
    assert not held.table and "匹配到 2 条" in item["disclosure_facts"]["reason"]


def test_unresolved_period_links_to_original_without_fetching(tmp_path, monkeypatch):
    held, item, client = listed(tmp_path, monkeypatch, FORECAST, title="2025年业绩预告")
    facts = item["disclosure_facts"]
    assert not held.table and not client.calls and facts["period"] is None
    assert_original_available(held, item)


def test_revenue_basis_is_company_and_period_specific(tmp_path, monkeypatch):
    rows = deepcopy(ROWS)
    target = rows["income"][EXPRESS][0]
    # Later-period mismatch and foreign-company variants of the captured statement.
    later = target | {"end_date": "20260630", "revenue": target["total_revenue"] - 1}
    rows["income"][EXPRESS].append(later)
    assert disclosure_checks.revenue_basis_matches(rows["income"][EXPRESS], code=EXPRESS[:6], period="2025-12-31") is True
    held, _, client = listed(tmp_path, monkeypatch, EXPRESS, rows, title="2025年度业绩快报")
    assert "按 2025-12-31 合并利润表核对" in held.table[-1]["note"]
    assert ("income", {"ts_code": EXPRESS, "period": "20251231", "report_type": "1"}) in client.calls
    rows["income"][EXPRESS] = [later]
    assert disclosure_checks.revenue_basis_matches([later], code=EXPRESS[:6], period="2025-12-31") is None
    held, _, client = listed(tmp_path, monkeypatch, EXPRESS, rows, title="2025年度业绩快报")
    assert client.calls[-1] == ("income", {"ts_code": EXPRESS, "report_type": "1"})
    assert "目标期尚未核实" in held.table[-1]["note"] and "2026-06-30" in held.table[-1]["note"]
    rows["income"][EXPRESS] = [target | {"ts_code": FORECAST}]
    held, item, _ = listed(tmp_path, monkeypatch, EXPRESS, rows, title="2025年度业绩快报")
    assert_original_available(held, item)


def market_table():
    fin = {k: pd.DataFrame(v) for k, v in FINANCIAL_DATA["financials"].items()}
    return financial_table(fin, FINANCIAL_DATA["market"])


def test_market_ratio_rows_state_their_basis_and_stay_citable():
    table = market_table()
    rows = {r["id"]: r for r in table}
    day = FINANCIAL_DATA["market"]["trade_date"]
    latest = max(p for r in table if r["id"] == "T.revenue" for p in r["values"])
    assert {r["id"] for r in table if "basis_meta" in r} == {"M.pb", "M.dv_ttm"}
    # This capture has no BPS column and no dividend records: the note says what could not be checked.
    assert rows["M.pb"]["basis_meta"] == {"ratio": "pb", "latest_period": latest, "matched_period": None,
                                          "matched_by": None, "aggregate_differs": False}
    assert "M.dps_ttm" not in rows
    held = material("600519.SH")
    held.table = table
    block = "\n".join(evidence_files(held).values())
    assert "近四期 M.close ÷ T.bps 与 M.total_mv ÷ T.equity_parent 均不能复算该值" in block
    assert "不等于单个年报期的静态股息率" in block and "分红记录未取得" in block
    for key in ("M.pb", "M.dv_ttm"):  # Quoting the market fact alone stays valid.
        cites = [{"ref": key, "period": day}]
        value = rows[key]["values"][day]
        draft = {"body": [{"text": f"当前为{value}。", "cites": cites}]}
        assert not [p for p in checking.check(draft, held) if p["where"] == "body[0]" or p.get("type") == "source_input"]


@pytest.mark.parametrize("ratio", ["M.pb", "M.dv_ttm"])
@pytest.mark.parametrize("operation", ["difference", "sum", "change_pct", "growth_pct"])
def test_market_ratios_cannot_mix_with_amounts(ratio, operation):
    table = market_table()
    day = FINANCIAL_DATA["market"]["trade_date"]
    rows = table + [{**r, "id": f"P600519.{r['id']}"} for r in table if r["id"] == ratio]  # peer-prefixed copy
    for ref in (ratio, f"P600519.{ratio}"):
        with pytest.raises(ValueError, match="单位不同") as error:
            calculate(rows, "混用", operation, {"ref": ref, "period": day}, {"ref": "M.total_mv", "period": day})
        for key in (ref, "M.total_mv"):
            unit = next(r["unit"] for r in rows if r["id"] == key)
            assert f"{key}（{unit}）" in str(error.value)


def basis_table(code, **market):
    """Real 2026-11-27 capture; keyword overrides are marked variants of the market row."""
    captured = BASIS["companies"][code]
    return financial_table(frames(captured), captured["market"] | market, dividend_frame(code))


def dividend_frame(code, extra=()):
    return pd.DataFrame(BASIS["companies"][code]["dividends"] + list(extra))


def basis_block(table):
    held = material("603606.SH")
    held.table = table
    return "\n".join(evidence_files(held).values())


def test_pb_basis_names_the_source_period_and_share_base():
    rows = {r["id"]: r for r in basis_table("603606")}
    assert rows["M.pb"]["basis_meta"] == {"ratio": "pb", "latest_period": "2026-09-30", "matched_period": "2026-09-30",
                                          "matched_by": "bps", "aggregate_differs": False}
    assert rows["T.bps"]["exact_values"]["2026-09-30"] == "10.9867"
    assert rows["T.equity_parent"]["values"]["2026-09-30"] == "90.62"
    assert "最新财报期 2026-09-30 的 M.close ÷ T.bps 复算一致）" in basis_block(list(rows.values()))
    # BYD: close / BPS gives 2.7878 but total_mv / parent equity gives 2.61, so market cap / PB misstates equity.
    byd = {r["id"]: r for r in basis_table("002594")}
    assert byd["M.pb"]["basis_meta"]["matched_period"] == "2026-09-30" and byd["M.pb"]["basis_meta"]["matched_by"] == "bps"
    assert byd["M.pb"]["basis_meta"]["aggregate_differs"] is True
    note = basis_block(list(byd.values()))
    assert "M.total_mv ÷ M.pb" in note and "T.equity_parent" in note
    # Marked variant: the source PB still uses the half-year BPS although the Q3 report is in the table.
    stale = {r["id"]: r for r in basis_table("603606", pb=round(36.5 / 10.2527, 4))}
    assert stale["M.pb"]["basis_meta"]["matched_period"] == "2026-06-30"
    assert "按 M.close ÷ T.bps 复算其分母为 2026-06-30 期 T.bps，尚未纳入本表最新财报期 2026-09-30" in basis_block(list(stale.values()))
    # Marked variant: the source PB is BYD's market cap / Q3 parent equity (300475's basis on 2026-11-27).
    captured = BASIS["companies"]["002594"]["market"]
    equity = next(r for r in BASIS["companies"]["002594"]["financials"]["balance"]
                  if r["end_date"] == "2026-09-30")["total_hldr_eqy_exc_min_int"]
    aggregate = {r["id"]: r for r in basis_table("002594", pb=round(captured["total_mv"] * 1e4 / equity, 4))}
    assert aggregate["M.pb"]["basis_meta"]["matched_by"] == "equity"
    assert "最新财报期 2026-09-30 的 M.total_mv ÷ T.equity_parent 复算一致。" in basis_block(list(aggregate.values()))
    # Marked variant: a PB no recent book value reproduces.
    assert {r["id"]: r for r in basis_table("603606", pb=3.5)}["M.pb"]["basis_meta"]["matched_period"] is None


@pytest.mark.parametrize(("code", "dps", "status"), [
    ("600519", Decimal("51.98123"), "same"),  # duplicate 实施 rows under two announcements count once
    ("601918", Decimal("0.17"), "same"),  # one ex-date filed under two report periods counts once
    ("603606", Decimal("0.56") / Decimal("1.2"), "same"),  # 10 转 2 on the same ex-date
    ("002594", Decimal("0.358"), "same"),
    ("002050", Decimal("0.52"), "differs"),  # source yield leaves out the 2026-01-15 interim payment
    ("600989", Decimal("0.9121"), "differs"),  # its 2024-07-24 rows conflict (0.265, 0.3158) outside the window
])
def test_dividend_anchor_counts_each_ex_date_once_on_the_current_share_base(code, dps, status):
    market = BASIS["companies"][code]["market"]
    ttm = dividend_ttm(dividend_frame(code), market["trade_date"])
    assert ttm["value"] == dps
    assert len({e["ex_date"] for e in ttm["events"]}) == len(ttm["events"])
    assert dividend_status(ttm, market) == status


def test_dividend_row_lists_ex_dates_and_flags_conflicts():
    rows = {r["id"]: r for r in basis_table("603606")}
    assert rows["M.dps_ttm"]["values"] == {"2026-11-27": "0.47"}
    assert rows["M.dps_ttm"]["note"] == "除权日 2026-05-26 每股 0.56 元（2025-12-31 期，其后送转折算为 0.4667 元）"
    assert rows["M.dv_ttm"]["basis_meta"]["dividends"] == "same"
    block = basis_block(list(rows.values()))
    assert "[M.dps_ttm]" in block and "M.dps_ttm ÷ M.close 复算一致）" in block
    differs = {r["id"]: r for r in financial_table(frames(BASIS["companies"]["603606"]), BASIS["companies"]["002050"]["market"], dividend_frame("002050"))}
    assert "数据源可能按分红所属报告期" in basis_block(list(differs.values()))
    # Marked variant: a second implementation row on the same ex-date with another amount is not summed.
    captured = BASIS["companies"]["600519"]["dividends"]
    forged = next(r for r in captured if r["div_proc"] == "实施" and r["ex_date"] == "2026-06-26") | {"cash_div_tax": 27.993}
    conflict = financial_table(frames(BASIS["companies"]["603606"]), BASIS["companies"]["600519"]["market"],
                               dividend_frame("600519", [forged]))
    assert "M.dps_ttm" not in {r["id"] for r in conflict}
    assert "除权日 2026-06-26 有多条金额不同的实施记录" in basis_block(conflict)


def test_peer_basis_names_prefixed_rows():
    table = basis_table("002594")
    peer = [{**r, "id": f"P002594.{r['id']}"} for r in table]
    block = basis_block(peer)
    assert "P002594.T.equity_parent" in block and "P002594.M.dps_ttm ÷ P002594.M.close" in block


def test_compatible_market_ratio_arithmetic_is_kept():
    rows = basis_table("002594")
    day = "2026-11-27"
    yield_pct = calculate(rows, "每股分红除以股价", "ratio_pct", {"ref": "M.dps_ttm", "period": day}, {"ref": "M.close", "period": day})
    assert yield_pct["unit"] == "%"
    book = calculate(rows, "市值除以归母权益", "ratio", {"ref": "M.total_mv", "period": day},
                     {"ref": "T.equity_parent", "period": "2026-09-30"})
    assert book["unit"] == "倍"

    table = market_table()
    day = FINANCIAL_DATA["market"]["trade_date"]
    book = calculate(table, "市值除以市净率", "ratio", {"ref": "M.total_mv", "period": day}, {"ref": "M.pb", "period": day})
    assert book["unit"] == "亿元"
    spread = calculate(table, "市盈率减市净率", "difference", {"ref": "M.pe_ttm", "period": day}, {"ref": "M.pb", "period": day})
    assert spread["unit"] == "倍"
    with pytest.raises(ValueError) as error:  # Unrelated unit mismatches carry no market guidance.
        calculate(table, "无关", "difference", {"ref": "M.pe_ttm", "period": day}, {"ref": "M.close", "period": day})
    message = str(error.value)
    assert "M.pe_ttm" in message and "M.close" in message
    assert "M.pb" not in message and "M.dv_ttm" not in message


def capital_rows(captured):
    return {r["id"]: r for r in financial_table(frames(captured), {}) if r["id"] in
            ("T.ebit", "T.minority_equity", "T.invested_capital", "T.roic")}


def test_capital_return_rows_use_prior_year_end_capital_and_the_effective_tax_rate():
    captured = CAPITAL["002415"]
    rows = capital_rows(captured)
    income = {r["end_date"]: r for r in captured["financials"]["income"]}["2025-12-31"]
    ebit = Decimal(str(income["total_profit"])) + Decimal(str(income["fin_exp_int_exp"])) - Decimal(str(income["fin_exp_int_inc"]))
    assert Decimal(rows["T.ebit"]["exact_values"]["2025-12-31"]) == ebit / Decimal("1e8")
    assert rows["T.minority_equity"]["values"]["2025-12-31"] == "78.69"
    assert rows["T.invested_capital"]["values"]["2024-12-31"] == "581.47"
    after_tax = ebit * (1 - Decimal(str(income["income_tax"])) / Decimal(str(income["total_profit"])))
    assert Decimal(rows["T.roic"]["exact_values"]["2025-12-31"]) == after_tax / Decimal(rows["T.invested_capital"]["exact_values"]["2024-12-31"]) / Decimal("1e8") * 100
    # Only full years carry a return; the 2023 one reads the 2022 year-end balance outside the shown periods.
    assert rows["T.roic"]["values"] == {"2023-12-31": "32.63", "2024-12-31": "25.69", "2025-12-31": "26.00"}


def test_capital_return_rows_leave_meaningless_returns_blank():
    def variant(statement, period, **fields):
        changed = deepcopy(CAPITAL["002415"])
        for row in changed["financials"][statement]:
            if row["end_date"] == period:
                row.update(fields)
        return capital_rows(changed)

    # Marked variant: cash above equity and debt at the 2024 year end leaves no positive capital base.
    rows = variant("balance", "2024-12-31", money_cap=1e12)
    assert "2025-12-31" not in rows["T.roic"]["values"] and "2024-12-31" in rows["T.roic"]["values"]
    # Marked variant: a pre-tax loss gives no tax-rate basis, while EBIT itself is still reported.
    rows = variant("income", "2025-12-31", total_profit=-1e9)
    assert "2025-12-31" not in rows["T.roic"]["values"] and rows["T.ebit"]["values"]["2025-12-31"] == "-13.50"
    # Marked variant: blank interest and minority lines count as nil, as with the four debt items.
    rows = variant("income", "2025-12-31", fin_exp_int_exp=None, fin_exp_int_inc=None)
    assert rows["T.ebit"]["values"]["2025-12-31"] == "170.13"
    rows = variant("balance", "2024-12-31", minority_int=None)
    assert "2024-12-31" not in rows["T.minority_equity"]["values"] and rows["T.invested_capital"]["values"]["2024-12-31"] == "513.15"


REPORTS = json.loads((Path(__file__).parent / "data/annual-report-sections.json").read_text())


def _span(code: str) -> tuple[int, int]:
    pages = mdna_pages(Document("", "", "", "", "", "", pages=REPORTS[code]["pages"]))
    return min(pages), max(pages)


def test_designed_report_without_text_headings_uses_the_table_of_contents():
    # 申通快递 2025: body headings are images; TOC 014–062, printed page = PDF page - 1.
    assert _span("002468") == (15, 63)


def test_wrapped_cross_reference_is_not_a_section_heading():
    # 恒力石化 2025: page 33 cites 第四节“经营情况讨论与分析”之… from an older report.
    assert _span("600346") == (15, 43)


def test_two_equally_common_page_numberings_give_no_offset():
    # 申通 pages 2–127 (printed = PDF page) followed by 恒力 pages 1–126 (printed = PDF page - 126):
    # each numbering covers half the document, so the MD&A could sit in either.
    pages = REPORTS["002468"]["pages"][1:127] + REPORTS["600346"]["pages"][:126]
    assert _page_offset(Document("", "", "", "", "", "", pages=pages)) is None


def test_designed_report_with_number_first_contents_and_footers():
    # 紫金矿业 2025: contents list "34   管理层讨论与分析" in two columns, left pages print "3   Annual Report 2025",
    # and the unnumbered financial statements make up most of the PDF.
    assert _span("601899") == (34, 62)


def test_red_chip_report_in_overseas_format_spans_business_and_financial_overview():
    # 中国移动 2025: no 第X节 and no 管理层讨论与分析 section; the contents list title-first dotted entries
    # 业务概览 ... 15, 财务概览 ... 17, 可持续发展报告 ... 22, and printed page = PDF page - 1.
    assert _span("600941") == (16, 23)


def test_cnooc_report_with_dash_wrapped_page_numbers():
    # 中国海油 2025: no 第X节 headings; TOC says 85–92 and footers print "- 85 -".
    report = json.loads((Path(__file__).parent / "data/cnooc-annual-report-sections.json").read_text())
    doc = Document("", "", "", "", "", "", pages=report["pages"])
    assert _page_offset(doc) == 0
    pages = mdna_pages(doc)
    assert (min(pages), max(pages)) == (85, 92)
    assert "管理层讨论与分析" in pages[85]


def test_unlocatable_section_preloads_nothing_instead_of_failing():
    # Marked variant of 申通快递 2025: blanking the contents pages leaves neither a text heading nor a TOC.
    pages = ["" if i < 10 else page for i, page in enumerate(REPORTS["002468"]["pages"])]
    assert mdna_pages(Document("", "", "", "", "", "", pages=pages)) == {}
