"""Pure time, classification, and holding-status rules."""

from __future__ import annotations

from datetime import datetime, time as dtime
from decimal import Decimal, ROUND_HALF_EVEN

from pydantic import StrictBool

from a_share_research.account.reconciliation import Money, Value
from a_share_research.policy.framework_catalog import (
    DEFAULT_STOP_LOSS_PCT as DEFAULT_STOP_LOSS_PCT,
    FRAMEWORK_ALIASES as FRAMEWORK_ALIASES,
    get_stop_loss_pct as get_stop_loss_pct,
    infer_framework as infer_framework,
    is_unsupported_financial_industry as is_unsupported_financial_industry,
    valuation_framework as valuation_framework,
)

# Idle-cash benchmark sleeve (CSI 800 ETF, portfolio-risk guide section 2): quasi-cash with no
# stock framework or stop lines. Its market value contributes to portfolio assets.
BENCHMARK = "515800"
BENCHMARK_NAME = "中证800ETF"


class PriceQuote(Value):
    """Exchange price and trading status as observed at a single instant."""

    price: Money
    quote_date: str | None
    quote_time: str | None
    source: str | None = None
    suspended: StrictBool | None = None
    limit_down_locked: StrictBool | None = None
    trading_status: str | None = None
    previous_close: Money | None = None
    industry_change_pct: Money | None = None
    industry_source: str | None = None
    industry_as_of: str | None = None
    conflicted: StrictBool = False

    @property
    def quote_as_of(self) -> str | None:
        if not self.quote_date or not self.quote_time:
            return None
        return f"{self.quote_date}T{self.quote_time}"


def stop_price(reference: Decimal, multiplier: Decimal) -> Decimal:
    return (reference * multiplier).quantize(Decimal("0.001"), rounding=ROUND_HALF_EVEN)


def is_a_share_trading_hours(moment: datetime) -> bool:
    if moment.weekday() >= 5:
        return False
    current = moment.time()
    return dtime(9, 30) <= current <= dtime(11, 30) or dtime(13) <= current <= dtime(15)


def stop_phrase(tier: str, price: Decimal, stop: Decimal) -> str:
    """The one wording for a reached stop line. Tier percentages depend on the framework, so name the tier."""
    if price == stop:
        return f"触及{tier}止损"
    below = (stop - price) / price
    gap = f"低于止损线 {below:.1%}" if round(below * 100, 1) > 0 else "略低于止损线"
    return f"跌破{tier}止损（{gap}）"


def _stop_status(current: Decimal, first: Decimal, second: Decimal, intraday: bool) -> tuple[str, bool]:
    price = f"{'现价' if intraday else '收盘价'}{current:.2f}"
    if current <= second:
        label = "🚨 盘中" if intraday else "🔴 "
        return f"{label}{stop_phrase('第二档', current, second)}，止损线{second:.3f}，{price}", True
    if current <= first:
        label = "🚨 盘中" if intraday else "⚠️ "
        return f"{label}{stop_phrase('第一档', current, first)}，止损线{first:.3f}，{price}，需提高警惕", True
    return f"✅ 正常，{price}（第一档止损 {first:.3f}，第二档 {second:.3f}）", False


def evaluate_holding_status(code: str, name: str | None, stop_15: Decimal, stop_20: Decimal,
                            quote: PriceQuote | None, today: str, now: datetime) -> tuple[str, str, bool]:
    label = f"{name}({code})" if name else code
    current = quote.price if quote else None
    if current is None:
        status, alert = "─ 无实时价格", False
    elif quote.quote_date is not None and quote.quote_date != today:
        status = f"📋 上一交易日收盘价观察提醒（{quote.quote_date}收盘{current:.2f}，非当前价，请开盘后复核）"
        alert = False
    elif quote.quote_date == today:
        status, alert = _stop_status(current, stop_15, stop_20, is_a_share_trading_hours(now))
    else:
        status, alert = "─ 行情时间戳不可验证，不触发止损预警", False
    return label, status, alert
