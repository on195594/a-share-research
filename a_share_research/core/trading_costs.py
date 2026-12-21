"""Shared A-share transaction cost assumptions (2026-11-01 batch B spec)."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal
from zoneinfo import ZoneInfo

from a_share_research.core import boards

STAMP_TAX_RATE = 0.0005  # Seller stamp duty on stocks: 0.5‰ of turnover.
STAMP_TAX_CUT = datetime(2023, 8, 28, tzinfo=ZoneInfo('Asia/Shanghai'))  # Halved from 1‰ for trades from this day.
STAMP_TAX_RATE_BEFORE_CUT = Decimal("0.001")
COMMISSION_RATE = 0.00025  # Per side, before the minimum; the same broker rate applies to exchange funds.
MIN_COMMISSION = Decimal("5")
TRANSFER_FEE_RATE = Decimal("0.00001")  # CSDC transfer fee on stocks, both sides.

Side = Literal["buy", "sell"]


def stamp_tax_rate(at: datetime) -> Decimal:
    """Statutory seller stamp duty on stocks for a trade at this time."""
    return Decimal(str(STAMP_TAX_RATE)) if at >= STAMP_TAX_CUT else STAMP_TAX_RATE_BEFORE_CUT


@dataclass(frozen=True)
class FillSettlement:
    """Exact Decimal settlement breakdown of one executed fill against a reference price."""

    fill_price: Decimal
    market_value: Decimal
    commission: Decimal
    transfer_fee: Decimal
    stamp_tax: Decimal
    fees: Decimal
    slippage_yuan: Decimal
    known_cost: Decimal
    cash_delta: Decimal


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def fill_price(side: Side, reference_price: Decimal, slippage_bps: Decimal) -> Decimal:
    return reference_price * (1 + (slippage_bps if side == "buy" else -slippage_bps) / 10000)


def settle(side: Side, code: str, shares: int, reference_price: Decimal, slippage_bps: Decimal) -> FillSettlement:
    """Apply slippage and round the turnover and each fee to cents once per fill."""
    price = fill_price(side, reference_price, slippage_bps)
    market_value = reference_price * shares
    turnover = _cents(shares * price)
    commission = max(MIN_COMMISSION, _cents(turnover * Decimal(str(COMMISSION_RATE))))
    # SSE ETF guidance and CSDC's Shanghai schedule (2026-12-01): secondary-market
    # ETF fills pay neither stamp duty nor stock transfer fees. Basket transfers on creation/redemption are separate.
    stock = not boards.exchange_fund(code)
    transfer_fee = _cents(turnover * TRANSFER_FEE_RATE) if stock else Decimal(0)
    stamp_tax = _cents(turnover * Decimal(str(STAMP_TAX_RATE))) if (side == "sell" and stock) else Decimal(0)
    fees = commission + transfer_fee + stamp_tax
    delta = -turnover - fees if side == "buy" else turnover - fees
    known_cost = (market_value - delta) if side == "sell" else (-delta - market_value)
    slippage_yuan = known_cost - fees
    return FillSettlement(
        fill_price=price, market_value=market_value, commission=commission, transfer_fee=transfer_fee,
        stamp_tax=stamp_tax, fees=fees, slippage_yuan=slippage_yuan, known_cost=known_cost, cash_delta=delta,
    )


def cash_delta(side: Side, code: str, shares: int, price: Decimal) -> Decimal:
    """The supplied price already includes slippage."""
    return settle(side, code, shares, price, Decimal(0)).cash_delta


def max_buy_shares(code: str, budget_cash: Decimal, price: Decimal) -> int:
    """Largest whole-lot buy quantity whose cash outlay fits within ``budget_cash`` at ``price``."""
    if price <= 0 or budget_cash <= 0:
        return 0
    lot = boards.LOT
    minimum = boards.minimum(code)
    lots = range(minimum // lot, int(budget_cash // (price * lot)) + 1)
    index = bisect_right(lots, budget_cash, key=lambda n: -cash_delta("buy", code, n * lot, price))
    return lots[index - 1] * lot if index else 0


def covering_sale(code: str, need: Decimal, shares: int, price: Decimal) -> int | None:
    """Fewest shares, in whole lots or the whole supplied holding, whose net proceeds cover ``need``."""
    if need <= 0:
        return 0
    if shares <= 0 or price <= 0:
        return None
    quantities = [*range(boards.LOT, shares, boards.LOT), shares]
    index = bisect_left(quantities, need, key=lambda n: cash_delta("sell", code, n, price))
    return quantities[index] if index < len(quantities) else None


def funding_sale_shares(
    buy_code: str, buy_shares: int, buy_price: Decimal, available_cash: Decimal,
    funding_code: str, funding_shares: int, funding_price: Decimal,
) -> int | None:
    """Fewest funding-holding shares covering the cash shortfall of a buy leg; 0 if cash suffices, None if short."""
    need = -cash_delta("buy", buy_code, buy_shares, buy_price) - available_cash
    return covering_sale(funding_code, need, funding_shares, funding_price)
