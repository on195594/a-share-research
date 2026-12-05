"""Shared A-share transaction cost assumptions (2026-11-01 batch B spec)."""

from bisect import bisect_left
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from a_share_research.core import boards

STAMP_TAX_RATE = 0.0005  # Seller stamp duty on stocks: 0.5‰ of turnover.
COMMISSION_RATE = 0.00025  # Per side, before the minimum; the same broker rate applies to exchange funds.
MIN_COMMISSION = Decimal("5")
TRANSFER_FEE_RATE = Decimal("0.00001")  # CSDC transfer fee on stocks, both sides.

Side = Literal["buy", "sell"]


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def fill_price(side: Side, close: Decimal, slippage_bps: Decimal) -> Decimal:
    return close * (1 + (slippage_bps if side == "buy" else -slippage_bps) / 10000)


def cash_delta(side: Side, code: str, shares: int, price: Decimal) -> Decimal:
    """Settle one proposed fill at its slippage-adjusted price, in CNY."""
    turnover = _cents(shares * price)
    fees = max(MIN_COMMISSION, _cents(turnover * Decimal(str(COMMISSION_RATE))))
    # SSE ETF guidance and CSDC's Shanghai schedule (2026-12-01): secondary-market
    # ETF fills pay neither stamp duty nor stock transfer fees. Basket transfers on creation/redemption are separate.
    stock = not boards.exchange_fund(code)
    if stock:
        fees += _cents(turnover * TRANSFER_FEE_RATE)
    if side == "buy":
        return -turnover - fees
    return turnover - fees - (_cents(turnover * Decimal(str(STAMP_TAX_RATE))) if stock else 0)


def covering_sale(code: str, need: Decimal, shares: int, price: Decimal) -> int | None:
    """Fewest shares, in whole lots or the whole supplied holding, whose net proceeds cover ``need``."""
    quantities = [*range(boards.LOT, shares, boards.LOT), shares]
    index = bisect_left(quantities, need, key=lambda n: cash_delta("sell", code, n, price))
    return quantities[index] if index < len(quantities) else None
