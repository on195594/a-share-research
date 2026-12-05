import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from a_share_research.policy import holdings_check
from a_share_research.policy.v0 import commands_holdings, market_quotes, risk_gates
from policy_v0.helpers import seed_position

CST = timezone(timedelta(hours=8))


def snapshot(now, count=501, **extra):
    return {
        "limit_down_count": count,
        "universe": 5000,
        "eligible_count": 4800,
        "unresolved_count": 0,
        "coverage": "full",
        "status": "final",
        "source": "official exchange",
        "as_of": now.isoformat(),
        "is_final": True,
        **extra,
    }


def quote(price=8.0, **extra):
    return {
        "price": price,
        "source": "sina",
        "suspended": False,
        "limit_down_locked": False,
        "trading_status": "trading",
        **extra,
    }


def test_snapshot_boundary_and_freshness():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    assert risk_gates.market_snapshot_status(snapshot(now, 500), now)["complete"]
    assert not risk_gates.market_snapshot_status(
        snapshot(now, 501, source="search result"), now
    )["lower_bound_confirmed"]
    assert not risk_gates.market_snapshot_status(
        snapshot(now - timedelta(seconds=121), 500, is_final=False), now
    )["complete"]
    assert (
        risk_gates.market_snapshot_status(snapshot(now, 501), now)["limit_down_count"]
        == 501
    )


@pytest.mark.parametrize(
    "bad_snapshot",
    [
        lambda now: {"limit_down_count": 500, "as_of": now.isoformat()},
        lambda now: snapshot(now, source="news search"),
        lambda now: snapshot(now - timedelta(seconds=121), is_final=False),
    ],
)
def test_untrusted_or_stale_501_cannot_start_defer(bad_snapshot):
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    result = risk_gates.liquidity_shock_gate(
        {
            "stop_loss_triggered": True,
            "stop_loss_20": 8,
            "quote": quote(),
            "market_snapshot": bad_snapshot(now),
            "now": now,
        }
    )
    assert result["status"] == "incomplete"
    assert result["reason_code"] == "market_snapshot_incomplete"


@pytest.mark.parametrize(("count", "triggered", "status"), [
    (500, True, "clear"), (501, True, "deferred"), (501, False, "not_applicable"),
])
def test_only_second_stop_with_more_than_500_limit_downs_defers(count, triggered, status):
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    result = risk_gates.liquidity_shock_gate({
        "stop_loss_triggered": triggered, "stop_loss_20": 8, "quote": quote(),
        "market_snapshot": snapshot(now, count), "now": now,
    })
    assert result["status"] == status


def test_defer_is_one_shot_and_due_rechecks_price():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    first = risk_gates.liquidity_shock_gate(
        {
            "stop_loss_triggered": True,
            "stop_loss_20": 8,
            "quote": quote(),
            "market_snapshot": snapshot(now),
            "now": now,
        }
    )
    assert first["status"] == "deferred"
    due = now + timedelta(hours=24)
    done = risk_gates.liquidity_shock_gate(
        {
            "stop_loss_triggered": True,
            "stop_loss_20": 8,
            "quote": quote(7.9),
            "market_snapshot": snapshot(due),
            "now": due,
            "existing_defer": first,
        }
    )
    assert done["status"] == "clear"
    assert done["reason_code"] == "stop_loss_20_reconfirmed"
    assert done["defer_started_at"] == first["defer_started_at"]
    suspended = risk_gates.liquidity_shock_gate({
        "stop_loss_triggered": True, "stop_loss_20": 8, "quote": quote(suspended=True),
        "market_snapshot": snapshot(due), "now": due, "existing_defer": first,
    })
    assert suspended["status"] == "untradeable"
    assert suspended["defer_started_at"] == first["defer_started_at"]


def test_due_recovered_price_clears_candidate_without_action():
    started = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    due = started + timedelta(hours=24)
    result = risk_gates.liquidity_shock_gate(
        {
            "stop_loss_triggered": True,
            "stop_loss_20": 8,
            "quote": quote(8.01),
            "market_snapshot": snapshot(due),
            "now": due,
            "existing_defer": {"defer_started_at": started.isoformat()},
        }
    )
    assert result["status"] == "clear"
    assert result["action_eligible"] is False
    assert result["reason_code"] == "stop_loss_20_recovered"


def test_untradeable_never_becomes_a_sell_quantity():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    result = risk_gates.liquidity_shock_gate(
        {
            "stop_loss_triggered": True,
            "stop_loss_20": 8,
            "quote": quote(suspended=True),
            "market_snapshot": snapshot(now, 500),
            "now": now,
        }
    )
    assert result["status"] == "untradeable"
    assert result["action_eligible"] is False
    assert "shares" not in result


