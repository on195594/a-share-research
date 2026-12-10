"""Research stance: a structured, later-scored answer to "act now or wait for what" (judgment validation V4).

New reports choose 现在分批, 等价格 or 回避. A next-disclosure add_trigger is optional for
现在分批 and never blocks the first tranche. Legacy 等证据 remains readable and scoreable.

Position sizing stays with the policy layer; real orders stay solely with the account owner. See docs/judgment-validation.md.
"""
from datetime import date
from decimal import Decimal, DecimalException, InvalidOperation, localcontext
from math import isfinite

from a_share_research import forecasts, valuation

ACTIONS = ("现在分批", "等价格", "回避")
OPERATORS = (">=", "<=")
WAIT_MONTHS = 6
# Same-version reruns on one market day moved the v2 hurdle by up to ±5.5% around its midpoint (11-05: 新乳业
# 15.89–17.74 around a 16.90 close flipped 现在分批/等价格). Within this band the side of the hurdle is not
# treated as a stable judgment. Owner-approved 5%; it narrows the noise, it does not remove it.
BOUNDARY = Decimal("0.05")
# Refresh disclosures in a wider band so research can finish before the price reaches the buy range.
REFRESH_DISTANCE = Decimal('0.25')


def stance_add_trigger(frozen: dict) -> dict | None:
    """Project a checkpoint from either generation of the frozen stance contract."""
    return frozen.get("trigger" if frozen.get("action") == "等证据" else "add_trigger")


def stance_summary(card: dict | None, valuation: dict) -> dict:
    """Read the frozen stance and the probability-weighted return at the current close."""
    frozen = (card or {}).get("stance_calc") or {}
    v2 = valuation.get("v2") or {}
    return {
        "stance_action": frozen.get("action"),
        "stance_add_trigger": stance_add_trigger(frozen),
        "stance_price": frozen.get("price"),
        "stance_valid_until": frozen.get("valid_until"),
        "expected_return": v2.get("annual_return"),
        "v2_zone": v2.get("zone"),
    }


def active_wait_price(row: dict, snapshot_date: date) -> float | None:
    if (row["stance_action"] == "等价格" and row["stance_valid_until"]
            and snapshot_date.isoformat() <= row["stance_valid_until"]):
        return row["stance_price"]
    return None


def hurdle_price(card: dict) -> float | None:
    """Read the frozen valuation's support price."""
    return ((card.get('valuation_calc') or {}).get('v2') or {}).get('support_below')


def buy_threshold(row: dict, hurdle, day: date) -> float | None:
    """Use the active wait price through expiry, then the valuation hurdle."""
    wait = active_wait_price(row, day)
    value = valuation.finite_number(hurdle if wait is None else wait)
    return float(value) if value is not None and value > 0 else None


def card_threshold(card: dict, day: date) -> float | None:
    """Read the buy threshold in effect on the given day from a frozen card."""
    return buy_threshold(stance_summary(card, {}), hurdle_price(card), day)


def within_distance(close, threshold, distance: Decimal) -> bool:
    """Whether the close is at or below the threshold plus the allowed distance."""
    price = valuation.finite_number(close)
    limit = valuation.finite_number(threshold)
    return price is not None and price > 0 and limit is not None and limit > 0 and price <= limit * (1 + distance)


def on_boundary(valuation_calc) -> bool | None:
    """True when the close sits within BOUNDARY of the hurdle; None when there is no priced hurdle."""
    calc = valuation_calc if isinstance(valuation_calc, dict) else {}
    v2 = calc.get("v2") if isinstance(calc.get("v2"), dict) else {}
    close, hurdle = calc.get("close"), v2.get("support_below")
    if not all(isinstance(v, int | float) and not isinstance(v, bool) and v > 0 for v in (close, hurdle)):
        return None
    # Decimal on the shown values keeps the band edge exact (105 vs 100 is on it, not 5.000…04% off).
    return abs(Decimal(str(close)) / Decimal(str(hurdle)) - 1) <= BOUNDARY


