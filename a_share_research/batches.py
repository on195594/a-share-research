"""Saved candidate batch values shared by the worker and web."""

import json


ENTERED = ("tracking", "closed")
# One wording for the batch pages and the scheduled pushes that name a batch.
STATUS_LABELS = {"queued": "排队中", "screening": "全市场初筛中", "frozen": "已冻结，等待入场",
                 "tracking": "模拟跟踪中", "closed": "模拟结束", "failed": "失败"}
ANNUAL_VERSION = "screen-v1.6"
MECHANICAL_VERSIONS = {"screen-v1.4", "screen-v1.5", ANNUAL_VERSION}
# Worker projection: retain raw JSON for CAS, omit detail-only universe and coverage.
POLL_COLUMNS = ("id", "request_id", "status", "step", "rule", "q20", "q5", "selection", "l5",
                "entry", "marks", "s10", "sq3", "sl3", "frozen_at")


def horizons_complete(rule: dict, marks: dict) -> bool:
    return all(f"{months}m" in marks.get("horizons", {}) for months in rule["horizons_months"])


def load(row) -> dict:
    batch = dict(row)
    for key in ("rule", "universe", "q20", "q5", "selection", "l5", "entry", "marks",
                "s10", "sq3", "sl3", "coverage", "small_selection"):
        batch[key] = json.loads(batch[key]) if batch.get(key) else None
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


def ranking_halves(batch: dict) -> tuple[list[str], list[str]] | None:
    """Top and bottom half of the forced ranking; the middle code of an odd count belongs to neither."""
    order = (((batch.get("selection") or {}).get("ranking") or {}).get("order")) or []
    if len(order) < 2:
        return None
    half = len(order) // 2
    return order[:half], order[-half:]


def returns(batch: dict) -> dict | None:
    entry, mark, rule = batch.get("entry"), (batch.get("marks") or {}).get("latest"), batch["rule"]
    if not entry or not mark:
        return None
    q20 = [r["code"] for r in batch["q20"]]
    groups = {"Q20": (q20, len(q20))}
    if rule["version"] != ANNUAL_VERSION:
        groups = {"Q5": (batch["q5"], rule["picks"])} | groups
    if rule["version"] in MECHANICAL_VERSIONS:
        s10 = [r["code"] for r in batch["s10"]]
        if rule["version"] != ANNUAL_VERSION:
            groups["SQ3"] = (batch["sq3"], rule["small"]["picks"])
        groups["S10"] = (s10, len(s10))
    else:
        groups = {"L5": (batch["l5"]["codes"], rule["picks"])} | groups
        if halves := ranking_halves(batch):
            groups |= {"TOP": (halves[0], len(halves[0])), "BOTTOM": (halves[1], len(halves[1]))}
        if rule["version"] in {"screen-v1.2", "screen-v1.3"}:
            seats = rule["small"]["picks"]
            groups.update(SQ3=(batch["sq3"], seats), SL3=(batch["sl3"]["codes"], seats))
    out = {name: group_return(entry, mark, codes, seats, rule["cost"]) for name, (codes, seats) in groups.items()}
    for code, b in mark["benchmarks"].items():
        out[code] = b["value"] / entry["benchmarks"][code]["value"] - 1
    return {"date": mark["date"], "values": out}


FROZEN_BY = {"owner": "所有者确认", "auto": "草案生成后按模型草案自动冻结，未经人工确认",
             "delegate": "所有者授权 Claude 代为冻结"}


RULE = {
    "version": "screen-v1.1",  # v1.1 adds the windfall flag; scoring and picks unchanged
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
    "picks": 5, "picks_per_industry": 2,
    "cost": 0.002,  # flat round-trip cost on unit NAV
    "benchmarks": {"H00906.CSI": "中证800全收益", "H00300.CSI": "沪深300全收益"},
    "horizons_months": [3, 6, 12],
}

# RULE contains the original large-cap parameters; NEW_RULE is the rule frozen for new batches.
NEW_RULE = {k: v for k, v in RULE.items() if k not in ("picks", "picks_per_industry")} | {
    "version": ANNUAL_VERSION,
    "cyclical_industries": ["有色金属", "基础化工", "煤炭", "钢铁", "石油石化", "建筑材料"],
    "small": {"min_total_mv_yi": 30, "max_total_mv_yi": 100, "min_avg_amount_yi": 0.3,
              "q20": 10, "q20_per_industry": 2},
    "benchmarks": RULE["benchmarks"] | {"H00852.CSI": "中证1000全收益"},
}


def small_rule(rule: dict) -> dict:
    return rule | rule["small"]
