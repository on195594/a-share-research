"""Monitor decisions on real fixture positions and controlled price and policy variants."""
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from a_share_research import market
from a_share_research.core.providers import tushare_fundamentals
from a_share_research.policy import models, portfolio_scenario, position_size
from a_share_research.policy.domain import PriceQuote
from policy.helpers import snapshot, stock


INDUSTRY_CACHE = Path("unused-industry-cache.json")
SUNDAY = datetime.fromisoformat("2026-12-06T10:00:00+08:00")
FRIDAY = "2026-12-04"


def _friday_quote(price, quote_time="15:00:03"):
    return PriceQuote(price=price, quote_date=FRIDAY, quote_time=quote_time, source="sina", previous_close=100,
                      industry_change_pct=0, industry_source="sina.industry_mean", industry_as_of=f"{FRIDAY}T{quote_time}+08:00")


def _session_snapshot(quote, *, now=SUNDAY, quote_day=FRIDAY, l3_status="not_triggered", l3_action="review"):
    position = stock(shares=500)
    condition, = position.analysis.l3_conditions
    condition.status, condition.action_level = l3_status, l3_action
    return snapshot([position], now=now, quote_day=date.fromisoformat(quote_day), quotes={"600036": quote},
                    ledger_cash=950000).model_dump()


def test_five_holding_risk_and_due_reviews(five_holdings):
    data = five_holdings
    positions = []
    for row in data["holdings"]:
        # Synthetic 35-yuan mark keeps the captured five lots affordable and all five risks above 2%.
        alert = dict(level="yellow", category="unverified", reason_code="technical_review", reason="fixture",
                     opened_at="2026-10-27", updated_at="2026-10-28", review_due="2026-11-01")
        positions.append(stock(row["code"], row["shares"], price=35, alerts=[alert] if row.get("review_due") else []))
    cash = Decimal(str(data["portfolio_value"])) - sum(35 * p.cycle.shares for p in positions)
    result = snapshot(positions, ledger_cash=cash)
    assert result.data_status == "complete" and result.review_status == "review_required"
    assert result.action_status == "review_candidate" and not result.requires_user_confirmation
    assert result.manifest["active_holdings"] == 5 and result.manifest["writes"] is False
    assert {(s.code, s.reason_code) for s in result.escalations} == {
        ("603606", "alert_review_due"), ("002050", "alert_review_due"), (None, "risk_budget_exceeded"),
        *((p.cycle.code, "risk_budget_exceeded") for p in positions)}


@pytest.mark.parametrize(("framework", "price", "reached"), [
    ("A通用", "124.99", False), ("A通用", 125, True), ("E消费", "124.99", False), ("E消费", 125, True),
    ("F科技", "124.99", False), ("F科技", 125, True), ("B银行", 125, False), ("D公用", 125, False)])
def test_tier_review_price_entrance(framework, price, reached):
    position = stock(framework=framework)
    quote = PriceQuote(price=price, previous_close=price, quote_date="2026-11-02", quote_time="15:00:00",
                       source="fixture", industry_change_pct=0)
    result = snapshot([position], quotes={"600036": quote}, ledger_cash=300000)
    assert [s.reason_code for s in result.escalations] == (["tier_review_due"] if reached else [])
    assert result.action_status == ("review_candidate" if reached else "no_action")
    assert result.requires_user_confirmation is False


@pytest.mark.parametrize(
    "case",
    [
        "failed_cache",
        "cap",
        "holdings_cap",
        "missing_close",
        "stale_member",
        "invalid_time",
    ],
)
def test_monitor_industry_unavailable_stays_within_bounded_requests(
    case, monkeypatch
) -> None:
    failed_cache = case == "failed_cache"

    class FakeProvider:
        def __init__(self, cache_path):
            self.cache_path = cache_path

        def read_cached_industry_map(self):
            return SimpleNamespace(
                status="failed" if failed_cache else "ok",
                value=None if failed_cache else {"600036": "bank", "600000": "bank"},
            )

    monkeypatch.setattr(tushare_fundamentals, "TushareFundamentalsProvider", FakeProvider)
    if case in {"cap", "holdings_cap"}:
        monkeypatch.setattr(market, "_MONITOR_SYMBOL_LIMIT", 1)
    calls = []

    def fetch(codes):
        calls.append(codes)
        return {
            code: market.PriceQuote(
                100.0,
                "2000-01-01"
                if case == "stale_member" and code == "600000"
                else datetime.now(market.SHANGHAI).date().isoformat(),
                "invalid"
                if case == "invalid_time" and code == "600000"
                else "10:00:00",
                source="sina", suspended=False,
                previous_close=None if case == "missing_close" and code == "600000" else 100.0,
            )
            for code in codes
        }

    monkeypatch.setattr(
        market, "fetch_current_price_quotes", fetch
    )
    codes = ["600036", "600000"] if case == "holdings_cap" else ["600036"]
    quotes, industry_result = market.fetch_monitor_price_quotes(codes, INDUSTRY_CACHE)

    if case == "holdings_cap":
        assert calls == []
        assert quotes == dict.fromkeys(codes)
        assert industry_result is None
    else:
        expanded = case in {"missing_close", "stale_member", "invalid_time"}
        assert calls == [["600000", "600036"] if expanded else ["600036"]]
        quote = quotes["600036"]
        assert quote is not None
        assert quote.industry_change_pct is None
        assert quote.industry_source is None
        assert quote.industry_as_of is None
        assert industry_result is not None


