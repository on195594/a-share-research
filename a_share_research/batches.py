"""Saved candidate batch values shared by the worker and web."""

import json
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, TypeAdapter, model_validator

from a_share_research.core import stock_codes

Code = Annotated[str, Field(pattern=stock_codes.CODE_RE.pattern)]
PositiveId = Annotated[StrictInt, Field(gt=0)]


class Value(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TrackedGroup(Value):
    codes: list[Code]
    seats: PositiveId
    candidates: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def seat_allocation(self):
        if len(self.codes) > self.seats or len({stock_codes.normalize_key(code) for code in self.codes}) != len(self.codes):
            raise ValueError("批次组的代码须唯一，且公司数不能超过席位数")
        return self


_GROUPS = TypeAdapter(dict[str, TrackedGroup])


ENTERED = ("tracking", "closed")
# One wording for the batch pages and the scheduled pushes that name a batch.
STATUS_LABELS = {"queued": "排队中", "screening": "全市场初筛中", "frozen": "已冻结，等待入场",
                 "tracking": "模拟跟踪中", "closed": "模拟结束", "failed": "失败"}
ANNUAL_VERSION = "screen-v1.6"
POLL_COLUMNS = ("id", "request_id", "status", "step", "rule", "groups", "h1_meta", "entry", "marks", "frozen_at")


def horizons_complete(rule: dict, marks: dict) -> bool:
    return all(f"{months}m" in marks.get("horizons", {}) for months in rule["horizons_months"])


def load(row) -> dict:
    batch = dict(row)
    for key in ("rule", "universe", "entry", "marks", "coverage", "h1_meta"):
        if key in batch:
            batch[key] = json.loads(batch[key]) if batch[key] is not None else None
    groups = _GROUPS.validate_json(batch["groups"])
    batch["groups"] = {name: group.model_dump(mode="json", exclude_none=True) for name, group in groups.items()}
    return batch


def group_return(entry: dict, mark: dict, codes: list[str], seats: int, cost: float) -> float | None:
    """Equal-weight unit NAV return: unfilled or empty seats are cash; cost applied once on the whole group."""
    if seats <= 0:
        return None
    total = 0.0
    for code in codes:
        e, m = entry["prices"].get(code, {}), mark["prices"].get(code)
        if e.get("filled") and m:
            total += m["close"] * m["adj"] / (e["open"] * e["adj"])
        else:
            total += 1.0
    total += seats - len(codes)
    return (total / seats) * (1 - cost) - 1


def _ordered_halves(batch: dict) -> tuple[list[str], list[str]]:
    order = (batch.get("h1_meta") or {}).get("order") or []
    half = len(order) // 2
    return order[:half], order[len(order) - half:]


def ranking_halves(batch: dict) -> tuple[list[str], list[str]] | None:
    """Use frozen halves when present and otherwise split the forced order, omitting its odd middle."""
    top, bottom = _ordered_halves(batch)
    groups = batch["groups"]
    top = groups.get("TOP", {}).get("codes", top)
    bottom = groups.get("BOTTOM", {}).get("codes", bottom)
    return (top, bottom) if top and bottom else None


def returns(batch: dict) -> dict | None:
    entry, mark, rule = batch.get("entry"), (batch.get("marks") or {}).get("latest"), batch["rule"]
    if not entry or not mark:
        return None
    out = {name: group_return(entry, mark, group["codes"], group["seats"], rule["cost"])
           for name, group in batch["groups"].items()}
    for name, codes in zip(("TOP", "BOTTOM"), _ordered_halves(batch), strict=True):
        if codes and name not in out:
            out[name] = group_return(entry, mark, codes, len(codes), rule["cost"])
    for code, b in mark["benchmarks"].items():
        out[code] = b["value"] / entry["benchmarks"][code]["value"] - 1
    return {"date": mark["date"], "values": out}


FROZEN_BY = {"owner": "所有者确认", "auto": "草案生成后按模型草案自动冻结，未经人工确认",
             "delegate": "所有者授权 Claude 代为冻结"}


NEW_RULE = {
    "version": ANNUAL_VERSION,
    "min_list_years": 3,
    "min_total_mv_yi": 100,
    "min_avg_amount_yi": 1,
    "amount_days": 20,
    "momentum_days": 60, "drawdown_flag": -0.3,  # recorded and shown, never scored
    # Recorded and shown, never scored: in the 2016–2025 backtest these picks lagged the rest (docs/judgment-validation.md#历史回测).
    "windfall_flag": {"min_growth": 0.5, "max_pe": 10},
    "weights": {"roe": 0.2, "cash": 0.2, "growth": 0.2, "pe": 0.4},
    "industry": "SW2021 L1",
    "min_group": 10,
    "q20": 20, "q20_per_industry": 3,
    "cost": 0.002,
    "benchmarks": {"H00906.CSI": "中证800全收益", "H00300.CSI": "沪深300全收益", "H00852.CSI": "中证1000全收益"},
    "horizons_months": [3, 6, 12],
    "cyclical_industries": ["有色金属", "基础化工", "煤炭", "钢铁", "石油石化", "建筑材料"],
    "small": {"min_total_mv_yi": 30, "max_total_mv_yi": 100, "min_avg_amount_yi": 0.3,
              "q20": 10, "q20_per_industry": 2},
}


def entry_codes(batch: dict) -> list[str]:
    codes = [code for group in batch["groups"].values() for code in group["codes"]]
    codes.extend((batch.get("h1_meta") or {}).get("order") or [])
    return list(dict.fromkeys(codes))


def small_rule(rule: dict) -> dict:
    return rule | rule["small"]