def test_check_holdings_reuses_active_persisted_defer(policy_conn, monkeypatch):
    started = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    with policy_conn as conn:
        holding_id = seed_position(conn, "600036", 40, 100, notes="P3测试")
        evidence = json.dumps(
            {
                "defer_started_at": started.isoformat(),
                "review_due": (started + timedelta(hours=24)).isoformat(),
                "original_price": 31,
                "original_stop_loss_20": 32,
            }
        )
        conn.execute(
            """INSERT INTO holding_alerts
               (holding_id, code, level, category, reason_code, reason, evidence,
                opened_at, review_due, updated_at)
               VALUES (?, '600036', 'red', 'holding_deterioration',
                       'price_stop2_liquidity_defer', 'P3延迟', ?, ?, ?, ?)""",
            (
                holding_id,
                evidence,
                started.isoformat(),
                (started + timedelta(hours=24)).isoformat(),
                started.isoformat(),
            ),
        )
        holdings = conn.execute(
            "SELECT id, code, name, cost_price, stop_loss_15, stop_loss_20 FROM holdings WHERE exit_date IS NULL"
        ).fetchall()
        defers = conn.execute(
            "SELECT holding_id, evidence, review_due FROM holding_alerts WHERE reason_code='price_stop2_liquidity_defer'"
        ).fetchall()
    now = started + timedelta(hours=1)
    captured = []
    real_evaluate = risk_gates.liquidity_shock_gate

    def capture(payload):
        result = real_evaluate(payload)
        captured.append((payload, result))
        return result

    monkeypatch.setattr(risk_gates, "liquidity_shock_gate", capture)
    quotes = {
        "600036": commands_holdings.PriceQuote(
            31, now.date().isoformat(), "11:00:00", "sina", False, False, "trading",
        )
    }

    result = holdings_check.calculate(holdings, defers, quotes, None, now)
    output = result["stdout"]

    assert captured[0][0]["existing_defer"]["defer_started_at"] == started.isoformat()
    assert captured[0][1]["defer_started_at"] == started.isoformat()
    assert "P3:deferred(price_stop2_liquidity_defer)" in output
    assert "建议立即止损" not in output


def test_unresolved_stocks_that_could_cross_the_threshold_keep_the_snapshot_incomplete():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    assert risk_gates.market_snapshot_status(snapshot(now, 450, unresolved_count=50), now)["complete"]
    assert not risk_gates.market_snapshot_status(snapshot(now, 450, unresolved_count=51), now)["complete"]
    assert risk_gates.market_snapshot_status(snapshot(now, 501, unresolved_count=200), now)["lower_bound_confirmed"]
    missing = snapshot(now, 0)
    del missing["unresolved_count"]
    for bad in (missing, snapshot(now, 0, unresolved_count=201), snapshot(now, 0, unresolved_count=-1)):
        assert not risk_gates.market_snapshot_status(bad, now)["complete"]


def computed(now, sources, final, **extra):
    value = snapshot(now, 10, is_final=final, **extra)
    del value["source"]
    return value | {"sources": list(sources)}


def test_computed_snapshot_sources_are_admitted_only_as_declared():
    now = datetime(2026, 12, 4, 10, 0, tzinfo=CST)
    live, final = ("tushare.stk_limit", "sina.hq"), ("tushare.stk_limit", "tushare.daily")
    status = risk_gates.market_snapshot_status
    assert status(computed(now - timedelta(seconds=120), live, False), now)["complete"]
    # Captured a few seconds after the ledger moment, within the capture deadline.
    assert status(computed(now + timedelta(seconds=5), live, False), now)["complete"]
    assert status(computed(now.replace(hour=15), final, True), now.replace(hour=16))["complete"]
    for bad in (
        computed(now, live, True),  # a live count is never final
        computed(now - timedelta(seconds=121), live, False),
        computed(now + timedelta(seconds=31), live, False),
        computed(now, live[::-1], False),
        computed(now, ("sina.hq",), False),
        computed(now, (*live, "news"), False),
        computed(now - timedelta(days=1), final, True),
    ):
        assert not status(bad, now)["complete"], bad


# Real captures: TuShare stk_limit/daily/suspend_d for the whole market and Sina lines
# fetched after the 2026-12-04 close (000530 closed locked at its limit-down price,
# 603213 and 002717 were halted all day).
FIXTURES = Path(__file__).parents[1] / "fixtures"
SINA_CLOSE = (FIXTURES / "sina" / "20261204-close-review.txt").read_text(encoding="utf-8")