def test_failed_cached_industry_states_never_network_or_write(tmp_path, monkeypatch) -> None:
    before = set(tmp_path.iterdir())
    class FakeProvider:
        def __init__(self, cache_path):
            self.cache_path = cache_path

        def read_cached_industry_map(self):
            return SimpleNamespace(status="failed", value=None, error_code="CACHE_MISSING")

        def fetch_industry_map(self):
            pytest.fail("cache-only consumer must not use network API")

    monkeypatch.setattr(tushare_fundamentals, "TushareFundamentalsProvider", FakeProvider)
    monkeypatch.setattr(market, "fetch_current_price_quotes", dict.fromkeys)

    _, result = market.fetch_monitor_price_quotes(["600036"], INDUSTRY_CACHE)

    assert result.status == "failed"
    assert result.error_code == "CACHE_MISSING"
    assert set(tmp_path.iterdir()) == before


def test_weekend_prior_close_restores_risk_view_without_clean_gate() -> None:
    payload = _session_snapshot(_friday_quote(100))

    assert payload["data_status"] == "complete" and payload["valuation_status"] == "exact"
    assert payload["holdings"][0]["quote"]["status"] == "prior_close"
    assert payload["quote_coverage"]["complete"] is True
    assert payload["review_status"] == "review_required"
    assert payload["action_status"] == "review_candidate"
    assert payload["stop_reason"] is None and payload["manifest"]["stop_reason"] is None
    account = payload["account"]
    assert account["denominator_status"] == "explicit" and account["denominator_requires_review"] is False
    assert account["total_stop_risk"] == pytest.approx(500 * 20)
    snapshot = models.MonitorSnapshot.model_validate(payload)
    sizing = position_size.size(snapshot, "600900", 50.0, "A")
    assert sizing["max_shares"] > 0 and sizing["portfolio_value"] == 1_000_000
    scenario = portfolio_scenario.compare(snapshot, {"600036": 100}, fees=5.0)
    assert scenario["after"]["total_stop_risk"] == pytest.approx(400 * 20)


def test_weekend_close_below_second_stop_waits_for_the_session() -> None:
    payload = _session_snapshot(_friday_quote(79))

    assert any(item["reason_code"] == "price_stop_2" and item["candidate"] == "trade"
               for item in payload["escalations"])
    assert payload["action_status"] == "review_candidate"
    assert payload["requires_user_confirmation"] is False
    assert payload["stop_reason"] is None


@pytest.mark.parametrize("now, action", [
    (SUNDAY, "review_candidate"),
    (datetime.fromisoformat(f"{FRIDAY}T15:30:00+08:00"), "trade_candidate"),
])
def test_closed_market_never_forms_a_trade_candidate(now, action) -> None:
    payload = _session_snapshot(_friday_quote(100), now=now,
                                l3_status="triggered", l3_action="exit")

    assert payload["data_status"] == "complete"
    assert [(item["reason_code"], item["candidate"]) for item in payload["escalations"]] == [("l3_candidate", "trade")]
    assert payload["action_status"] == action
    assert payload["requires_user_confirmation"] is (action == "trade_candidate")
    assert models.MonitorSnapshot.model_validate(payload).action_status == action
    if now == SUNDAY:
        with pytest.raises(ValueError, match="交易候选"):
            models.MonitorSnapshot.model_validate(payload | {"action_status": "trade_candidate",
                                                              "requires_user_confirmation": True})


@pytest.mark.parametrize("now, quote_day, quote_time, status", [
    # Sunday capture of an unfinished Friday session.
    (SUNDAY, FRIDAY, "14:30:00", "unavailable"),
    # Monday after the open: Friday's close is no longer the current session.
    (datetime.fromisoformat("2026-12-07T10:00:00+08:00"), "2026-12-07", "15:00:03", "stale"),
])
def test_prior_session_rejects_unfinished_or_superseded_quotes(
    now, quote_day, quote_time, status
) -> None:
    payload = _session_snapshot(_friday_quote(100, quote_time),
                                now=now, quote_day=quote_day)

    assert payload["holdings"][0]["quote"]["status"] == status
    assert payload["holdings"][0]["quote"]["price"] is None
    assert any(item["reason_code"] == "quote_gap" for item in payload["escalations"])
    assert payload["review_status"] in {"review_required", "blocked"}
    assert payload["stop_reason"] is None


def test_prior_session_industry_mean_counts_only_closes(monkeypatch) -> None:
    class FakeProvider:
        def __init__(self, cache_path):
            pass

        def read_cached_industry_map(self):
            return SimpleNamespace(status="ok", value={"600036": "fixture", "600000": "fixture"})

    monkeypatch.setattr(tushare_fundamentals, "TushareFundamentalsProvider", FakeProvider)
    # 600000 stopped trading at 14:30 on Friday; its +10% is no close and must not enter the mean.
    monkeypatch.setattr(market, "fetch_current_price_quotes", lambda codes: {
        "600036": market.PriceQuote(100.0, FRIDAY, "15:00:03", "sina", suspended=False, previous_close=100.0),
        "600000": market.PriceQuote(110.0, FRIDAY, "14:30:00", "sina", suspended=False, previous_close=100.0),
    })
    quotes, _ = market.fetch_monitor_price_quotes(["600036"], INDUSTRY_CACHE, quote_day=FRIDAY)
    assert quotes["600036"].industry_change_pct is None