def flip_distance(valuation_calc) -> float | None:
    """Uniform exit-cap change reaching the v2 hurdle, with dividends and probabilities fixed.

    A signed ratio, not a probability: negative means lower exit values, positive means higher.
    Inputs must describe one price/date basis; incomplete or infeasible valuations return None.
    """
    if not isinstance(valuation_calc, dict) or valuation_calc.get("not_priced") or "error" in valuation_calc:
        return None
    try:
        calc = valuation_calc
        v2 = calc["v2"]
        close, cap, r, horizon, hurdle = (_number(v) for v in
                                        (calc["close"], calc["market_cap"], calc["r"],
                                         calc["horizon"], v2["support_below"]))
        if any(v is None for v in (close, cap, r, horizon, hurdle)):
            return None
        if min(close, cap, horizon, hurdle) <= 0 or r <= -1:
            return None
        with localcontext() as context:
            context.prec = 40
            weights, exits, dividends = [], [], []
            for name in valuation.SCENARIOS:
                scenario = calc["scenarios"][name]
                weight, exit_cap, dividend = (_number(v) for v in
                                             (v2["probabilities"][name], scenario["exit_cap"], scenario["dividends"]))
                if any(v is None for v in (weight, exit_cap, dividend)):
                    return None
                if weight < 0 or exit_cap + dividend < 0:
                    return None
                weights.append(weight)
                exits.append(weight * exit_cap)
                dividends.append(weight * dividend)
            expected_exit, expected_dividends = sum(exits), sum(dividends)
            if sum(weights) != 1 or expected_exit <= 0:
                return None
            k = (cap * (1 + r) ** horizon - expected_dividends) / expected_exit
            if k <= 0:
                return None
            distance = float(k - 1)
            return distance if isfinite(distance) else None
    except (KeyError, TypeError, DecimalException, OverflowError, ValueError):
        return None


def _number(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def trigger_problems(trigger, table: list[dict]) -> list[str]:
    if not isinstance(trigger, dict) or set(trigger) != {"metric", "period", "op", "value"}:
        return ['add_trigger 检查点须为: {"metric": "T.* 行标识", "period": "下一期期间键", "op": ">= 或 <=", "value": 数字}']
    out = []
    rows = {r["id"] for r in table if r["id"].startswith("T.")}
    if not isinstance(trigger["metric"], str) or trigger["metric"] not in rows:
        out.append(f"stance.add_trigger.metric 须是资料财务表中的 T.* 行标识，可用：{'、'.join(sorted(rows))}")
    base = forecasts.base_period(table)
    expected = forecasts.next_period(base) if base else None
    if trigger["period"] != expected:
        out.append(f"stance.add_trigger.period 须是下一期定期报告的期间键 {expected}（累计口径同财务表）")
    if trigger["op"] not in OPERATORS:
        out.append("stance.add_trigger.op 须是 >= 或 <=，表示达到该阈值才加后续批次")
    if _number(trigger["value"]) is None:
        out.append("stance.add_trigger.value 须是有限数字，单位同该行")
    return out


def wait_price(value, table: list[dict], market_date: str) -> tuple[float | None, str | None]:
    """The v2 hurdle price for 等价格, or why the stance cannot be a price wait."""
    if not isinstance(value, dict) or "not_priced" in value:
        return None, "等价格需要三情景估值；未定价时请选择现在分批或回避，并说明依据与风险"
    try:
        calc = valuation.compute(value, table, market_date)
    except ValueError as exc:
        return None, f"等价格需要可测算的三情景估值：{exc}"
    price = calc["v2"]["support_below"]
    if price is None or price <= 0:
        shown = "无" if price is None else f"{price:.2f} 元"
        return price, (f"期望回报门槛价（{shown}）非正数，等价格不成立："
                       "请选择现在分批或回避，并说明依据与风险")
    if calc["close"] <= price:
        return price, (f"现价 {calc['close']:g} 元已不高于期望回报门槛价 {price:.2f} 元，等价格不成立："
                       "请选择现在分批或回避，并说明依据与风险")
    return price, None


def problems(stance, table: list[dict], value, market_date: str) -> list[str]:
    """Structure only; the stance text and cites use checking's ordinary item checks."""
    if not isinstance(stance, dict):
        return ['stance 须为 {"action": "现在分批 | 等价格 | 回避", "text": "理由", "cites": [出处]}']
    out = []
    action = stance.get("action")
    if action not in ACTIONS:
        out.append(f"stance.action 须是 {'、'.join(ACTIONS)} 之一")
    allowed = {"action", "text", "cites"}
    if action == "现在分批" and "add_trigger" in stance:
        allowed.add("add_trigger")
    if set(stance) != allowed:
        out.append("stance 只含 action、text、cites；现在分批可另带 add_trigger"
                   + ("；等价格的价格由程序按估值计算，不要填写" if action == "等价格" else ""))
    if "add_trigger" in allowed:
        out += trigger_problems(stance["add_trigger"], table)
    if action == "等价格":
        _, problem = wait_price(value, table, market_date)
        if problem:
            out.append(problem)
    return out


def met(trigger: dict, actual) -> bool | None:
    """Whether a disclosed table value (stored as text) satisfies an evidence trigger; None if absent."""
    threshold = _number(trigger["value"])
    actual = valuation.finite_number(actual)
    if actual is None or threshold is None:
        return None
    return actual >= threshold if trigger["op"] == ">=" else actual <= threshold
