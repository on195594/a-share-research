"""Forecasts attached to checkpoints: report-time structure validation and period helpers.

A checkpoint may carry {"metric": "T.xxx", "period": "YYYY-MM-DD", "low": n, "high": n, "confidence": 60|75|90}:
a closed interval for one financial-table row in the next periodic report, in that row's unit.
Post-disclosure V1 scoring runs offline via scripts/judgment_scoring_offline.py. See docs/judgment-validation.md.
"""
from decimal import Decimal
from typing import Literal, get_args

from a_share_research import valuation
from a_share_research.core.market_data import QUARTER_ENDS

Confidence = Literal[60, 75, 90]
CONFIDENCE = get_args(Confidence)
MIN_FORECASTS = 2


def next_period(period: str) -> str:
    """Quarter end after `period` ("2026-09-30" → "2026-12-31")."""
    year, index = int(period[:4]), QUARTER_ENDS.index(period[5:])
    return f"{year + 1}-{QUARTER_ENDS[0]}" if index == 3 else f"{year}-{QUARTER_ENDS[index + 1]}"


def base_period(table: list[dict]) -> str | None:
    """Latest period of the income table the report was written on."""
    rows = {r["id"]: r for r in table}
    values = (rows.get("T.revenue") or {}).get("values") or {}
    return max(values) if values else None


def _number(value) -> Decimal | None:
    return valuation.finite_number(value, accepted=(int, float, str))


def problems(forecast, table: list[dict]) -> list[str]:
    """Why one forecast object is malformed; empty when it can be scored mechanically later."""
    if not isinstance(forecast, dict):
        return ["forecast 必须是对象"]
    rows = {r["id"]: r for r in table if r["id"].startswith("T.")}
    out = []
    metric = forecast.get("metric")
    if metric not in rows:
        out.append(f"forecast.metric 须是资料财务表中的 T.* 行标识，可用：{'、'.join(sorted(rows))}")
    base = base_period(table)
    expected = next_period(base) if base else None
    if forecast.get("period") != expected:
        out.append(f"forecast.period 须是下一期定期报告的期间键 {expected}")
    low, high = _number(forecast.get("low")), _number(forecast.get("high"))
    if low is None or high is None:
        out.append("forecast.low 与 forecast.high 须都是数字（闭区间，单位同该行）")
    elif low > high:
        out.append("forecast.low 不能大于 forecast.high")
    if forecast.get("confidence") not in CONFIDENCE:
        out.append(f"forecast.confidence 须是 {CONFIDENCE} 之一（实际值落入区间的把握，%）")
    return out


def count_problem(checkpoints) -> str | None:
    """At least MIN_FORECASTS checkpoints must carry a forecast (or all of them, when there are fewer)."""
    if not isinstance(checkpoints, list):
        return None
    have = sum(isinstance(c, dict) and "forecast" in c for c in checkpoints)
    need = min(MIN_FORECASTS, len(checkpoints))
    return None if have >= need else f"至少 {need} 条检查点须带 forecast（当前 {have} 条）"
