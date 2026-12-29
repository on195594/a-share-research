"""Which numbers a continuation changed since the report it follows, read from both reports' frozen inputs.

It says what differs, never why: the program does not know the reason, and the buying terms also include wording it does
not compare. The stance stays out, because an author must not inherit the last answer.
"""
from collections.abc import Mapping
from decimal import Decimal
from typing import TypedDict

from a_share_research import stance as stances, valuation


class Change(TypedDict):
    item: str
    before: str
    after: str


class Revisions(TypedDict):
    changed: list[Change]
    not_compared: list[str]  # Why some numbers are missing here; an empty `changed` says nothing about those.


class Outcome(TypedDict):
    hurdle_price: float
    annual_return_pct: float
    meets: bool  # Judged before rounding, so it can disagree with what the two rounded numbers suggest.


class Restored(Change):
    outcome: Outcome | None  # None when the previous number cannot be priced here.
    crosses: bool


class Restorations(TypedDict):
    current: Outcome
    items: list[Restored]


def pricing(value, hurdle) -> dict | None:
    """The assumptions behind a price, or None when the report did not price or an old record is incomplete."""
    if not isinstance(value, Mapping) or "not_priced" in value or hurdle is None or hurdle <= 0:
        return None
    scenarios = value.get("scenarios")
    inputs = ("basis", "years", "payout_pct")
    fields = ("profit", "exit_pe", "probability")
    if scenarios is None or any(k not in value for k in inputs):
        return None
    anchored = {}
    for name in valuation.SCENARIOS:
        scenario = scenarios.get(name)
        if scenario is None or any(k not in scenario for k in fields):
            return None
        anchored[name] = {k: scenario[k] for k in fields}
    return {**{k: value[k] for k in inputs}, "scenarios": anchored, "hurdle_price": round(float(hurdle), 2)}


FORECAST_FIELDS = ("metric", "period", "low", "high", "confidence")


def terms(report: Mapping, hurdle=None) -> dict:
    """The comparable numbers of a saved report, or of a draft whose hurdle price the host has just computed."""
    value = report.get("valuation")
    forecasts = [item.get("forecast") or {} for item in report.get("checkpoints") or []]
    out: dict = {"forecasts": [{k: f[k] for k in FORECAST_FIELDS} for f in forecasts if all(k in f for k in FORECAST_FIELDS)]}
    if isinstance(value, Mapping) and "not_priced" in value:
        out["not_priced"] = True
    elif priced := pricing(value, stances.hurdle_price(report) if hurdle is None else hurdle):
        out["valuation"] = priced
    return out


def _number(value) -> str:
    """The input as given: rounding here would show two different inputs as one."""
    return f"{Decimal(str(value)).normalize():f}"


def _pricing_items(value: dict, years: list[int], same_basis: bool) -> dict[str, str]:
    out = {"利润口径": "扣非归母净利润" if value["basis"] == "core_profit" else "归母净利润",
           "测算年度": f"{value['years'][0]}–{value['years'][-1]}"}
    if same_basis:
        for name, scenario in value["scenarios"].items():
            profit = dict(zip(value["years"], scenario["profit"]))
            if years:
                span = f"{years[0]}–{years[-1]}" if len(years) > 1 else f"{years[0]}"
                out[f"{name}情景 {span} 年利润"] = " / ".join(_number(profit[y]) for y in years) + " 亿元"
            out[f"{name}情景退出市盈率"] = f"{_number(scenario['exit_pe'])} 倍"
            out[f"{name}情景概率"] = f"{_number(scenario['probability'])}%"
        out["派息率"] = f"{_number(value['payout_pct'])}%"
    return out | {"期望回报门槛价": f"{value['hurdle_price']:.2f} 元"}


def _forecast_items(forecasts: list[dict], shared: set[str], table: list) -> dict[str, str]:
    rows = {r["id"]: r for r in table}
    out = {}
    for f in forecasts:
        if f["period"] in shared:
            row = rows.get(f["metric"], {})
            amount = f"{_number(f['low'])} 至 {_number(f['high'])} {row.get('unit', '')}".rstrip()
            out[f"{f['period']} {row.get('label', f['metric'])}预测"] = f"{amount}（把握 {_number(f['confidence'])}%）"
    return out