def serve_day(monkeypatch, day, sina_text=""):
    from a_share_research import market

    tables = {
        api: pd.read_csv(FIXTURES / "tushare" / f"{day}-{api}.csv.gz", index_col="ts_code")
        for api in ("stk_limit", "daily")
    }
    halts = pd.read_csv(FIXTURES / "tushare" / f"{day}-suspend_d.csv", dtype=str)
    monkeypatch.setattr(market, "client", lambda: object())

    def full_table(pro, api, *, trade_date, fields):
        assert trade_date == day and set(fields.split(",")) - {"ts_code"} <= set(tables[api].columns)
        return tables[api]

    def retrying_query(pro, api, *, trade_date, suspend_type):
        assert (api, trade_date, suspend_type) == ("suspend_d", day, "S")
        return halts

    monkeypatch.setattr(market, "full_table", full_table)
    monkeypatch.setattr(market, "retrying_query", retrying_query)
    request = MagicMock(return_value=MagicMock(text=sina_text))
    monkeypatch.setattr(market_quotes.requests, "get", request)
    return request


@pytest.mark.parametrize(("day", "count", "universe", "eligible", "shock"), [
    ("20261204", 67, 5582, 5578, False),
    ("20250407", 3038, 5406, 5391, True),
])
def test_published_close_sample_counts(monkeypatch, day, count, universe, eligible, shock):
    serve_day(monkeypatch, day)
    now = datetime.strptime(day + "16", "%Y%m%d%H").replace(tzinfo=CST)
    _, value = market_quotes.fetch_stop_review([], {}, now)
    assert (value["limit_down_count"], value["universe"], value["eligible_count"]) == (count, universe, eligible)
    # Every A-share without a closing bar is a full-day halt on both days.
    assert value["unresolved_count"] == 0 and value["is_final"] is True
    assert value["sources"] == ["tushare.stk_limit", "tushare.daily"]
    status = risk_gates.market_snapshot_status(value, now)
    assert status["complete"] and status["lower_bound_confirmed"] is shock


def test_sina_close_lines_establish_tradability(monkeypatch):
    request = serve_day(monkeypatch, "20261204", SINA_CLOSE)
    now = datetime(2026, 12, 4, 16, 0, tzinfo=CST)
    codes = ["000530", "002717", "600036", "603213"]
    quotes, _ = market_quotes.fetch_stop_review(codes, dict.fromkeys(codes), now)
    assert request.call_count == 1  # after the published close only the review codes are fetched
    assert {code: (q.price, q.suspended, q.limit_down_locked, q.trading_status) for code, q in quotes.items()} == {
        "000530": (12.91, False, True, "trading"),
        "002717": (0.45, True, False, "suspended"),  # Shenzhen halt quotes 0.000; the previous close stands
        "600036": (42.18, False, False, "trading"),
        "603213": (14.75, True, False, "suspended"),
    }


def test_live_count_uses_fresh_trading_lines_only():
    floors = {"600036": 37.85, "000530": 12.91, "603213": 13.28, "002717": 0.43}
    lines = {line.split("=")[0][-6:]: line for line in SINA_CLOSE.splitlines() if "hq_str_" in line}
    as_of = datetime(2026, 12, 4, 15, 35, 30, tzinfo=CST)
    prices, halted = market_quotes.live_prices(lines, as_of)
    assert prices == {"600036": 42.18, "000530": 12.91} and halted == {"603213", "002717"}
    value = market_quotes.limit_down_snapshot(floors, prices, halted, as_of=as_of, final=False)
    assert (value["limit_down_count"], value["eligible_count"], value["unresolved_count"]) == (1, 2, 0)
    assert risk_gates.market_snapshot_status(value, as_of)["complete"]
    # Lines stamped more than 120 seconds before the fetch are not live evidence.
    late = as_of + timedelta(seconds=100)
    prices, _ = market_quotes.live_prices(lines, late)
    assert set(prices) == {"000530"}
    assert market_quotes.limit_down_snapshot(floors, prices, halted, as_of=late, final=False)["unresolved_count"] == 1


def holdings_bundle(now, rows, quotes, defers=()):
    from a_share_research.policy.v0 import risk_budget

    return dict(risk_policy=risk_budget.policy(), now=now.isoformat(), holdings=rows, defers=list(defers),
                quotes={code: None if q is None else asdict(q) for code, q in quotes.items()}, market_snapshot=None)


def review_and_evaluate(rows, now, defers=()):
    codes = [row[1] for row in rows]
    first = market_quotes.fetch_current_price_quotes(codes)
    quotes, value = market_quotes.fetch_stop_review(codes, first, now)
    bundle = holdings_bundle(now, rows, quotes, defers) | {"market_snapshot": value}
    return holdings_check.evaluate(bundle, bundle["risk_policy"])


