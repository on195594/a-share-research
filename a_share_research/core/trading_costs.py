"""Shared A-share transaction cost assumptions (2026-11-01 batch B spec)."""

from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

STAMP_TAX_RATE = 0.0005  # Seller stamp duty: 0.5‰ of turnover.
COMMISSION_RATE = 0.00025  # Per side, before the minimum.
MIN_COMMISSION = Decimal("5")
TRANSFER_FEE_RATE = Decimal("0.00001")

Side = Literal["buy", "sell"]


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def fill_price(side: Side, close: Decimal, slippage_bps: Decimal) -> Decimal:
    return close * (1 + (slippage_bps if side == "buy" else -slippage_bps) / 10000)


def cash_delta(side: Side, shares: int, price: Decimal) -> Decimal:
    """Settle one proposed fill at its slippage-adjusted price, in CNY."""
    turnover = _cents(shares * price)
    commission = max(MIN_COMMISSION, _cents(turnover * Decimal(str(COMMISSION_RATE))))
    fees = commission + _cents(turnover * TRANSFER_FEE_RATE)
    if side == "buy":
        return -turnover - fees
    return turnover - fees - _cents(turnover * Decimal(str(STAMP_TAX_RATE)))
