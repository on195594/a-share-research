"""Screen factors, ranking and simulated returns on real TuShare data captured 2026-10-24.

Factor inputs were checked against the 2025 annual reports: 格力电器 扣非净利润 27,706,292,436.94
(p7), 经营现金流 46,383,114,754.02 (p7), 净利润 28,862,746,016.16 (p88); 卫星化学 6,291,539,606.92
(p8), 9,606,885,402.76 (p8), 5,305,340,636.39 (p71).
"""

from collections import Counter
import copy
import json
import math
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from a_share_research import batches, db, screening, screening_factors, service
from a_share_research.batches import NEW_RULE, small_rule
from support import offline_scoring
from support.batches import LARGE_RULE as RULE, groups as tracked_groups, ranked_groups
from a_share_research.screening_factors import (
    cycle_peak, liquidity_mask, market_cap_mask, market_filters, pick, rank_candidates,
)

DATA = Path(__file__).parent / "data"
FIN = json.loads((DATA / "screen-financials.json").read_text())
ROWS = json.loads((DATA / "screen-rows.json").read_text())
PRICES = json.loads((DATA / "screen-prices.json").read_text())


def frames(code: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    company = FIN["companies"][code]
    return tuple(pd.DataFrame(company[k]) for k in ("indicator", "income", "cashflow"))


def test_factors_match_hand_calculation():
    # Expected values computed independently from the raw rows. 卫星化学: ROE (19.7104+21.6969+20.0605)/3; cash 28,193,673,736.13 / 16,151,053,615.02;
    # growth (6,291,539,606.92 / 3,044,182,919.30)^(1/3) − 1 over 2022→2025.
    out = screening.factors(*frames("002648.SZ"), FIN["as_of"])
    assert out["status"] == "ok" and out["years"] == ["2022", "2023", "2024", "2025"]
    assert out["roe"] == pytest.approx(20.48927, abs=1e-5)
    assert out["cash"] == pytest.approx(1.745624, abs=1e-6)
    assert out["growth"] == pytest.approx(0.273783, abs=1e-6)
    # 格力电器: cash 132,150,791,678.85 / 88,952,838,217.10; growth (27,706.29 / 23,986.25)^(1/3) − 1.
    out = screening.factors(*frames("000651.SZ"), FIN["as_of"])
    assert out["roe"] == pytest.approx(23.01787, abs=1e-5)
    assert out["cash"] == pytest.approx(1.485628, abs=1e-6)
    assert out["growth"] == pytest.approx(0.049233, abs=1e-6)


@pytest.mark.parametrize("fault", ["business", "html", "missing_data", "defect", "recover"])
def test_company_fetch_distinguishes_upstream_failures_from_defects(monkeypatch, fault):
    import httpx
    from a_share_research import market
    from a_share_research.core.providers.tushare_common import checked_client

    code = "002648.SZ"
    calls, waits = [], []
    monkeypatch.setattr(market.time, "sleep", waits.append)

    def reply(req):
        calls.append(req.url.path)
        if fault == "defect":
            raise TypeError("internal defect")
        if fault == "business":
            return httpx.Response(200, json={"code": -1, "msg": "timeout fixture-secret"})
        if fault == "html":
            return httpx.Response(200, text="<html>fixture-secret</html>")
        if fault == "missing_data":
            return httpx.Response(200, json={"code": 0})
        if len(calls) == 1:
            return httpx.Response(502)
        # Replay the real indicator after the transient error.
        indicator = frames(code)[0]
        return httpx.Response(200, json={"code": 0, "data": {"fields": list(indicator), "items": json.loads(indicator.to_json(orient="values"))}})

    def fetch(api, fields=None):
        if api == "fina_indicator":
            return market.retrying_query(client, api, ts_code=code, end_date=FIN["as_of"], fields=fields)
        if api == "fina_audit":
            return pd.DataFrame([dict(end_date="20251231", ann_date="20260324", audit_result=screening.STANDARD_AUDIT)])
        return frames(code)[1 if api == "income" else 2]

    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        client = checked_client("fixture-secret", http_client=http, limiter=None)
        if fault == "defect":
            with pytest.raises(TypeError, match="internal defect"):
                screening.evaluate_company({"pe": 10}, FIN["as_of"], fetch)
        else:
            result = screening.evaluate_company({"pe": 10}, FIN["as_of"], fetch)
            if fault == "recover":
                assert result["status"] == "ok"
            else:
                assert result["status"] == "gap" and "fina_indicator" in result["reason"]
                assert "fixture-secret" not in result["reason"]
    assert len(calls) == (2 if fault == "recover" else 1)
    assert waits == ([1] if fault == "recover" else [])


def test_only_reports_announced_by_the_screen_date_count():
    # On 2026-03-01 the 2025 annual report (announced 2026-03-24) was not yet public.
    out = screening.factors(*frames("002648.SZ"), "20260301")
    assert out["years"] == ["2021", "2022", "2023", "2024"]


def test_scores_reproduce_the_live_screen():
    rows = [{k: r[k] for k in r if k != "score"} for r in ROWS["rows"]]
    ranked = screening_factors.score(rows)
    expected = {r["code"]: r["score"] for r in ROWS["rows"]}
    assert all(r["score"] == pytest.approx(expected[r["code"]]) for r in ranked)
    assert {r["group_size"] for r in ranked if r["industry"] == "食品饮料"} == {26}
    picked = screening_factors.pick(ranked, 5, 2)  # two industries capped at two each
    assert len(picked) == 4 and max(sum(p["industry"] == i for p in picked) for i in ("食品饮料", "家用电器")) == 2


def test_percentiles_average_ties():
    pe = ROWS["rows"][0]["pe"]
    tied = screening_factors.percentiles([pe, pe])
    assert tied == [0.5, 0.5] and screening_factors.percentiles([pe]) == [0.5]


def test_group_return_uses_adjusted_prices_and_cash_seats():
    entry, mark = PRICES["entry"], PRICES["mark"]
    codes = list(entry["prices"])
    # 601600 went ex-dividend after entry (factor 1.108 → 1.1447); adjusted ratio counts the dividend.
    assert batches.group_return(entry, mark, codes, 5, 0.002) == pytest.approx(-0.056287, abs=1e-5)
    # Two filled seats out of five: the empty seats stay at 1.0.
    two = batches.group_return(entry, mark, codes[:2], 5, 0.002)
    assert two == pytest.approx((24.9 / 25.28 + 39.43 / 44.67 + 3) / 5 * 0.998 - 1)
    unfilled = {**entry, "prices": {**entry["prices"], codes[0]: {"filled": False, "reason": "入场日停牌或无行情"}}}
    assert batches.group_return(unfilled, mark, codes[:1], 1, 0) == 0


def test_returns_compare_groups_with_benchmarks():
    batch = {"entry": PRICES["entry"], "marks": {"latest": PRICES["mark"]}, "rule": RULE,
             "groups": tracked_groups([{"code": c} for c in PRICES["entry"]["prices"]],
                                      l5=list(PRICES["entry"]["prices"]), q5=list(PRICES["entry"]["prices"]))}
    out = screening.returns(batch)
    assert out["date"] == "20261023"
    assert out["values"]["L5"] == out["values"]["Q5"] == out["values"]["Q20"]
    assert out["values"]["H00906.CSI"] == pytest.approx(6660.1741 / 6705.857443967639 - 1)


def test_horizon_dates_clamp_to_month_end():
    assert screening._months_after("20260831", 6) == "20270228"
    assert screening._months_after("20261023", -36) == "20231023"



# TuShare income for 002102.SZ FY2023, captured 2026-10-25: the restatement keeps the original ann_date,
# both rows carry update_flag 1, and only f_ann_date tells them apart.
RESTATED = pd.DataFrame([
    {"ann_date": "20240419", "f_ann_date": "20260429", "end_date": "20231231", "report_type": "1",
     "n_income": 248361059.72, "update_flag": "1"},
    {"ann_date": "20240419", "f_ann_date": "20240419", "end_date": "20231231", "report_type": "1",
     "n_income": 269479234.80, "update_flag": "1"},
])


def test_restated_statement_is_used_only_after_it_was_announced():
    pick = lambda as_of: screening_factors.annual_rows(screening_factors.announced_by(RESTATED, as_of), consolidated=True)
    assert pick("20260430").loc["20231231", "n_income"] == 248361059.72
    assert pick("20250430").loc["20231231", "n_income"] == 269479234.80


def test_windfall_flag_needs_both_a_profit_jump_and_a_low_multiple():
    # Factor values of the 2026-10 batch (as of 2026-10-23).
    assert screening_factors.windfall({"growth": 1.5721894490314785, "pe": 8.3101}) == {"min_growth": 0.5, "max_pe": 10}  # 株冶集团
    assert screening_factors.windfall({"growth": 0.27378284819584753, "pe": 7.9025}) is None  # 卫星化学: low PE, modest growth
    assert screening_factors.windfall({"growth": 0.7764, "pe": 16.2376}) is None  # 燕京啤酒: jump at a normal multiple


def test_returns_use_frozen_groups_and_never_derive_extra_groups_from_h1_metadata():
    codes = list(PRICES["entry"]["prices"])
    groups = tracked_groups([{"code": code} for code in codes], l5=codes, q5=codes)
    batch = {"entry": PRICES["entry"], "marks": {"latest": PRICES["mark"]}, "rule": RULE,
             "groups": groups | ranked_groups(codes), "h1_meta": {"order": codes}}
    half = len(codes) // 2
    assert offline_scoring.load().ranking_halves(batch) == (codes[:half], codes[-half:])
    out = screening.returns(batch)["values"]
    assert out["TOP"] == pytest.approx(batches.group_return(PRICES["entry"], PRICES["mark"], codes[:half], half, 0.002))
    assert out["BOTTOM"] == pytest.approx(batches.group_return(PRICES["entry"], PRICES["mark"], codes[-half:], half, 0.002))
    unranked = screening.returns(batch | {"groups": groups})["values"]
    assert "TOP" not in unranked and "BOTTOM" not in unranked


def test_tracked_group_rejects_invalid_seats_and_duplicate_company_codes():
    # Variants of one captured tradeable code, including its six-digit alias.
    code = next(iter(PRICES["entry"]["prices"]))
    key = code[:6]
    valid = {"codes": [code], "seats": 1}
    assert batches.TrackedGroup.model_validate(valid).codes == [code]
    for invalid in (
        {"codes": [key, code], "seats": 2},
        valid | {"seats": 0},
        valid | {"seats": True},
        valid | {"codes": [code, "invalid"]},
        valid | {"unexpected": 1},
    ):
        with pytest.raises(ValidationError):
            batches.TrackedGroup.model_validate(invalid)


# --- Small-Cap Screening Tests ---

CAPTURED_SMALL = json.loads((DATA / "screen-small-rows.json").read_text())
SMALL_RULE_OBJ = small_rule(NEW_RULE)


def _codes(rows):
    return [r["code"] for r in rows]


def test_small_units_include_30_yi_floor_and_exclude_100_yi_ceiling():
    low, high = 30e8 / 1e4, 100e8 / 1e4
    values = pd.Series([math.nextafter(low, -math.inf), low,
                        math.nextafter(high, -math.inf), high])
    assert market_cap_mask(values, SMALL_RULE_OBJ).tolist() == [False, True, True, False]
    assert market_cap_mask(values, RULE).tolist() == [False, False, False, True]


def test_small_liquidity_3000_wan_is_inclusive_in_tushare_thousands():
    boundary = 3000e4 / 1e3
    values = pd.Series([math.nextafter(boundary, -math.inf), boundary,
                        math.nextafter(boundary, math.inf), 1e8 / 1e3])
    assert liquidity_mask(values, SMALL_RULE_OBJ).tolist() == [False, True, True, True]
    assert liquidity_mask(values, RULE).tolist() == [False, False, False, True]


def test_real_market_rows_stay_in_separate_pools():
    frame = pd.DataFrame(CAPTURED_SMALL["large_market_rows"] + CAPTURED_SMALL["small_market_rows"])
    args = (frame, set(CAPTURED_SMALL["suspended"]), CAPTURED_SMALL["as_of"])
    large, large_funnel, _ = market_filters(*args, RULE)
    small, small_funnel, _ = market_filters(*args, SMALL_RULE_OBJ)
    assert set(large.ts_code) == {r["ts_code"] for r in CAPTURED_SMALL["large_market_rows"]}
    assert set(small.ts_code) == {r["ts_code"] for r in CAPTURED_SMALL["small_market_rows"]}
    assert set(large.ts_code).isdisjoint(small.ts_code)
    assert large_funnel["listed"] == small_funnel["listed"] == len(frame)
    assert large_funnel["after_industry_mapping"] == len(large)
    assert small_funnel["after_industry_mapping"] == len(small)


def test_frozen_v11_rankings_and_candidates_are_unchanged():
    rows = copy.deepcopy(CAPTURED_SMALL["large_companies"])
    before = copy.deepcopy(rows)
    ranked = screening_factors.score(copy.deepcopy(rows), RULE)
    assert [{"code": r["code"], "score": r["score"]} for r in ranked] == CAPTURED_SMALL["frozen_large_ranked"]
    assert rows == before
    live = json.loads((DATA / "screen-rows.json").read_text())["rows"]
    ranked = screening_factors.score([dict(r) for r in live], RULE)
    assert _codes(ranked) == _codes(live)
    assert [r["score"] for r in ranked] == [r["score"] for r in live]


def test_small_ranks_are_local_and_do_not_change_large_ranks():
    small_rows = copy.deepcopy(CAPTURED_SMALL["small_companies"])
    large_rows = copy.deepcopy(CAPTURED_SMALL["large_companies"])
    small, _ = rank_candidates(small_rows, SMALL_RULE_OBJ)
    large, _ = rank_candidates(large_rows, NEW_RULE)
    assert [{"code": r["code"], "score": r["score"]} for r in large] == CAPTURED_SMALL["frozen_large_ranked"]
    counts = Counter(r["industry"] for r in small_rows)
    assert all(r["group_size"] == counts[r["industry"]] for r in small)
    assert all(r["small_group"] == (counts[r["industry"]] < 10) for r in small)
    combined = {r["code"]: r for r in screening_factors.score(small_rows + large_rows, NEW_RULE)}
    assert any(r["score"] != combined[r["code"]]["score"] for r in small)


def test_large_cap_trap_stays_in_universe_outside_ranks_and_seats():
    # Frozen factors of 株冶集团, selected in batch 3 (2026-11-30).
    trap = dict(code="600961.SH", industry="有色金属", status="ok", roe=26.540833333333335, cash=1.4197303840748503,
                growth=1.5721894490314785, pe=6.5594)
    rows = CAPTURED_SMALL["large_companies"]
    clean, expected = rank_candidates(rows, NEW_RULE)
    universe, selected = rank_candidates(rows + [trap], NEW_RULE)
    assert universe == clean + [trap | {"windfall": NEW_RULE["windfall_flag"]}]
    assert selected == expected
    assert rank_candidates([trap], NEW_RULE) == (universe[-1:], [])


def test_small_cap_trap_participates_in_percentiles_but_takes_no_seat():
    # Frozen factors of 焦作万方, an S10 seat in batch 3 (2026-11-30).
    trap = dict(code="000612.SZ", industry="有色金属", status="ok", roe=12.341433333333333, cash=1.2489089290009605,
                growth=0.6309412736423259, pe=5.1149)
    rows = CAPTURED_SMALL["small_companies"] + [trap]
    ranked, selected = rank_candidates(rows, SMALL_RULE_OBJ)
    expected = screening_factors.score(copy.deepcopy(rows), SMALL_RULE_OBJ | {"version": "screen-v1.5"})
    assert [(r["code"], r["score"]) for r in ranked] == [(r["code"], r["score"]) for r in expected]
    assert next(r for r in ranked if r["code"] == trap["code"])["windfall"] == NEW_RULE["windfall_flag"]
    assert trap["code"] in _codes(pick(expected, 10, 2))
    assert _codes(selected) == _codes(pick([r for r in expected if r["code"] != trap["code"]], 10, 2))
    assert len(selected) == 10 and max(Counter(r["industry"] for r in selected).values()) == 2
    assert rank_candidates([trap], SMALL_RULE_OBJ)[1] == []


def test_historical_small_pool_score_keeps_industry_percentiles():
    rows = copy.deepcopy(CAPTURED_SMALL["small_companies"])
    ranked = screening_factors.score(rows, RULE | {"min_group": 1})
    assert [{"code": r["code"], "score": r["score"]} for r in ranked] == CAPTURED_SMALL["frozen_small_ranked"]


def test_two_member_industry_uses_all_rankable_rows_in_its_pool():
    # Fictional two-company industry. Its leader lags all ten members of the second industry.
    companies = [dict(code=f"{i:06d}", industry="煤炭" if i < 2 else "交通运输",
                      roe=4 + i, cash=0.2 + i, growth=-0.486 + i * 0.01, pe=27 - i,
                      status="ok") for i in range(12)]
    companies.append(dict(code="999999", industry="煤炭", status="gap"))
    legacy = SMALL_RULE_OBJ | {"min_group": 1}
    old = screening_factors.score([dict(r) for r in companies if r["status"] == "ok"], legacy)
    assert next(r for r in old if r["code"] == "000001")["score"] == 1.0
    ranked, s10 = rank_candidates(companies, SMALL_RULE_OBJ)
    rows = {r["code"]: r for r in ranked}
    leader = rows["000001"]
    assert leader["small_group"] and leader["group_size"] == 2
    assert [leader[f"{k}_pct"] for k in ("roe", "cash", "growth", "pe")] == [1 / 11] * 4
    assert leader["score"] == pytest.approx(1 / 11)
    assert ranked[0]["code"] == s10[0]["code"] == "000011"
    # Exactly min_group members keep industry percentiles: the weakest is 0, not 2/11.
    assert rows["000002"]["group_size"] == 10 and not rows["000002"]["small_group"]
    assert rows["000002"]["score"] == 0


@pytest.mark.parametrize(("industry", "profits", "pe_pct", "expected"), [
    ("煤炭", [1, 3, 2, 4], math.nextafter(.5, 1), True),
    ("建筑材料", [1, 4, 2, 4], 1, True),
    ("钢铁", [5, 2, 3, 4], 1, False),
    ("基础化工", [1, 2, 3, 4], .5, False),
    ("有色金属", [1, 2, 3, 4], .4, False),
    ("家用电器", [1, 2, 3, 4], 1, False),
])
def test_cycle_peak_requires_cyclical_industry_four_year_high_and_cheap_pe(industry, profits, pe_pct, expected):
    assert cycle_peak(dict(industry=industry, profit_dedt=profits, pe_pct=pe_pct), NEW_RULE) is expected


def _forbid_network(monkeypatch):
    import socket
    monkeypatch.setattr(socket.socket, 'connect', lambda *a, **k: pytest.fail('network forbidden'))


def test_queued_batch_uses_saved_rule_through_screen(tmp_path, monkeypatch):
    _forbid_network(monkeypatch)
    worker = db.migrate_database(tmp_path / 'app.db')
    codes = [f'{i:06d}.SZ' for i in (1, 2, 3, 4)]
    monkeypatch.setitem(NEW_RULE, 'weights', {'roe': 1.0, 'cash': 0.0, 'growth': 0.0, 'pe': 0.0})
    monkeypatch.setitem(NEW_RULE, 'momentum_days', 2)
    service.create_batch(worker, 'frozen-rule-replay')
    saved = json.loads(worker.execute('SELECT rule FROM batches').fetchone()[0])
    monkeypatch.setitem(NEW_RULE, 'min_total_mv_yi', 200)
    monkeypatch.setitem(NEW_RULE, 'q20_per_industry', 1)
    monkeypatch.setitem(NEW_RULE, 'picks', 1)
    monkeypatch.setitem(NEW_RULE, 'weights', {'roe': 0.0, 'cash': 0.0, 'growth': 0.0, 'pe': 1.0})
    monkeypatch.setitem(NEW_RULE, 'windfall_flag', {'min_growth': .9, 'max_pe': 10})
    monkeypatch.setitem(NEW_RULE, 'momentum_days', 100)

    class Replay:
        def query(self, api, **params):
            if api == 'stock_basic':
                return pd.DataFrame([{'ts_code': c, 'name': c, 'industry': 'industrial', 'market': '主板',
                                      'list_date': '20100101'} for c in codes])
            if api == 'daily_basic':
                return pd.DataFrame([{'ts_code': c, 'close': 10, 'pe_ttm': 7 + i,
                                      'total_mv': (50 if c == codes[-1] else 150) * 10000} for i, c in enumerate(codes)])
            if api == 'suspend_d':
                return pd.DataFrame(columns=['ts_code'])
            if api == 'index_member_all':
                return pd.DataFrame([{'ts_code': c, 'l1_name': '煤炭'} for c in codes])
            if api == 'daily':
                return pd.DataFrame([{'ts_code': c, 'amount': 200000} for c in codes])
            if api == 'fina_indicator':
                return pd.DataFrame([{'synthetic': 1}])
            if api in ('income', 'cashflow'):
                return pd.DataFrame()
            raise AssertionError(api)

    monkeypatch.setattr(screening.market, 'client', lambda: Replay())
    monkeypatch.setattr(screening, 'latest_session', lambda pro: '20261103')
    monkeypatch.setattr(screening.market, 'trade_days', lambda *a: ['20261102', '20261103'])
    monkeypatch.setattr(screening, 'indicator_check', lambda *a: {'status': 'ok'})
    monkeypatch.setattr(
        screening, 'evaluate',
        lambda base, *a: base | {'status': 'ok', 'roe': float(codes.index(base['code'])),
                                 'cash': 1., 'growth': .5 if base['code'] == codes[1] else .4,
                                 'profit_dedt': [1., 2., 3., 4.]},
    )
    seen = []

    def momentum(pro, as_of, selected, rule=None):
        seen.append(copy.deepcopy(rule if rule is not None else RULE))
        return {c: {'return_60d': 0.0, 'drawdown': False} for c in selected}

    monkeypatch.setattr(screening, 'momentum', momentum)
    assert screening.tick(worker)
    batch = screening.load(worker.execute('SELECT * FROM batches').fetchone())
    assert batch['status'] == 'frozen' and batch['rule'] == saved == seen[0]
    assert batch['marks'] is None and batch['h1_meta'] is None
    assert set(batch['groups']) == {'Q20', 'S10'}
    assert [r['code'] for r in batch['groups']['S10']['candidates']] == codes[-1:]
    assert batch['universe']['small']['rows'][0]['code'] == codes[-1]
    assert worker.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
    assert '生效政策尚未启用' in batch['universe']['research_gaps'][0]
    assert [r['code'] for r in batch['groups']['Q20']['candidates']] == [codes[2], codes[0]]
    assert batch['groups']['Q20']['codes'] == [codes[2], codes[0]] and batch['groups']['S10']['codes'] == codes[-1:]
    assert [r['code'] for r in batch['universe']['rows'] if r['windfall'] == saved['windfall_flag']] == [codes[1]]
    assert {r['code'] for r in batch['groups']['Q20']['candidates'] if r['cycle_peak']} == {codes[0]}
    assert batch['groups']['S10']['candidates'][0]['cycle_peak'] is False

    worker.close()


@pytest.mark.parametrize('change', [
    {'version': 'screen-v99'}, {'industry': 'other'}, {'windfall_flag': None},
])
def test_unsupported_or_incomplete_rules_fail_before_market_calls(monkeypatch, change):
    _forbid_network(monkeypatch)
    rule = copy.deepcopy(NEW_RULE)
    for key, value in change.items():
        if value is None:
            rule.pop(key)
        else:
            rule[key] = value
    monkeypatch.setattr(screening.market, 'client', lambda: pytest.fail('market must not be called'))
    with pytest.raises(screening.ScreenError):
        screening.screen(rule=rule)


def test_legacy_rule_without_warning_and_momentum_settings(monkeypatch):
    _forbid_network(monkeypatch)
    legacy = copy.deepcopy(RULE)
    legacy['version'] = 'screen-v1'
    for key in ('windfall_flag', 'momentum_days', 'drawdown_flag'):
        legacy.pop(key)
    assert screening_factors.windfall({'growth': .5, 'pe': 9}, legacy) is None
    with pytest.raises(screening.ScreenError):
        screening.screen(legacy)