def test_second_stop_on_a_normal_close_is_executable(monkeypatch):
    serve_day(monkeypatch, "20261204", SINA_CLOSE)
    result = review_and_evaluate([[1, "600036", "招商银行", 53.0, 45.0, 42.4]], datetime(2026, 12, 4, 16, 0, tzinfo=CST))
    check, = result["checks"]
    assert check["p3"]["status"] == "clear" and check["p3"]["action_eligible"] is True
    assert "建议立即止损" in check["status"] and "暂不可执行" not in check["status"]


def test_second_stop_on_the_2025_04_07_shock_defers(monkeypatch):
    serve_day(monkeypatch, "20250407")
    close = float(pd.read_csv(FIXTURES / "tushare" / "20250407-daily.csv.gz", index_col="ts_code").at["600036.SH", "close"])
    now = datetime(2025, 4, 7, 16, 0, tzinfo=CST)
    quote = commands_holdings.PriceQuote(close, "2025-04-07", "15:00:00", "sina")
    _, value = market_quotes.fetch_stop_review(["600036"], {"600036": quote}, now)
    rows = [[1, "600036", "招商银行", close * 1.3, close * 1.1, close * 1.05]]
    result = holdings_check.calculate(rows, [], {"600036": quote}, value, now)
    check, = result["checks"]
    assert check["p3"]["status"] == "deferred" and check["p3"]["reason_code"] == "price_stop2_liquidity_defer"
    assert check["p3"]["market_snapshot"]["limit_down_count"] == 3038
    assert "暂不可执行" in check["status"] and "P3:deferred" in check["status"]


def test_locked_or_halted_holdings_are_untradeable(monkeypatch):
    serve_day(monkeypatch, "20261204", SINA_CLOSE)
    now = datetime(2026, 12, 4, 16, 0, tzinfo=CST)
    started = now - timedelta(hours=25)
    defer = json.dumps({"defer_started_at": started.isoformat(), "original_price": 0.46, "original_stop_loss_20": 0.5})
    rows = [[1, "000530", "冰山冷热", 17.0, 14.0, 13.0], [2, "002717", "*ST岭南", 0.7, 0.55, 0.5],
            [3, "603213", "镇洋发展", 19.0, 16.0, 15.0]]
    result = review_and_evaluate(rows, now, defers=[[2, defer, (started + timedelta(hours=24)).isoformat()]])
    assert {c["code"]: (c["p3"]["status"], c["p3"]["reason_code"]) for c in result["checks"]} == {
        "000530": ("untradeable", "quote_untradeable"),
        "002717": ("untradeable", "review_quote_untradeable"),
        "603213": ("untradeable", "quote_untradeable"),
    }
    assert all("暂不可执行" in c["status"] for c in result["checks"])


def test_a_bid_in_the_book_variant_is_not_locked(monkeypatch):
    # Minimal marked variant of the real 000530 line: one lot bid at 12.90 means it still trades.
    variant = SINA_CLOSE.replace("0.000,12.910,180992513,2415721851.630,0,0.000,",
                                 "0.000,12.910,180992513,2415721851.630,100,12.900,")
    assert variant != SINA_CLOSE
    serve_day(monkeypatch, "20261204", variant)
    result = review_and_evaluate([[1, "000530", "冰山冷热", 17.0, 14.0, 13.0]], datetime(2026, 12, 4, 16, 0, tzinfo=CST))
    assert result["checks"][0]["p3"]["status"] == "clear"


def test_suspend_d_halt_outranks_a_trading_sina_state(monkeypatch):
    # Minimal marked variant: the real 603213 line with Sina's state flipped from 03 to 00.
    variant = SINA_CLOSE.replace("2026-12-04,15:35:33,03,", "2026-12-04,15:35:33,00,")
    assert variant != SINA_CLOSE
    serve_day(monkeypatch, "20261204", variant)
    quotes, _ = market_quotes.fetch_stop_review(["603213"], {"603213": None}, datetime(2026, 12, 4, 16, 0, tzinfo=CST))
    assert quotes["603213"].suspended is True


def test_unpublished_limits_add_nothing(monkeypatch):
    from a_share_research import market

    monkeypatch.setattr(market, "client", lambda: object())
    monkeypatch.setattr(market, "full_table", lambda *a, **kw: pd.DataFrame(columns=["down_limit"]))
    monkeypatch.setattr(market_quotes.requests, "get", lambda *a, **kw: pytest.fail("no quote request"))
    quote = commands_holdings.PriceQuote(42.0, "2026-12-07", "08:50:00", "sina")
    now = datetime(2026, 12, 7, 8, 50, tzinfo=CST)
    assert market_quotes.fetch_stop_review(["600036"], {"600036": quote}, now) == ({"600036": quote}, None)
