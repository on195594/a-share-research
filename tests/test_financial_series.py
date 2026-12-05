"""Exact financial history checked against captured TuShare single-quarter statements."""

import json
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from a_share_research import forecasts, material, sources, stance
from a_share_research.material import Material, financial_series, financial_table
from a_share_research.reading import since_prior
from a_share_research.research_tools import calculate
from support.financials import CAPTURES, FINANCIAL_DATA, build, frames
from support.reports import MATERIAL
from support.templates import ENV

ROOT = Path(__file__).resolve().parents[1]
def cell(series, kind, key, period):
    return next(row for row in series[kind]["rows"] if row["id"] == key)["values"][period]


def test_q3_and_q4_match_real_single_quarter_statements_without_rounding_inputs():
    fields = {"income": {"total_revenue": "revenue", "n_income_attr_p": "net_profit"},
              "cashflow": {"n_cashflow_act": "op_cash", "c_pay_acq_const_fiolta": "capex"}}
    for code, captured in CAPTURES.items():
        series = build(code)
        assert series["annual"]["periods"] == [f"{year}-12-31" for year in range(2021, 2026)]
        assert series["quarterly"]["periods"] == ["2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30",
                                                   "2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
        for statement, rows in captured["quarter_type2"].items():
            for row in rows:
                p = row["end_date"]
                p = f"{p[:4]}-{p[4:6]}-{p[6:]}"
                for field, key in fields[statement].items():
                    value = cell(series, "quarterly", key, p)
                    assert sum(Decimal(i["value"]) * i["weight"] for i in value["inputs"]) == Decimal(str(row[field]))
                    if code == "000858" and statement == "cashflow" and p == "2025-12-31":
                        # Matching numbers alone do not reconcile the older Q3 publication version.
                        assert value["value"] is None and value["unreconciled"] == {"2025-09-30": "2026-04-30"}
                    else:
                        assert Decimal(value["value"]) == Decimal(str(row[field]))
        assert {r["id"] for r in series["balance"]["rows"]} == {
            "cash", "interest_debt", "receivables", "inventory", "contract_liab", "goodwill", "equity_parent",
            "rd_capitalized"}
    assert cell(build(), "quarterly", "revenue", "2026-09-30")["display"] == "44.42"
    assert cell(build(), "quarterly", "net_profit", "2026-09-30")["display"] == "9.58"


def test_ttm_has_exact_inputs_and_annual_ttm_uses_the_full_year():
    series = build()
    ttm = cell(series, "ttm", "revenue", "2026-09-30")
    assert ttm["value"] == "42749256079.60"
    assert [(i["period"], i["weight"]) for i in ttm["inputs"]] == [
        ("2026-09-30", 1), ("2025-12-31", 1), ("2025-09-30", -1)]
    assert sum(Decimal(i["value"]) * i["weight"] for i in ttm["inputs"]) == Decimal(ttm["value"])
    cash = cell(series, "ttm", "fcf", "2026-09-30")
    assert cash["value"] is None and cash["unreconciled"] == {"2025-09-30": "2026-04-30"}
    assert sum(Decimal(i["value"]) * i["weight"] for i in cash["inputs"]) == Decimal("368330585.55")
    captured = CAPTURES["000858"]
    fin = {k: frame[frame.end_date <= "2025-12-31"] for k, frame in frames(captured).items()}
    annual = financial_series(fin, captured["code"], captured["retrieved_at"])
    assert cell(annual, "ttm", "revenue", "2025-12-31")["value"] == cell(annual, "annual", "revenue", "2025-12-31")["value"]
    assert len(cell(annual, "ttm", "revenue", "2025-12-31")["inputs"]) == 1


def test_corrections_propagate_but_same_value_duplicates_do_not_imply_a_correction():
    series = build()
    quarter = cell(series, "quarterly", "revenue", "2025-09-30")
    assert quarter["corrected"] and all(i["corrected"] for i in quarter["inputs"])
    assert cell(series, "ttm", "revenue", "2026-09-30")["corrected"]
    assert cell(series, "quarterly", "core_profit", "2025-06-30")["corrected"]
    assert all(i["f_ann_date"] is None for i in cell(series, "quarterly", "core_profit", "2025-06-30")["inputs"])
    # Same-value cashflow rows still carry a later actual announcement date for H1 2025.
    assert cell(series, "quarterly", "fcf", "2025-06-30")["corrected"]
    # H1 2026 has identical duplicate values with update_flag 0/1 and no later actual date.
    for key in ("revenue", "op_cash", "core_profit"):
        value = cell(series, "quarterly", key, "2026-06-30")
        assert not value["corrected"]
        assert all(i["retrieved_at"] == CAPTURES["000858"]["retrieved_at"] for i in value["inputs"])
    latest = cell(series, "quarterly", "revenue", "2026-09-30")
    assert not latest["corrected"] and latest["yoy"]["base"]["corrected"]


def test_missing_periods_and_nonpositive_bases_remain_missing():
    captured = json.loads((ROOT / "tests/data/600519-three-statements.json").read_text())
    fin = {k: frame[frame.end_date <= "2023-06-30"] for k, frame in frames(captured).items()}
    series = financial_series(fin, "600519.SH", "2026-10-26")
    # The actual capture starts at FY2021; it has no Q3 needed to derive Q4.
    assert len(series["quarterly"]["periods"]) == 8
    missing = cell(series, "quarterly", "revenue", "2021-12-31")
    assert missing["value"] is None and missing["missing"] == ["2021-09-30"]
    negative = cell(series, "quarterly", "op_cash", "2023-03-31")
    assert negative["yoy"]["base"]["value"] == "-6876059093.79" and negative["yoy"]["value"] is None
    # Wuliangye FY2025 reports only the current portion of non-current liabilities; blank items have no balance.
    debt = cell(build(), "balance", "interest_debt", "2025-12-31")
    assert debt["value"] == "364149470.84"
    assert [i["value"] is None for i in debt["inputs"]] == [True, False, True, True]
    assert cell(build(), "balance", "contract_liab", "2025-03-31")["value"] is None


def test_partial_restatements_cannot_mix_cumulative_versions_or_yoy_bases():
    series = build()
    for key in ("revenue", "net_profit", "op_cash", "capex", "fcf"):
        quarter = cell(series, "quarterly", key, "2025-06-30")
        assert quarter["value"] is None and quarter["missing"] == []
        assert quarter["unreconciled"] == {"2025-03-31": "2026-04-30"}
        assert all(i["value"] is not None for i in quarter["inputs"])
        current = cell(series, "quarterly", key, "2026-03-31")
        assert current["value"] is not None and current["yoy"]["value"] is None
        assert current["yoy"]["base"]["unreconciled"] == quarter["unreconciled"]
    captured = CAPTURES["000858"]
    fin = {k: frame[frame.end_date <= "2026-03-31"] for k, frame in frames(captured).items()}
    cutoff = financial_series(fin, captured["code"], captured["retrieved_at"])
    assert cell(cutoff, "ttm", "revenue", "2026-03-31")["value"] is None
    table = financial_table(frames(captured), {})
    revenue = next(r for r in table if r["id"] == "T.revenue")
    assert "2025-03-31" not in revenue["values"] and "2025-03-31" in revenue["unavailable"]
    with pytest.raises(ValueError, match="更正版本待核对"):
        calculate(table, "Q2收入", "difference", {"ref": "T.revenue", "period": "2025-06-30"},
                  {"ref": "T.revenue", "period": "2025-03-31"})
    normal = build("002648")
    assert all("unreconciled" not in value and "unreconciled" not in value.get("yoy", {}).get("base", {})
               for kind in ("annual", "quarterly", "ttm", "balance")
               for row in normal[kind]["rows"] for value in row["values"].values())


def test_preceding_cumulative_periods_support_the_existing_calculator_and_backfill():
    table = financial_table(frames(CAPTURES["000858"]), {})
    cash = next(row for row in table if row["id"] == "T.op_cash")
    assert {"2025-06-30", "2026-03-31", "2026-06-30", "2026-09-30"} <= cash["values"].keys()
    assert cash["unavailable"].keys() == {"2025-03-31", "2025-09-30"}
    calculated = calculate(table, "Q3经营现金流", "difference", {"ref": "T.op_cash", "period": "2026-09-30"},
                           {"ref": "T.op_cash", "period": "2026-06-30"})
    # Calculations and the reading series now share source precision, not rounded display inputs.
    assert calculated["values"] == {"result": "22.00"}
    assert cell(build(), "quarterly", "op_cash", "2026-09-30")["display"] == "22.00"
    captured = json.loads((ROOT / "tests/data/600519-three-statements.json").read_text())
    old = json.loads((ROOT / "tests/data/since-prior-600519.json").read_text())["tables"]["8"]
    diff = since_prior(old, financial_table(frames(captured), captured["market"]))
    assert diff["backfilled"] == ["2025-03-31", "2026-03-31"] and diff["disclosed"] == []


def test_series_survives_snapshot_but_stays_outside_model_evidence_and_renders_latest_first():
    material = Material.from_snapshot(json.loads(json.dumps(MATERIAL.snapshot())))
    material.extra["gaps"] = []
    prompt = material.prompt_block()
    captured = json.loads((ROOT / "tests/data/600519-three-statements.json").read_text())
    series = financial_series(frames(captured), material.code, "2026-10-26")
    material.extra["series"] = series
    restored = Material.from_snapshot(json.loads(json.dumps(material.snapshot())))
    assert restored.extra["series"] == series and restored.prompt_block() == prompt
    assert "series" not in Material.from_snapshot(MATERIAL.snapshot()).extra
    template = ENV.get_template("_series.html")
    html = template.render(body={"series": build()})
    assert '44.42' in html and '同比 -37.68%' in html
    assert '基期更正版本待核对' in html and '−134.30' not in html and '-134.30' not in html


def test_yoy_sources_show_window_outside_inputs_and_quarter_ttm_formulas():
    series = build()
    before = json.dumps(series, ensure_ascii=False)
    html = ENV.get_template("_series.html").render(body={"series": series})

    # FY2020 is outside the rendered annual columns but still supplies FY2021's growth base.
    assert "同比基期 2020-12-31" in html and "57321059453.15" in html
    assert "基期 2025-03-31：更正版本待核对" in html
    assert json.dumps(series, ensure_ascii=False) == before


def test_yoy_source_missing_and_nonpositive_bases_are_not_replaced_or_hidden():
    captured = json.loads((ROOT / "tests/data/600519-three-statements.json").read_text())
    fin = {k: frame[frame.end_date <= "2023-06-30"] for k, frame in frames(captured).items()}
    series = financial_series(fin, "600519.SH", "2026-10-26")
    html = ENV.get_template("_series.html").render(body={"series": series})
    assert "基期缺少 2020-12-31 的完整输入" in html
    assert "+ cashflow.n_cashflow_act（2022-03-31）：-6876059093.79 元" in html
    assert cell(series, "quarterly", "op_cash", "2023-03-31")["yoy"]["value"] is None


# --- Financial Table Tests ---

def test_missing_financial_token_is_a_source_error(monkeypatch):
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    with pytest.raises(sources.SourceError, match="fina_indicator.*TUSHARE_TOKEN"):
        sources.financials("002648.SZ")


def test_indicators_survive_the_providers_null_statement_type():
    data = FINANCIAL_DATA
    frames_dict = {name: pd.DataFrame(rows) for name, rows in data["financials"].items()}
    rows = {row["id"]: row for row in financial_table(frames_dict, data["market"])}
    expected = {
        "T.revenue_yoy": "-1.21", "T.profit_yoy": "-4.53", "T.core_profit_yoy": "-4.58",
        "T.gross_margin": "91.18", "T.roe": "32.53", "T.debt_ratio": "16.42",
    }
    for key, value in expected.items():
        assert rows[key]["unit"] == "%"
        assert rows[key]["values"]["2025-12-31"] == value
    assert rows["T.revenue"]["label"] == "营业总收入"
    assert rows["T.revenue_yoy"]["label"] == "营业收入同比"
    assert rows["T.revenue"]["values"]["2025-12-31"] == "1720.54"
    assert rows["T.net_profit"]["values"]["2025-12-31"] == "823.20"
    assert rows["T.op_cash"]["values"]["2025-12-31"] == "615.22"
    assert list(rows["T.roe"]["values"]) == ["2023-12-31", "2024-12-31", "2025-12-31", "2026-06-30"]

    frames_dict["indicator"] = frames_dict["indicator"].iloc[:0]
    table = financial_table(frames_dict, data["market"])
    mat = Material(MATERIAL.code, MATERIAL.name, MATERIAL.doc, MATERIAL.pages,
                   MATERIAL.raw_pages, table, data["market"]["trade_date"])
    assert "[T.roe] 加权ROE（%）：缺失" in mat.prompt_block()


def test_three_statement_rows_and_missing_components_from_real_disclosures():
    expected = {
        '002648': {'core_profit': '62.92', 'capex': '26.60', 'fcf': '69.47', 'cash': '74.60',
                   'receivables': '6.63', 'inventory': '51.99', 'contract_liab': '7.11', 'goodwill': '0.44'},
        '600519': {'core_profit': '822.93', 'capex': '31.28', 'fcf': '583.95', 'cash': '516.91',
                   'receivables': '0.03', 'inventory': '614.27', 'contract_liab': '80.07'},
    }
    for code, values in expected.items():
        captured = json.loads((ROOT / f'tests/data/{code}-three-statements.json').read_text())
        frames_dict = {k: pd.DataFrame(v) for k, v in captured['financials'].items()}
        table = {r['id']: r for r in financial_table(frames_dict, captured['market'])}
        for key, value in values.items():
            assert table[f'T.{key}']['values']['2025-12-31'] == value
        assert table['T.interest_debt']['values']['2025-12-31'] == {'002648': '76.45', '600519': '0.44'}[code]
        if code == '600519':
            assert '2025-12-31' not in table['T.goodwill']['values']
        else:
            old = {k: v[v['end_date'] <= '2021-12-31'] for k, v in frames_dict.items()}
            total = next(r for r in financial_table(old, {}) if r['id'] == 'T.interest_debt')
            assert total['values'] == {'2021-12-31': '164.15'}


EXPOSURE = json.loads((ROOT / 'tests/data/external-exposure-20261205.json').read_text())['companies']


def exposure(code):
    captured = EXPOSURE[code]
    return ({k: pd.DataFrame(captured[k]) for k in ('income', 'balance', 'indicator') if k in captured},
            pd.DataFrame(captured['fina_mainbz']))


def test_research_input_rows_from_real_statements_and_blank_interest_stays_blank():
    fin, _ = exposure('002050')
    table = {r['id']: r for r in financial_table(fin, {})}
    assert table['T.other_income']['values']['2025-12-31'] == '3.42'
    assert table['T.credit_impairment']['values']['2025-12-31'] == '0.23'
    assert table['T.asset_impairment']['values']['2025-12-31'] == '-1.23'
    assert table['T.total_share']['values']['2025-03-31'] == '37.32' and table['T.total_share']['values']['2025-06-30'] == '41.47'
    # 287,289,188.19 − 94,628,777.92 + 198,520,383.67 元 (三花 2026 Q3 cumulative)
    assert table['T.fin_exp_other']['exact_values']['2026-09-30'] == '3.9118079394'
    assert table['T.rd_capitalized']['values'] == {}
    huadong, _ = exposure('000963')
    rows = {r['id']: r for r in financial_table(huadong, {})}
    assert rows['T.rd_capitalized']['values']['2026-09-30'] == '23.08' and rows['T.rd_exp']['values']['2025-12-31'] == '17.53'
    assert '2026-03-31' not in rows['T.asset_impairment']['values']  # not disclosed that quarter, not zero
    blank = fin['income'].copy()
    blank.loc[blank['end_date'] == '2026-09-30', 'fin_exp_int_inc'] = None
    mutated = {r['id']: r for r in financial_table({**fin, 'income': blank}, {})}
    assert '2026-09-30' not in mutated['T.fin_exp_other']['values']


def test_share_count_off_by_par_value_stays_blank():
    # 紫金 first releases (update_flag=0) carry 0.1-yuan share capital in yuan: 1/10 of the count.
    fin, _ = exposure('601899')
    table = {r['id']: r for r in financial_table(fin, {})}
    assert table['T.total_share']['values']['2025-09-30'] == '265.78'
    first_release = fin['balance'][~((fin['balance']['end_date'] == '2025-09-30') & (fin['balance']['update_flag'] == '1'))]
    row = next(r for r in financial_table({**fin, 'balance': first_release}, {}) if r['id'] == 'T.total_share')
    assert '2025-09-30' not in row['values'] and '一倍以上' in row['unavailable']['2025-09-30']
    assert row['values']['2025-06-30'] == '265.78'


def test_amount_series_leave_out_share_counts():
    fin, _ = exposure('002050')
    series = financial_series(fin, '002050', '2026-12-05')
    ids = {row['id'] for row in series['balance']['rows']}
    assert 'rd_capitalized' in ids and 'total_share' not in ids
    assert 'fin_exp_other' in {row['id'] for row in series['annual']['rows']}


def test_region_rows_normalize_real_name_variants():
    expected = {'000963': ('2.58', '53.76', '31.79'), '002050': ('42.96', '31.19', '26.96'),
                '601899': ('30.90', '45.28', '19.88')}  # 紫金: 中国大陆 + 其他地区
    for code, (share, overseas, domestic) in expected.items():
        fin, regions = exposure(code)
        rows, gaps = material.region_rows(regions, fin['income'], '2026-12-05', code)
        rows = {r['id']: r for r in rows}
        assert not gaps
        assert (rows['T.overseas_share']['values']['2025-12-31'], rows['T.overseas_margin']['values']['2025-12-31'],
                rows['T.domestic_margin']['values']['2025-12-31']) == (share, overseas, domestic)
        assert rows['T.overseas_share']['source']['api'] == 'fina_mainbz'
    fin, regions = exposure('002050')
    rows, _ = material.region_rows(regions, fin['income'], '2026-12-05', '002050')
    assert list(rows[0]['values']) == ['2023-12-31', '2024-12-31', '2025-06-30', '2025-12-31', '2026-06-30']


def test_region_rows_stay_blank_when_sides_are_ambiguous_or_unannounced():
    fin, regions = exposure('601899')
    latest = regions['end_date'] == '2025-12-31'

    def gaps_for(frame, income=fin['income']):
        rows, gaps = material.region_rows(frame, income, '2026-12-05', '601899')
        values = next((r['values'] for r in rows if r['id'] == 'T.overseas_share'), {})
        return '2025-12-31' in values, ' '.join(gaps)

    renamed = regions.copy()
    renamed.loc[latest & (renamed['bz_item'] == '中国大陆'), 'bz_item'] = '华东'
    assert gaps_for(renamed) == (False, gaps_for(renamed)[1]) and '其他地区' in gaps_for(renamed)[1]
    unknown = regions.copy()
    unknown.loc[latest & (unknown['bz_item'] == '其他地区'), 'bz_item'] = '矿产业务'
    assert gaps_for(unknown)[0] is False and '矿产业务' in gaps_for(unknown)[1]
    total = regions.copy()
    total.loc[latest & (total['bz_item'] == '地区'), 'bz_sales'] *= 1.05
    assert gaps_for(total)[0] is False and '重分类' in gaps_for(total)[1]
    twice = pd.concat([regions, regions[latest & (regions['bz_item'] == '其他地区')].assign(bz_sales=1.0)])
    assert gaps_for(twice)[0] is False and '两个不同版本' in gaps_for(twice)[1]
    adjusted = pd.concat([regions, regions[latest & (regions['bz_item'] == '地区')].assign(bz_item='分部间抵销', bz_sales=-1e9)])
    assert gaps_for(adjusted)[0] is False
    # The annual report is not yet in the income table: no region figure for that period.
    assert gaps_for(regions, fin['income'][fin['income']['end_date'] != '2025-12-31']) == (False, '')
    corrected = fin['income'].copy()
    corrected.loc[corrected['end_date'] == '2025-06-30', 'f_ann_date'] = '2026-08-01'
    assert gaps_for(regions, corrected)[0] is False
    for mixed in ('中国大陆以外地区', '中国大陆及港澳台'):
        renamed = regions.copy()
        renamed.loc[latest & (renamed['bz_item'] == '其他地区'), 'bz_item'] = mixed
        assert gaps_for(renamed)[0] is False and mixed in gaps_for(renamed)[1]


def test_region_rows_count_an_identical_repeated_row_once_and_keep_overseas_connectors():
    fin, regions = exposure('601899')
    latest = regions['end_date'] == '2025-12-31'
    once = {r['id']: r for r in material.region_rows(regions, fin['income'], '2026-12-05', '601899')[0]}
    twice = pd.concat([regions, regions[latest & (regions['bz_item'] == '其他地区')]])
    rows = {r['id']: r for r in material.region_rows(twice, fin['income'], '2026-12-05', '601899')[0]}
    assert rows['T.overseas_share']['values'] == once['T.overseas_share']['values']
    renamed = regions.copy()
    renamed.loc[latest & (renamed['bz_item'] == '其他地区'), 'bz_item'] = '其他国家和地区'
    rows = {r['id']: r for r in material.region_rows(renamed, fin['income'], '2026-12-05', '601899')[0]}
    assert rows['T.overseas_share']['values']['2025-12-31'] == '30.90'


def test_region_rows_set_aside_other_business_and_tushare_plug():
    # 格力 lists 内销/外销-主营业务, 其他业务 and TuShare's 合计特别调整 (= 地区 − items) beside 地区.
    fin, regions = exposure('000651')
    latest = regions['end_date'] == '2025-12-31'

    def share(frame):
        rows, gaps = material.region_rows(frame, fin['income'], '2026-12-05', '000651')
        return next((r['values'] for r in rows if r['id'] == 'T.overseas_share'), {}).get('2025-12-31'), ' '.join(gaps)

    assert share(regions) == ('17.80', '')
    # 其他业务 counts toward the total: dropping it leaves a 9.7% hole that blanks the period.
    assert share(regions[~(latest & (regions['bz_item'] == '其他业务'))])[0] is None
    # The plug cannot be checked without the total it balances.
    assert '无法核对' in share(regions[~(latest & (regions['bz_item'] == '地区'))])[1]


def test_region_rows_are_not_forecast_or_trigger_metrics():
    fin, regions = exposure('002050')
    table = financial_table(fin, {}) + material.region_rows(regions, fin['income'], '2026-12-05', '002050')[0]
    period = forecasts.next_period(forecasts.base_period(table))
    forecast = {'metric': 'T.overseas_share', 'period': period, 'low': 30, 'high': 35, 'confidence': 75}
    assert any('T.overseas_share' not in p and p.startswith('forecast.metric') for p in forecasts.problems(forecast, table))
    assert not forecasts.problems({**forecast, 'metric': 'T.other_income'}, table)
    trigger = {'metric': 'T.domestic_margin', 'period': period, 'op': '>=', 'value': 30}
    assert any(p.startswith('stance.add_trigger.metric') for p in stance.trigger_problems(trigger, table))


def test_ownership_line_is_shown_only_when_recorded():
    def material_with(**extra):
        return Material(MATERIAL.code, MATERIAL.name, MATERIAL.doc, MATERIAL.pages, MATERIAL.raw_pages,
                        MATERIAL.table, MATERIAL.market_date, {'gaps': [], **extra})

    plain = material_with().prompt_block()
    mat = material_with(ownership=EXPOSURE['601899']['ownership'])
    block = mat.prompt_block()
    assert '实际控制人：福建省上杭县财政局，企业性质：地方国企' in block and '实际控制人' not in plain
    assert block.replace(block.splitlines()[1] + '\n', '', 1) == plain
    assert Material.from_snapshot(mat.snapshot()).prompt_block() == block
