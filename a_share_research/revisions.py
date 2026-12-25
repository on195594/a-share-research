"""What a continuation changed in its assumptions, computed from both reports' frozen numbers.

Prose that says "the buying terms are unchanged" is not evidence: the author's prior.json, the reviewer's prompt and every
reader of the report take the answer from here. The stance stays out, because an author must not inherit the last answer.
"""
from collections.abc import Mapping
from typing import TypedDict

from a_share_research import stance as stances, valuation

HURDLE = "期望回报门槛价"


class Change(TypedDict):
    item: str
    before: str
    after: str


class Revisions(TypedDict):
    changed: list[Change]
    unchanged: list[str]
    compared: bool  # False: a report did not record comparable assumptions, so silence here means nothing.
    hurdle_only: bool  # The price moved with the market date, share count or payouts already made; no assumption did.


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
    return {**{k: value[k] for k in inputs}, "scenarios": anchored, "hurdle_price": round(float(hurdle), 4)}


def terms(report: Mapping, hurdle=None) -> dict:
    """The comparable numbers of a saved report, or of a draft whose hurdle price the host has just computed."""
    value = report.get("valuation")
    out: dict = {"forecasts": [{k: item["forecast"][k] for k in ("metric", "period", "low", "high")}
                               for item in report.get("checkpoints") or [] if "forecast" in item]}
    if isinstance(value, Mapping) and "not_priced" in value:
        out["not_priced"] = True
    elif priced := pricing(value, stances.hurdle_price(report) if hurdle is None else hurdle):
        out["valuation"] = priced
    return out


def _number(value) -> str:
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _valuation_items(value: dict) -> dict[str, str]:
    out = {"利润口径": "扣非归母净利润" if value["basis"] == "core_profit" else "归母净利润",
           "测算年度": f"{value['years'][0]}–{value['years'][-1]}"}
    for name, scenario in value["scenarios"].items():
        out[f"{name}情景利润"] = " / ".join(map(_number, scenario["profit"])) + " 亿元"
        out[f"{name}情景退出市盈率"] = f"{_number(scenario['exit_pe'])} 倍"
        out[f"{name}情景概率"] = f"{_number(scenario['probability'])}%"
    return out | {"派息率": f"{_number(value['payout_pct'])}%", HURDLE: f"{value['hurdle_price']:.2f} 元"}


def _forecast_items(before: list[dict], after: list[dict], table: list) -> tuple[dict[str, str], dict[str, str]]:
    """Forecast ranges for the periods both reports looked at; a period disclosed in between is settled, not revised."""
    shared = {f["period"] for f in before} & {f["period"] for f in after}
    rows = {r["id"]: r for r in table}

    def ranges(forecasts):
        out: dict[str, str] = {}
        for f in forecasts:
            if f["period"] in shared:
                row = rows.get(f["metric"], {})
                out[f"{f['period']} {row.get('label', f['metric'])}预测"] = (
                    f"{_number(f['low'])} 至 {_number(f['high'])} {row.get('unit', '')}".rstrip())
        return out
    return ranges(before), ranges(after)


def compare(before: Mapping, after: Mapping, table: list) -> Revisions:
    """Every assumption of either report, split by whether the reader would see a different number."""
    old, new = _forecast_items(before.get("forecasts") or [], after.get("forecasts") or [], table)
    was, now = before.get("valuation"), after.get("valuation")
    missing = "未设"
    if was and now:
        old, new = _valuation_items(was) | old, _valuation_items(now) | new
    elif (was or before.get("not_priced")) and (now or after.get("not_priced")):
        old, new = ({"定价": "已定价" if side else "不定价"} | items for side, items in ((was, old), (now, new)))
    changed: list[Change] = [{"item": k, "before": old.get(k, missing), "after": new.get(k, missing)}
                             for k in old | new if old.get(k) != new.get(k)]
    assumptions = {c["item"] for c in changed if not c["item"].endswith("预测")}
    return {"changed": changed, "unchanged": [k for k in old if old[k] == new.get(k)],
            "compared": bool((was or before.get("not_priced")) and (now or after.get("not_priced"))),
            "hurdle_only": assumptions == {HURDLE}}
