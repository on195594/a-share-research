"""Holding lifecycle, dividend, quote, stop, and position-risk helpers."""

from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path
import sqlite3

from a_share_research.core.market_data import MarketDataResult
from a_share_research.core.providers.tushare_fundamentals import TushareFundamentalsProvider

from a_share_research.policy.v0 import (
    domain,
    market_quotes,
    risk_budget,
)
from a_share_research.policy.v0.market_quotes import PriceQuote


def _load_lifecycle_events(conn: sqlite3.Connection, holding_id: int) -> list[tuple]:
    return conn.execute(
        """SELECT event_type, event_date, shares, price, fees, tax, cash_amount,
                  inferred
           FROM holding_events WHERE holding_id=? ORDER BY event_date, id""",
        (holding_id,),
    ).fetchall()


# Holdings plus same-industry members; at most three Sina requests.
_MONITOR_SYMBOL_LIMIT = 3 * market_quotes.SINA_BATCH_SIZE


def fetch_monitor_price_quotes(
    codes: list[str],
    industry_cache: Path,
    *,
    quote_day: str | None = None,
) -> tuple[
    dict[str, PriceQuote | None],
    MarketDataResult[dict[str, str]] | None,
]:
    """Fetch holdings and same-industry constituents in a bounded number of quote requests.

    ``quote_day`` is the session the quotes must belong to (capture resolves the prior session
    outside trading hours); it defaults to the calendar day."""
    if not codes:
        return {}, None
    codes = sorted(set(codes))
    if len(codes) > _MONITOR_SYMBOL_LIMIT:
        return dict.fromkeys(codes), None

    industry_result = TushareFundamentalsProvider(cache_path=industry_cache).read_cached_industry_map()
    industry_map = (
        industry_result.value
        if industry_result.status == "ok" and industry_result.value is not None
        else {}
    )
    requested_industries = {
        industry_map[code] for code in codes if code in industry_map
    }
    members = {
        code: industry
        for code, industry in industry_map.items()
        if industry in requested_industries
    }
    expanded_codes = sorted(set(codes) | set(members))
    # Beyond the cap, use provider-side sector quotes instead of more requests.
    if len(expanded_codes) > _MONITOR_SYMBOL_LIMIT:
        members = {}
        expanded_codes = codes
    request_codes = expanded_codes
    raw = market_quotes.fetch_sina_batch_quotes(request_codes)

    target_day = quote_day or domain.cst_today()
    # A prior session's industry mean, like its holding quotes, counts only completed closes.
    earliest_time = "15:00:00" if target_day != domain.cst_today() else ""
    changes: dict[str, list[float]] = {
        industry: [] for industry in requested_industries
    }
    industry_times: dict[str, list[str]] = {
        industry: [] for industry in requested_industries
    }
    if members:
        for code, industry in sorted(members.items()):
            value = raw.get(code)
            if value is None:
                continue
            price, quote_date, quote_time, previous_close = value
            if (
                quote_date == target_day
                and quote_time
                and quote_time >= earliest_time
                and math.isfinite(price)
                and previous_close is not None
                and math.isfinite(previous_close)
                and price > 0
                and previous_close > 0
            ):
                try:
                    datetime.strptime(quote_time, "%H:%M:%S")
                except ValueError:
                    continue
                change = (price - previous_close) / previous_close * 100
                if not math.isfinite(change):
                    continue
                changes[industry].append(change)
                industry_times[industry].append(quote_time)

    industry_quotes: dict[str, tuple[float, str]] = {}
    for industry, values in changes.items():
        expected = sum(value == industry for value in members.values())
        if expected and len(values) / expected >= 0.8:
            industry_quotes[industry] = (
                sum(values) / len(values),
                f"{target_day}T{max(industry_times[industry])}+08:00",
            )

    result: dict[str, PriceQuote | None] = {}
    for code in codes:
        value = raw.get(code)
        if value is None:
            result[code] = None
            continue
        price, quote_date, quote_time, previous_close = value
        industry_quote = industry_quotes.get(industry_map.get(code, ""))
        result[code] = PriceQuote(
            price=price,
            quote_date=quote_date,
            quote_time=quote_time,
            source="sina",
            previous_close=previous_close,
            industry_change_pct=industry_quote[0] if industry_quote else None,
            industry_source="sina.industry_mean" if industry_quote else None,
            industry_as_of=industry_quote[1] if industry_quote else None,
        )
    return result, industry_result


