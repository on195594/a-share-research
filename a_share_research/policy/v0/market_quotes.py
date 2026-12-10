"""新浪实时行情访问层，与 SQLite 缓存和 CLI 展示解耦。"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from datetime import datetime, time, timedelta, timezone

from a_share_research.core.providers.sina_quotes import (
    SINA_BATCH_SIZE as SINA_BATCH_SIZE,
    PriceQuote,
    fetch_current_price_quotes as fetch_current_price_quotes,
    fetch_sina_batch_quotes as fetch_sina_batch_quotes,
    fetch_sina_lines,
    parse_sina_quote_line as parse_sina_quote_line,
    positive_field,
    requests as requests,  # Phase 0 compatibility for callers patching market_quotes.requests.get.
    sina_fields,
    sina_query_prefix as sina_query_prefix,
)
from a_share_research.core.stock_codes import to_tushare_stock_code

logger = logging.getLogger(__name__)
_CST = timezone(timedelta(hours=8))


# Sina field 32 trading state, verified against suspend_d on 2026-12-04: 00 trading, 03
# halted (a halted Shenzhen line quotes 0.000, a Shanghai line its previous close).
_SINA_TRADING, _SINA_HALTED = "00", "03"
# Eight concurrent requests fetched the whole A-share market in 1.4 seconds (2026-12-05).
_MARKET_WORKERS = 8
_LIVE_SOURCES = ("tushare.stk_limit", "sina.hq")
_FINAL_SOURCES = ("tushare.stk_limit", "tushare.daily")


def _at_or_below(price: float, floor: float) -> bool:
    return round(price, 3) <= round(floor, 3)


def limit_down_snapshot(
    floors: Mapping[str, float],
    prices: Mapping[str, float],
    halted: set[str],
    *,
    as_of: datetime,
    final: bool,
) -> dict:
    """Count A-shares priced at or below their published limit-down price.

    ``floors`` is the A-share universe; ``prices`` holds every stock with a valid price
    for the day; ``halted`` stocks cannot trade, and any other stock stays unresolved.
    """
    eligible = {code: price for code, price in prices.items() if code in floors and code not in halted}
    unresolved = len(floors.keys() - eligible.keys() - halted)
    return dict(
        limit_down_count=sum(_at_or_below(price, floors[code]) for code, price in eligible.items()),
        universe=len(floors),
        eligible_count=len(eligible),
        unresolved_count=unresolved,
        coverage="full" if unresolved == 0 else "partial",
        status="final" if final else "live",
        sources=list(_FINAL_SOURCES if final else _LIVE_SOURCES),
        as_of=as_of.isoformat(),
        is_final=final,
    )


def _sina_time(fields: list[str]) -> datetime | None:
    try:
        return datetime.fromisoformat(f"{fields[30]}T{fields[31]}").replace(tzinfo=_CST)
    except (IndexError, ValueError):
        return None


def live_prices(lines: Mapping[str, str], as_of: datetime) -> tuple[dict[str, float], set[str]]:
    """Trading prices stamped within 120 seconds of ``as_of``, and halted codes."""
    prices, halted = {}, set()
    for code, line in lines.items():
        parsed = sina_fields(line, {code})
        fields = parsed[1] if parsed else []
        status = fields[32] if len(fields) > 32 else None
        stamped = _sina_time(fields)
        if status == _SINA_HALTED and stamped is not None and stamped.date() == as_of.date():
            halted.add(code)
        elif (
            status == _SINA_TRADING
            and (price := positive_field(fields, 3)) is not None
            and stamped is not None
            and abs((as_of - stamped).total_seconds()) <= 120
        ):
            prices[code] = price
    return prices, halted


def review_quote(
    code: str, line: str | None, floor: float | None, halted_today: bool, today: str
) -> PriceQuote | None:
    """A same-day quote with its tradability, or None when the line cannot establish it."""
    parsed = sina_fields(line, {code}) if line else None
    if parsed is None:
        return None
    fields = parsed[1]
    status = fields[32] if len(fields) > 32 else None
    if len(fields) < 32 or fields[30] != today or status not in {_SINA_TRADING, _SINA_HALTED}:
        return None
    price, previous_close = positive_field(fields, 3), positive_field(fields, 2)
    base = dict(quote_date=fields[30], quote_time=fields[31] or None, source="sina", previous_close=previous_close)
    if halted_today or status == _SINA_HALTED:
        reference = price or previous_close
        if reference is None:
            return None
        return PriceQuote(reference, suspended=True, limit_down_locked=False, trading_status="suspended", **base)
    try:
        bid1_volume = float(fields[10])
    except ValueError:
        return None
    if price is None or floor is None or not math.isfinite(bid1_volume):
        return None
    # Locked: trading at the limit-down price with no bid left in the book.
    locked = _at_or_below(price, floor) and bid1_volume == 0
    return PriceQuote(price, suspended=False, limit_down_locked=locked, trading_status="trading", **base)


def _a_share_floors(frame) -> dict[str, float]:
    floors = {}
    for ts_code, floor in frame["down_limit"].items():
        code = str(ts_code)[:6]
        try:
            a_share = to_tushare_stock_code(code) == ts_code
        except ValueError:  # B shares
            continue
        if a_share and isinstance(floor, (int, float)) and math.isfinite(floor) and floor > 0:
            floors[code] = float(floor)
    return floors


def _full_day_halts(frame) -> set[str]:
    timing = frame["suspend_timing"]
    selected = frame.loc[frame["suspend_type"].eq("S") & (timing.isna() | timing.eq(""))]
    return {str(ts_code)[:6] for ts_code in selected["ts_code"]}


def fetch_stop_review(
    codes: list[str], quotes: Mapping[str, PriceQuote | None], now: datetime
) -> tuple[dict[str, PriceQuote | None], dict | None]:
    """Tradability for second-stop review codes and the P3 full-market snapshot.

    After 15:00 the published TuShare close is final; before it is published, or
    during the session, Sina prices are counted against the same published limits.
    Without published limits for the day nothing is added and P3 stays incomplete.
    """
    from a_share_research import market

    day, today = now.strftime("%Y%m%d"), now.date().isoformat()
    try:
        pro = market.client()
        floors = _a_share_floors(market.full_table(pro, "stk_limit", trade_date=day, fields="ts_code,down_limit"))
        if not floors:
            return dict(quotes), None
        halted = _full_day_halts(
            market.retrying_query(pro, "suspend_d", trade_date=day, suspend_type="S")
        ) & floors.keys()
        closes = (
            market.full_table(pro, "daily", trade_date=day, fields="ts_code,close")["close"]
            if now.time() >= time(15)
            else None
        )
        if closes is not None and not closes.empty:
            prices = {
                str(ts_code)[:6]: float(close)
                for ts_code, close in closes.items()
                if math.isfinite(close) and close > 0
            }
            snapshot = limit_down_snapshot(
                floors, prices, halted, as_of=datetime.combine(now.date(), time(15), _CST), final=True
            )
            lines = fetch_sina_lines(codes)
        else:
            as_of = datetime.now(_CST)
            lines = fetch_sina_lines(sorted(floors), workers=_MARKET_WORKERS)
            prices, live_halted = live_prices(lines, as_of)
            snapshot = limit_down_snapshot(floors, prices, halted | live_halted, as_of=as_of, final=False)
    except Exception:  # provider failures leave P3 incomplete; the check still reports
        logger.exception("P3 stop review inputs unavailable for %s", day)
        return dict(quotes), None
    reviewed = dict(quotes)
    for code in codes:
        quote = review_quote(code, lines.get(code), floors.get(code), code in halted, today)
        if quote is not None:
            reviewed[code] = quote
    return reviewed, snapshot
