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
    return dtime(9, 30) <= current <= dtime(11, 30) or dtime(13, 0) <= current <= dtime(
        15, 0
    )


def _closing_status(
    current: Decimal,
    stop_15: Decimal,
    stop_20: Decimal,
) -> tuple[str, bool]:
    if current <= stop_20:
        return (
            f"🔴 已跌破20%止损线（{stop_20:.3f}），收盘价{current:.2f}，建议立即止损",
            True,
        )
    if current <= stop_15:
        return (
            f"⚠️ 已跌破15%止损线（{stop_15:.3f}），收盘价{current:.2f}，需提高警惕",
            True,
        )
    return (
        f"✅ 正常，收盘价{current:.2f}（止损15%:{stop_15:.3f} 20%:{stop_20:.3f}）",
        False,
    )


def _intraday_status(
    current: Decimal,
    stop_15: Decimal,
    stop_20: Decimal,
) -> tuple[str, bool]:
    if current <= stop_20:
        return (
            f"🚨 盘中已跌破20%止损线（{stop_20:.3f}），现价{current:.2f}，建议立即止损",
            True,
        )
    if current <= stop_15:
        return (
            f"🚨 盘中已跌破15%止损线（{stop_15:.3f}），现价{current:.2f}，需提高警惕",
            True,
        )
    return (
        f"✅ 正常，现价{current:.2f}（止损15%:{stop_15:.3f} 20%:{stop_20:.3f}）",
        False,
    )


def evaluate_holding_status(
    code: str,
    name: str | None,
    stop_15: Decimal,
    stop_20: Decimal,
    quote: PriceQuote | None,
    today: str,
    now: datetime,
) -> tuple[str, str, bool]:
    label = f"{name}({code})" if name else code
    current = quote.price if quote else None
    if current is None:
        status, alert = "─ 无实时价格", False
    elif quote.quote_date is not None and quote.quote_date != today:
        status = f"📋 上一交易日收盘价观察提醒（{quote.quote_date}收盘{current:.2f}，非当前价，请开盘后复核）"
        alert = False
    elif quote.quote_date == today and is_a_share_trading_hours(now):
        status, alert = _intraday_status(current, stop_15, stop_20)
    elif quote.quote_date == today:
        status, alert = _closing_status(current, stop_15, stop_20)
    else:
        status, alert = "─ 行情时间戳不可验证，不触发止损预警", False
    return label, status, alert