def unrecorded_dividends(
    events: list[tuple], dividends: list[dict], today: str
) -> list[dict]:
    """Implemented dividends the ledger position was entitled to but never recorded.

    ``events`` use the lifecycle query order; ``dividends`` carry ISO
    ``record_date``/``ex_date``/``pay_date``, pre-tax ``cash_div`` and
    ``split_ratio``. Cash counts as recorded with a ledger dividend, and a bonus
    or split with a positive share adjustment, dated from the record date through
    the later of ex/pay date. Entitlement is the position at the record-date close.
    """
    missing = []
    for item in dividends:
        record = item["record_date"]
        if not events or record > today or record < events[0][1]:
            continue
        held = sum(
            (-1 if event_type == "sell" else 1) * (shares or 0)
            for event_type, day, shares, *_ in events
            if day <= record and event_type in ("buy", "sell", "adjustment")
        )
        window_end = max(item["ex_date"] or record, item["pay_date"] or record)
        in_window = [
            (event_type, shares)
            for event_type, day, shares, *_ in events
            if record <= day <= window_end
        ]
        cash_found = bool(item["cash_div"]) and any(
            event_type == "dividend" for event_type, _ in in_window
        )
        split_found = bool(item["split_ratio"]) and any(
            event_type == "adjustment" and (shares or 0) > 0
            for event_type, shares in in_window
        )
        cash_recorded = cash_found or not item["cash_div"]
        split_recorded = split_found or not item["split_ratio"]
        if held <= 0 or cash_recorded and split_recorded:
            continue
        missing.append(
            {
                **item,
                "shares": held,
                "cash": item["cash_div"] * held,
                "partially_recorded": cash_found or split_found,
            }
        )
    return missing


STOP_NEAR_PCT = 0.03  # warn once a price is within 3% above the first stop
_STOP_LEVELS = {"near": 1, "stop1": 2, "stop2": 3}


def stop_level(price: float, stop1: float | None, stop2: float | None) -> str | None:
    """Most severe stop level reached by the price, or None."""
    if stop2 and price <= stop2:
        return "stop2"
    if stop1 and price <= stop1:
        return "stop1"
    if stop1 and price <= stop1 * (1 + STOP_NEAR_PCT):
        return "near"
    return None


def new_stop_alerts(
    levels: dict[str, str], state: dict, today: str
) -> tuple[list, dict]:
    """Codes whose level worsened since today's last alert, plus the next state."""
    seen = dict(state.get("levels", {})) if state.get("date") == today else {}
    alerts = [
        (code, level)
        for code, level in levels.items()
        if _STOP_LEVELS[level] > _STOP_LEVELS.get(seen.get(code), 0)
    ]
    seen.update(dict(alerts))
    return alerts, {"date": today, "levels": seen}


def stop_risk_per_share(price, stop):
    return max(price - stop, 0)


def calculate_position_risk(
    shares: int | None,
    current_price: float | None,
    stop_loss_20: float | None,
    portfolio_value: float | None,
    reference_cost: float | None = None,
) -> dict[str, float | None]:
    """Validate inputs once, preserving the existing second-stop risk formula."""
    shares = shares if risk_budget.valid_shares(shares) else None
    current_price = (
        current_price if risk_budget.positive_number(current_price) else None
    )
    stop_loss_20 = stop_loss_20 if risk_budget.positive_number(stop_loss_20) else None
    portfolio_value = (
        portfolio_value if risk_budget.positive_number(portfolio_value) else None
    )
    market_value = (
        current_price * shares
        if current_price is not None and shares is not None
        else None
    )
    stop_risk = (
        stop_risk_per_share(current_price, stop_loss_20) * shares
        if current_price is not None and stop_loss_20 is not None and shares is not None
        else None
    )
    if not risk_budget.finite_number(market_value):
        market_value = None
        stop_risk = None
    # The part of stop_risk above the rule reference cost is unrealized gain that
    # would be given back; the rest is principal between that cost and the stop.
    unrealized_gain = (
        max(current_price - max(reference_cost, stop_loss_20), 0) * shares
        if stop_risk is not None and risk_budget.positive_number(reference_cost)
        else None
    )
    result = {
        "market_value": market_value,
        "portfolio_weight_pct": (
            market_value / portfolio_value * 100
            if market_value is not None and portfolio_value is not None
            else None
        ),
        "stop_risk": stop_risk,
        "stop_risk_pct": (
            stop_risk / portfolio_value * 100
            if stop_risk is not None and portfolio_value is not None
            else None
        ),
        "stop_risk_unrealized_gain": unrealized_gain,
    }
    return {
        key: value if risk_budget.finite_number(value) else None
        for key, value in result.items()
    }
