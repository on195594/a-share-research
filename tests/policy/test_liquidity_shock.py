import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from a_share_research import market
from a_share_research.core.providers import sina_quotes
from a_share_research.policy import monitor_engine, risk
from a_share_research.policy.domain import PriceQuote
from policy.helpers import holding_facts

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
    assert risk.market_snapshot_status(snapshot(now, 500), now)["complete"]
    assert not risk.market_snapshot_status(
        snapshot(now, 501, source="search result"), now
    )["lower_bound_confirmed"]
    assert not risk.market_snapshot_status(
        snapshot(now - timedelta(seconds=121), 500, is_final=False), now
    )["complete"]
    assert (
        risk.market_snapshot_status(snapshot(now, 501), now)["limit_down_count"]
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
    result = risk.liquidity_shock_gate(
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
    result = risk.liquidity_shock_gate({
        "stop_loss_triggered": triggered, "stop_loss_20": 8, "quote": quote(),
        "market_snapshot": snapshot(now, count), "now": now,
    })
    assert result["status"] == status


def test_defer_is_one_shot_and_due_rechecks_price():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    first = risk.liquidity_shock_gate(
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
    done = risk.liquidity_shock_gate(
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
    suspended = risk.liquidity_shock_gate({
        "stop_loss_triggered": True, "stop_loss_20": 8, "quote": quote(suspended=True),
        "market_snapshot": snapshot(due), "now": due, "existing_defer": first,
    })
    assert suspended["status"] == "untradeable"
    assert suspended["defer_started_at"] == first["defer_started_at"]


def test_due_recovered_price_clears_candidate_without_action():
    started = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    due = started + timedelta(hours=24)
    result = risk.liquidity_shock_gate(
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


@pytest.mark.parametrize("count", [500, 501])
@pytest.mark.parametrize("price", [8.5, 7.9])
def test_outstanding_defer_requires_a_verifiable_start(count, price):
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)

    def gate(**existing):
        return risk.liquidity_shock_gate({"stop_loss_triggered": True, "stop_loss_20": 8, "quote": quote(price),
                                          "market_snapshot": snapshot(now, count), "now": now, **existing})

    # Date-only starts would default to midnight and pass this morning; a start after now cannot be recorded yet,
    # and the far-future one would overflow the 24-hour addition.
    starts = (None, "bad", "2026-09-06", "20260906", "2026-09-06T10+08:00",
              "2026-09-07T10:01:00+08:00", "9999-12-31T00:00:00+08:00")
    for existing in ({}, {"original_stop_loss_20": 8}, *({"defer_started_at": start} for start in starts)):
        assert gate(existing_defer=existing) == dict(status="incomplete", action_eligible=False,
                                                    reason_code="defer_start_invalid")
    # A legacy local start without a zone keeps its time of day: due exactly at now, still deferred one second later.
    legacy = gate(existing_defer={"defer_started_at": "2026-09-06T10:00:00"})
    assert (legacy["status"], legacy["action_eligible"]) == ("clear", price <= 8)
    assert gate(existing_defer={"defer_started_at": "2026-09-06T10:00:01"})["status"] == "deferred"
    if price < 8:
        # Without history only a real breach reaches the gate.
        assert gate()["reason_code"] == ("price_stop2_liquidity_defer" if count > 500 else "stop_loss_20_clear")
        assert gate(existing_defer=None) == gate()


def test_untradeable_never_becomes_a_sell_quantity():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    result = risk.liquidity_shock_gate(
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


def test_unresolved_stocks_that_could_cross_the_threshold_keep_the_snapshot_incomplete():
    now = datetime(2026, 9, 7, 10, 0, tzinfo=CST)
    assert risk.market_snapshot_status(snapshot(now, 450, unresolved_count=50), now)["complete"]
    assert not risk.market_snapshot_status(snapshot(now, 450, unresolved_count=51), now)["complete"]
    assert risk.market_snapshot_status(snapshot(now, 501, unresolved_count=200), now)["lower_bound_confirmed"]
    missing = snapshot(now, 0)
    del missing["unresolved_count"]
    for bad in (missing, snapshot(now, 0, unresolved_count=201), snapshot(now, 0, unresolved_count=-1)):
        assert not risk.market_snapshot_status(bad, now)["complete"]


def computed(now, sources, final, **extra):
    value = snapshot(now, 10, is_final=final, **extra)
    del value["source"]
    return value | {"sources": list(sources)}


def test_computed_snapshot_sources_are_admitted_only_as_declared():
    now = datetime(2026, 12, 4, 10, 0, tzinfo=CST)
    live, final = ("tushare.stk_limit", "sina.hq"), ("tushare.stk_limit", "tushare.daily")
    status = risk.market_snapshot_status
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
FIXTURES = Path(__file__).parent / "fixtures"
SINA_CLOSE = (FIXTURES / "sina" / "20261204-close-review.txt").read_text(encoding="utf-8")


def serve_day(monkeypatch, day, sina_text="", *, partial_halt=None):
    from a_share_research import market

    tables = {
        api: pd.read_csv(FIXTURES / "tushare" / f"{day}-{api}.csv.gz", index_col="ts_code")
        for api in ("stk_limit", "daily")
    }
    halts = pd.read_csv(FIXTURES / "tushare" / f"{day}-suspend_d.csv", dtype=str)
    if partial_halt:
        halts.loc[halts.ts_code == partial_halt, 'suspend_timing'] = '13:00-13:30'
    monkeypatch.setattr(market, "client", lambda: object())

    def full_table(pro, api, *, trade_date, fields):
        assert trade_date == day and set(fields.split(",")) - {"ts_code"} <= set(tables[api].columns)
        return tables[api]

    def retrying_query(pro, api, *, trade_date, suspend_type):
        assert (api, trade_date, suspend_type) == ("suspend_d", day, "S")
        return halts

    monkeypatch.setattr(market, "full_table", full_table)
    monkeypatch.setattr(market, "retrying_query", retrying_query)
    import httpx
    request = MagicMock(return_value=httpx.Response(200, content=sina_text.encode("gbk")))
    monkeypatch.setattr(sina_quotes._CLIENT, "get", request)
    return request


@pytest.mark.parametrize(("day", "count", "universe", "eligible", "shock"), [
    ("20261204", 67, 5582, 5578, False),
    ("20250407", 3038, 5406, 5391, True),
])
def test_published_close_sample_counts(monkeypatch, day, count, universe, eligible, shock):
    serve_day(monkeypatch, day)
    now = datetime.strptime(day + "16", "%Y%m%d%H").replace(tzinfo=CST)
    _, value = market.fetch_stop_review([], {}, now)
    assert (value["limit_down_count"], value["universe"], value["eligible_count"]) == (count, universe, eligible)
    # Every A-share without a closing bar is a full-day halt on both days.
    assert value["unresolved_count"] == 0 and value["is_final"] is True
    assert value["sources"] == ["tushare.stk_limit", "tushare.daily"]
    status = risk.market_snapshot_status(value, now)
    assert status["complete"] and status["lower_bound_confirmed"] is shock


def test_sina_close_lines_establish_tradability(monkeypatch):
    request = serve_day(monkeypatch, "20261204", SINA_CLOSE)
    now = datetime(2026, 12, 4, 16, 0, tzinfo=CST)
    codes = ["000530", "002717", "600036", "603213"]
    quotes, _ = market.fetch_stop_review(codes, dict.fromkeys(codes), now)
    assert request.call_count == 1  # after the published close only the review codes are fetched
    assert {code: (q.price, q.suspended, q.limit_down_locked, q.trading_status) for code, q in quotes.items()} == {
        "000530": (12.91, False, True, "trading"),
        "002717": (0.45, True, False, "suspended"),  # Shenzhen halt quotes 0.000; the previous close stands
        "600036": (42.18, False, False, "trading"),
        "603213": (14.75, True, False, "suspended"),
    }


@pytest.mark.parametrize('state,full_day,expected', [
    ('03', True, True),    # Actual Shanghai halt: previous close is still a positive price.
    ('03', False, True),   # Sina alone confirms a halt.
    ('00', True, True),    # The full-day record wins a conflict.
    ('00', False, False),  # A partial halt does not block a resumed close.
    ('99', False, None),   # A price without a known status is valuation only.
])
def test_same_close_drives_stop_review_and_capital_ruling(tmp_path, monkeypatch, state, full_day, expected):
    from a_share_research import api_keys, capital_material, capital_recommendations, capital_snapshot, db
    from a_share_research.account import evidence, ledger
    from a_share_research.account.reconciliation import Opening
    from a_share_research.policy import registry
    from a_share_research.policy.portfolio_scenario import Leg
    from support.policy import scoped_parameters, seed_baseline
    from support.positions import initialize, seed

    code = '603213'
    now = datetime(2026, 12, 4, 16, tzinfo=CST)
    lines = SINA_CLOSE.replace('15:35:33,03,', f'15:35:33,{state},')
    lines = lines.replace('15:35:15,00,', '15:35:15,99,')  # Unknown status on a priced candidate.
    serve_day(monkeypatch, '20261204', lines, partial_halt=None if full_day else '603213.SH')
    monkeypatch.setattr(db, 'now', lambda: now.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda *args: {now.date()})
    # Breadth is unrelated to this sample; the real halt and price readers must still run.
    monkeypatch.setattr(capital_snapshot, 'market_breadth', lambda *args: None)
    quotes = sina_quotes.fetch_current_price_quotes([code])
    reviewed, _ = market.fetch_stop_review([code], quotes, now)
    assert reviewed[code].suspended is expected

    conn = db.migrate_database(tmp_path / 'app.db')
    try:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'structural-cost'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional opening')
        book = conn, principal, directory, sha
        ledger.initialize(conn, principal, 'a', Opening(positions={code: 100}, cash='10000'),
                          now.replace(hour=9), directory, sha, tolerance=0)
        initialize(book, seeds=[seed(code=code)])
        ledger.bind_account(conn, 'a')
        seed_baseline(book)
        params = scoped_parameters(drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='fixture-policy', reason='test')
        snap = capital_snapshot.freeze(conn, candidate_codes=('002717', '600036', '000530'))
        codec = capital_recommendations.SNAPSHOT
        frozen = codec.validate_json(codec.dump_json(snap))
        holding = frozen.holdings[code]
        assert holding.close == 14.75 and holding.suspended is expected
        assert holding.sellable_shares == (100 if expected is False else 0)
        assert set(snap.candidate_closes) == {'600036'}
        sale = capital_material.rule(frozen, params, [Leg('sell', code, 100)])['legs'][0]
        assert sale['executed_shares'] == holding.sellable_shares
        if expected is not False:
            assert sale['reason_code'] == ('insufficient_sellable' if expected else 'tradability_unknown')
            assert ('停牌' if expected else '交易状态未确认') in sale['detail']
            buy = capital_material.rule(frozen, params, [Leg('buy', code, 100)])['legs'][0]
            assert buy['executed_shares'] == 0
            assert buy['reason_code'] == ('suspended' if expected else 'tradability_unknown')
    finally:
        conn.close()


def test_live_count_uses_fresh_trading_lines_only():
    floors = {"600036": 37.85, "000530": 12.91, "603213": 13.28, "002717": 0.43}
    lines = {line.split("=")[0][-6:]: line for line in SINA_CLOSE.splitlines() if "hq_str_" in line}
    as_of = datetime(2026, 12, 4, 15, 35, 30, tzinfo=CST)
    prices, halted = market.live_prices(lines, as_of)
    assert prices == {"600036": 42.18, "000530": 12.91} and halted == {"603213", "002717"}
    value = market.limit_down_snapshot(floors, prices, halted, as_of=as_of, final=False)
    assert (value["limit_down_count"], value["eligible_count"], value["unresolved_count"]) == (1, 2, 0)
    assert risk.market_snapshot_status(value, as_of)["complete"]
    # Lines stamped more than 120 seconds before the fetch are not live evidence.
    late = as_of + timedelta(seconds=100)
    prices, _ = market.live_prices(lines, late)
    assert set(prices) == {"000530"}
    assert market.limit_down_snapshot(floors, prices, halted, as_of=late, final=False)["unresolved_count"] == 1


def check_rows(rows, quotes, market_snapshot, now, defers=()):
    fields = ("id", "code", "name", "cost_price", "stop_loss_15", "stop_loss_20")
    positions = [dict(zip(fields, row, strict=True)) for row in rows]
    for hid, evidence, due in defers:
        row = next(p for p in positions if p["id"] == hid)
        row["alerts"] = [dict(opened_at=now, updated_at=now, reason_code="price_stop2_liquidity_defer",
                              reason="P3", evidence=evidence, review_due=due, category="holding_deterioration",
                              level="red", status="active")]
    parsed = {code: PriceQuote(**asdict(q)) if q is not None else None for code, q in quotes.items()}
    return monitor_engine.evaluate_holdings_check([holding_facts(p, now.date()) for p in positions], parsed,
                                                  now=now, market_snapshot=market_snapshot).model_dump()


def review_and_evaluate(rows, now, defers=()):
    codes = [row[1] for row in rows]
    initial_quotes = sina_quotes.fetch_current_price_quotes(codes)
    quotes, value = market.fetch_stop_review(codes, initial_quotes, now)
    return check_rows(rows, quotes, value, now, defers)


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
    quote = sina_quotes.PriceQuote(close, "2025-04-07", "15:00:00", "sina")
    _, value = market.fetch_stop_review(["600036"], {"600036": quote}, now)
    rows = [[1, "600036", "招商银行", close * 1.3, close * 1.1, close * 1.05]]
    result = check_rows(rows, {"600036": quote}, value, now)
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
    quotes, _ = market.fetch_stop_review(["603213"], {"603213": None}, datetime(2026, 12, 4, 16, 0, tzinfo=CST))
    assert quotes["603213"].suspended is True


def test_unpublished_limits_add_nothing(monkeypatch):
    from a_share_research import market

    monkeypatch.setattr(market, "client", lambda: object())
    monkeypatch.setattr(market, "full_table", lambda *a, **kw: pd.DataFrame(columns=["down_limit"]))
    monkeypatch.setattr(sina_quotes._CLIENT, "get", lambda *a, **kw: pytest.fail("no quote request"))
    quote = sina_quotes.PriceQuote(42.0, "2026-12-07", "08:50:00", "sina")
    now = datetime(2026, 12, 7, 8, 50, tzinfo=CST)
    assert market.fetch_stop_review(["600036"], {"600036": quote}, now) == ({"600036": quote}, None)
