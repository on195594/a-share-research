"""What later happened to the profit of companies that had just grown this much. A reference for scenarios, not a forecast.

The table is rebuilt by scripts/base_rates.py and changes only with a release, so every report can be traced to it.
"""
from datetime import date, timedelta
import json
from pathlib import Path

import pandas as pd

TABLE = Path(__file__).with_name("base_rates.json")
PERCENTILES = (25, 50, 75)
ROW = "M.profit_base_p"
YEAR_AGO_TOLERANCE = timedelta(days=14)


def growth(history: pd.DataFrame, market_date: str) -> float | None:
    """Trailing attributable profit against a year earlier, both read off market value and multiple as the table does."""
    pe = pd.to_numeric(history["pe_ttm"])
    profit = pd.Series((pd.to_numeric(history["total_mv"]) / pe.where(pe > 0)).to_numpy(),
                       index=pd.to_datetime(history["trade_date"])).sort_index()
    ago = date.fromisoformat(market_date) - timedelta(days=365)
    now, before = profit[market_date:market_date], profit[str(ago - YEAR_AGO_TOLERANCE):str(ago)]
    if now.empty or before.empty:
        return None
    value = now.iloc[-1] / before.iloc[-1] - 1
    return None if pd.isna(value) else float(value)


def bucket(value: float) -> dict:
    return next(b for b in json.loads(TABLE.read_text(encoding="utf-8"))["buckets"] if b["to"] is None or value <= b["to"])


def describe(chosen: dict) -> str:
    low, high = (None if edge is None else f"{edge * 100:g}%" for edge in (chosen["above"], chosen["to"]))
    return f"超过 {low}" if high is None else f"不高于 {high}" if chosen["above"] <= -1 else f"{low} 至 {high}"


def band(change: float, reference: dict) -> str:
    """The quartile band of one scenario's third-year profit change."""
    below = [p for p in PERCENTILES if change > reference[f"p{p}"]]
    return (f"低于 P{PERCENTILES[0]}" if not below else f"高于 P{PERCENTILES[-1]}" if len(below) == len(PERCENTILES)
            else f"P{below[-1]}–P{PERCENTILES[len(below)]}")