def compare(before: Mapping, after: Mapping, table: list) -> Revisions:
    """Every compared number that differs. Profit is matched by calendar year and only on one profit basis."""
    # A period disclosed in between is settled, not revised, so only periods both reports forecast are compared.
    earlier, later = before.get("forecasts") or [], after.get("forecasts") or []
    shared = {f["period"] for f in earlier} & {f["period"] for f in later}
    old, new = _forecast_items(earlier, shared, table), _forecast_items(later, shared, table)
    not_compared = []
    was, now = before.get("valuation"), after.get("valuation")
    if was and now:
        years = sorted(set(was["years"]) & set(now["years"]))
        same_basis = was["basis"] == now["basis"]
        if not same_basis:
            not_compared.append("两次利润口径不同，情景利润、倍数和派息率不能直接比较")
        old, new = (_pricing_items(side, years, same_basis) | items for side, items in ((was, old), (now, new)))
    elif (was or before.get("not_priced")) and (now or after.get("not_priced")):
        old, new = ({"定价": "已定价" if side else "不定价"} | items for side, items in ((was, old), (now, new)))
    else:
        not_compared.append("上次或本次没有可比的估值记录")
    return {"changed": [{"item": k, "before": old.get(k, "未设"), "after": new.get(k, "未设")}
                        for k in old | new if old.get(k) != new.get(k)],
            "not_compared": not_compared}


def _outcome(priced: Mapping, table: list, market_date: str) -> Outcome:
    calc = valuation.compute_validated(priced, table, market_date)
    v2 = calc["v2"]
    return {"hurdle_price": round(v2["support_below"], 2), "annual_return_pct": round(v2["annual_return"] * 100, 2),
            "meets": calc["close"] <= v2["support_below"]}


def restorations(before: Mapping, after: Mapping, table: list, market_date: str) -> Restorations | None:
    """Put one changed assumption at a time back into this draft's pricing, at the same price and horizon.

    For the reviewer only. None when the two reports did not price the same basis and years: a multiple or a
    probability then belongs to another exit.
    """
    was, now = before.get("valuation"), after.get("valuation")
    if not was or not now or (was["basis"], was["years"]) != (now["basis"], now["years"]):
        return None
    scenarios, old = now["scenarios"], was["scenarios"]
    span = f"{now['years'][0]}–{now['years'][-1]}"
    variants = {"派息率": now | {"payout_pct": was["payout_pct"]}}
    texts = [_pricing_items(side, side["years"], True) for side in (was, now)]
    # Probabilities must move together. Multiple profit (or PE) revisions can jointly cross
    # the hurdle even if no one scenario does. Avoid repeating a single changed scenario.
    for key, label in (("probability", "概率"), ("profit", f" {span} 年利润"), ("exit_pe", "退出市盈率")):
        changed = {n: s | {key: old[n][key]} for n, s in scenarios.items() if s[key] != old[n][key]}
        if key != "probability":
            for name, replacement in changed.items():
                variants[f"{name}情景{label}"] = now | {"scenarios": scenarios | {name: replacement}}
        if len(changed) > 1:
            group = f"三情景{label}"
            variants[group] = now | {"scenarios": scenarios | changed}
            for shown in texts:
                shown[group] = " / ".join(f"{n} {shown[f'{n}情景{label}']}" for n in valuation.SCENARIOS)
    current = _outcome(now, table, market_date)
    items: list[Restored] = []
    for label, priced in variants.items():
        if priced == now:
            continue
        try:
            outcome = _outcome(priced, table, market_date)
        except valuation.CalculationError:
            outcome = None
        items.append({"item": label, "before": texts[0][label], "after": texts[1][label], "outcome": outcome,
                      "crosses": outcome is not None and outcome["meets"] != current["meets"]})
    return {"current": current, "items": items}
