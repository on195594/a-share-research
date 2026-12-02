"""Pure, database-independent calculations for holding cash flows and PME."""

from __future__ import annotations

import math


def _finite_event_amount(value: object, field: str) -> float:
    """Read one persisted monetary field without silently accepting NaN/Inf."""
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"账本字段 {field} 非法")
    try:
        parsed = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"账本字段 {field} 非法") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"账本字段 {field} 非有限数值")
    return parsed


def ledger_cash_flows(events: list[tuple]) -> list[tuple[str, float]]:
    """Investor cash flows (buys negative) from all lifecycles' ledger events.

    Rows use ``event_type, event_date, shares, price, fees, tax, cash_amount``.
    """
    flows = []
    for event_type, event_date, shares, price, fees, tax, cash_amount, *_ in events:
        costs = _finite_event_amount(fees, "fees") + _finite_event_amount(tax, "tax")
        if event_type == "buy":
            flows.append((event_date, -(shares * price + costs)))
        elif event_type == "sell":
            flows.append((event_date, shares * price - costs))
        elif event_type == "dividend":
            flows.append((event_date, _finite_event_amount(cash_amount, "cash_amount")))
    return flows


def public_market_equivalent(
    flows: list[tuple[str, float]], closes: dict[str, float]
) -> float:
    """Net P&L had every ledger cash flow bought or sold the index instead.

    Each flow trades at the first index close on or after its date; the mirror
    is valued at the last close supplied, which must be the valuation date.
    """
    days = sorted(closes)
    units = 0.0
    for flow_date, flow in flows:
        trade_day = next((day for day in days if day >= flow_date), None)
        if trade_day is None:
            raise ValueError(f"指数在 {flow_date} 之后没有收盘价")
        units -= flow / closes[trade_day]
    return sum(flow for _, flow in flows) + units * closes[days[-1]]
