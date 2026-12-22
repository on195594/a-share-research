"""A1: validated scenario assumptions and reproducible Decimal valuation (no providers)."""
from copy import deepcopy
from datetime import date
from decimal import Decimal, DecimalException, InvalidOperation, localcontext
import re
from statistics import median

RULE = "valuation-v1"
RULE_V2 = "valuation-v2"  # shadow rule: probability-weighted expected return, scored beside v1 by A3
SCENARIOS = ("保守", "中性", "乐观")
PROFIT_BASES = ("net_profit", "core_profit")
HURDLE_RATE = Decimal("0.10")  # expected annual return behind the v2 hurdle price
STRETCHED_RATE = Decimal("0.03")
RETURN_DRIFT = Decimal("0.03")  # Same-material annual-return sensitivity in capital comparisons.
MAX_EXIT_PE = 200
PROBABILITY_RANGE = (5, 90)  # Whole percent per scenario; the three sum to 100.
PAYOUT_RANGE = (0, 100)  # Percent of the first two years' profit still paid to a buyer.


class CalculationError(ValueError):
    """An unsupported calculation or missing input the author can correct."""


def years(table: list[dict]) -> list[int]:
    annual = [int(p[:4]) for row in table if row["id"].startswith("T.")
              for p in row.get("values", {}) if re.fullmatch(r"\d{4}-12-31", p)]
    return list(range(max(annual) + 1, max(annual) + 4)) if annual else []


def finite_number(value, *, accepted=(int, float, str, Decimal)) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, accepted):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def annual_return(total: Decimal, cost: Decimal, years: Decimal) -> Decimal:
    """Compound annual return of `total` (exit value plus undistributed-reinvested dividends) over `cost`."""
    if total < 0 or cost <= 0:
        raise CalculationError("年化回报要求退出价值加累计分红非负、买入价值为正")
    with localcontext() as context:
        context.prec = 40
        return (total / cost) ** (1 / years) - 1


def _assumption(value) -> Decimal | None:
    return finite_number(value) if isinstance(value, (int, float, Decimal)) else None


def problems(value, table: list[dict]) -> list[str]:
    """Structure only; prose citations and figures use checking's ordinary item checks."""
    if not isinstance(value, dict):
        return ["valuation 须为三情景对象，或 {not_priced: {text, cites}, next_evidence: 非空文字}"]
    if "not_priced" in value:
        out = []
        if set(value) != {"not_priced", "next_evidence"}:
            out.append("不足以定价时 valuation 只填 not_priced 与 next_evidence，不混入情景字段")
        if not isinstance(value.get("not_priced"), dict):
            out.append("valuation.not_priced 须为 {text: 原因, cites: [出处]}，出处照常核查")
        if not isinstance(value.get("next_evidence"), str) or not value["next_evidence"].strip():
            out.append("valuation.next_evidence 须填写最有价值的下一项证据（非空文字）")
        return out
    out = []
    if set(value) != {"basis", "years", "scenarios", "payout_pct", "rationale"}:
        out.append("valuation 情景对象只含 basis、years、scenarios、payout_pct、rationale 五项")
    if not isinstance(value.get("rationale"), list) or not value["rationale"]:
        out.append("valuation.rationale 须至少一条 {text: 支撑假设的事实与推理, cites: [出处]}")
    return out + pricing_problems(value, table)


def pricing_problems(value: dict, table: list[dict]) -> list[str]:
    out = []
    if value.get("basis") not in PROFIT_BASES:
        out.append("valuation.basis 可用 net_profit（归母净利）或 core_profit（扣非归母净利），单位亿元")
    expected = years(table)
    if not expected:
        out.append("财务表缺少年报期间，无法确定三情景 years")
    elif value.get("years") != expected or not all(type(y) is int for y in value["years"]):
        out.append(f"valuation.years 须为最新年报年之后三年：{expected}")
    scenarios = value.get("scenarios")
    if not isinstance(scenarios, dict) or set(scenarios) != set(SCENARIOS):
        out.append("valuation.scenarios 须且仅含 保守、中性、乐观 三个情景")
        scenarios = scenarios if isinstance(scenarios, dict) else {}
    terminal, weights = [], []
    for name in SCENARIOS:
        scenario = scenarios.get(name)
        if not isinstance(scenario, dict) or set(scenario) != {"profit", "exit_pe", "probability"}:
            out.append(f"valuation.scenarios.{name} 须为 {{profit: [三年利润数字], exit_pe: 退出倍数, probability: 发生概率}}")
            continue
        weight = scenario.get("probability")
        if type(weight) is not int or not PROBABILITY_RANGE[0] <= weight <= PROBABILITY_RANGE[1]:
            out.append(f"{name}.probability 须为 {PROBABILITY_RANGE[0]}–{PROBABILITY_RANGE[1]} 的整数（%），表示你认为该情景发生的概率")
        else:
            weights.append(weight)
        profit = scenario.get("profit")
        if not isinstance(profit, list) or len(profit) != 3 or any(_assumption(p) is None for p in profit):
            out.append(f"{name}.profit 须为 {expected} 对应的三个有限数字，单位亿元")
        else:
            terminal.append(_assumption(profit[2]))
        pe = _assumption(scenario.get("exit_pe"))
        if pe is None or not 0 < pe <= MAX_EXIT_PE:
            out.append(f"{name}.exit_pe 须为第 Y3 年利润对应的退出市盈率，0 < 倍数 ≤ {MAX_EXIT_PE}")
    if len(weights) == 3 and sum(weights) != 100:
        out.append(f"三个情景的 probability 之和须为 100，当前为 {sum(weights)}")
    if len(terminal) == 3 and not terminal[0] <= terminal[1] <= terminal[2]:
        out.append("Y3 利润须满足 保守 ≤ 中性 ≤ 乐观；退出倍数不要求单调")
    payout = _assumption(value.get("payout_pct"))
    if payout is None or not PAYOUT_RANGE[0] <= payout <= PAYOUT_RANGE[1]:
        out.append(f"valuation.payout_pct 须为 {PAYOUT_RANGE[0]}–{PAYOUT_RANGE[1]} 的派息率数字（%）")
    return out


def json_numbers(value):
    if isinstance(value, Decimal):
        result = float(value)
        if not (-float('inf') < result < float('inf')):
            raise CalculationError("情景测算数值超出 JSON 可表示范围")
        return result
    if isinstance(value, dict):
        return {key: json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_numbers(item) for item in value]
    return value


def _annual(table: list[dict], ref: str) -> dict[int, Decimal]:
    """Fiscal-year values of one table row, skipping blanks."""
    row = next((r for r in table if r["id"] == ref), {})
    cells = row.get("exact_values", {}) | {k: v for k, v in row.get("values", {}).items() if k not in row.get("exact_values", {})}
    return {int(p[:4]): v for p, raw in cells.items()
            if re.fullmatch(r"\d{4}-12-31", p) and (v := finite_number(raw)) is not None}


def _cell(table: list[dict], ref: str, period: str) -> Decimal:
    row = next((r for r in table if r["id"] == ref), {})
    raw = row.get("exact_values", {}).get(period, row.get("values", {}).get(period))
    value = finite_number(raw)
    if value is None:
        raise CalculationError(f"缺少有效的 {ref}[{period}]")
    return value


def compute(valuation, table, market_date, *, pe_reference=None, consensus=None) -> dict:
    """Validate a report valuation before computing its prices."""
    if errors := problems(valuation, table):
        raise CalculationError("；".join(errors))
    return compute_validated(valuation, table, market_date, pe_reference=pe_reference, consensus=consensus)


def compute_validated(valuation, table, market_date, *, pe_reference=None, consensus=None) -> dict:
    """Frozen inputs; fractions are ratios, profit/cap 亿元, prices 元. JSON-ready output."""
    with localcontext() as context:
        context.prec = 40
        return json_numbers(_compute(valuation, table, market_date, pe_reference, consensus))


def price_zone(close, support, stretched):
    return (None if support >= stretched else "测算支持区" if close <= support else
            "测算透支区" if close >= stretched else "中性区")


def expected(totals: dict, probabilities: dict, *, close, cap, base_close, base_cap, horizon, r, r_low) -> dict:
    """valuation-v2: the probability-weighted terminal value, priced like v1 but on one expectation.

    v1 prices its support zone on the conservative case alone, so it almost never shows a price as
    cheap; v2 asks whether the expected (not worst) outcome clears the same hurdle. `totals` are exit
    value plus dividends (亿元) frozen at `base_close`/`base_cap`; `cap` is the market value at `close`.
    """
    weights = {name: Decimal(probabilities[name]) for name in SCENARIOS}
    if sum(weights.values()) != 1 or min(weights.values()) < 0:
        raise CalculationError("情景概率须非负且合计为 1")
    total = sum(weights[name] * totals[name] for name in SCENARIOS)
    support = base_close * total / (base_cap * (1 + r) ** horizon)
    stretched = base_close * total / (base_cap * (1 + r_low) ** horizon)
    return {"rule": RULE_V2, "probabilities": weights, "annual_return": (total / cap) ** (1 / horizon) - 1,
            "support_below": support, "stretched_above": stretched, "zone": price_zone(close, support, stretched)}


def at(calc: dict, close, day: str) -> dict:
    """Roll frozen terminal totals to a closing date, assuming unchanged share count."""
    empty = dict.fromkeys(('annual_returns', 'support_below', 'stretched_above', 'inverted', 'zone', 'horizon', 'v2'))
    empty.update(as_of=day, close=None)

    def number(value, field):
        result = finite_number(value)
        if result is None:
            raise ValueError(f'{field} 缺少有限数值，无法滚动测算')
        return result

    try:
        p = number(close, '收盘价')
        empty['close'] = json_numbers(p)
        if not isinstance(calc, dict):
            raise ValueError('缺少估值测算，无法滚动测算')
        if calc.get('not_priced'):
            raise ValueError('报告未定价（not_priced），无法滚动测算')
        if 'error' in calc:
            raise ValueError(f"报告测算失败：{calc['error']}")
        with localcontext() as context:
            context.prec = 40
            base_close = number(calc['close'], '报告收盘价')
            cap = number(calc['market_cap'], '报告市值')
            r, r_low = (number(calc[key], key) for key in ('r', 'r_low'))
            if min(p, base_close, cap) <= 0:
                raise ValueError('收盘价与报告市值须为正数')
            if min(r, r_low) <= -1:
                raise ValueError('r 与 r_low 须大于 -1')
            horizon = Decimal((date.fromisoformat(calc['exit_date']) - date.fromisoformat(day)).days) / Decimal('365.25')
            if horizon <= 0:
                raise ValueError(f"收盘日须早于退出日 {calc['exit_date']}")
            totals = {name: sum(number(calc['scenarios'][name][key], f'{name}.{key}')
                                for key in ('exit_cap', 'dividends')) for name in SCENARIOS}
            if min(totals.values()) < 0:
                raise ValueError('退出市值加分红为负，无法计算实数年化回报')
            current_cap = cap * p / base_close
            neutral_exit = number(calc['scenarios']['中性']['exit_cap'], '中性.exit_cap')
            neutral_dividends = number(calc['scenarios']['中性']['dividends'], '中性.dividends')
            support = base_close * totals['保守'] / (cap * (1 + r) ** horizon)
            stretched = base_close * totals['中性'] / (cap * (1 + r_low) ** horizon)
            v2 = None
            if isinstance(calc.get('v2'), dict):
                probabilities = {name: number(calc['v2']['probabilities'][name], f'v2.{name}') for name in SCENARIOS}
                v2 = expected(totals, probabilities, close=p, cap=current_cap, base_close=base_close, base_cap=cap,
                              horizon=horizon, r=r, r_low=r_low)
            return json_numbers({
                'annual_returns': {name: (total / current_cap) ** (1 / horizon) - 1 for name, total in totals.items()},
                # Sensitivity endpoint within the frozen nonnegative dividend assumption, not a realized-return bound.
                'neutral_return_without_dividends': ((neutral_exit / current_cap) ** (1 / horizon) - 1
                                                     if neutral_exit >= 0 and neutral_dividends >= 0 else None),
                'support_below': support, 'stretched_above': stretched, 'inverted': support >= stretched,
                'zone': price_zone(p, support, stretched), 'horizon': horizon, 'as_of': day, 'close': p,
                'assumption': '按冻结累计分红尚未支付测算。', 'v2': v2,
            })
    except KeyError as exc:
        return empty | {'reason': f'缺少测算字段 {exc.args[0]}，无法滚动测算'}
    except (TypeError, ValueError, DecimalException, OverflowError) as exc:
        return empty | {'reason': f'无法滚动测算：{exc}'}


def _compute(value, table, market_date, pe_reference, consensus):
    as_of = date.fromisoformat(market_date)
    close = _cell(table, "M.close", market_date)
    if "not_priced" in value:
        return {"rule": RULE, "not_priced": True, "as_of": market_date, "close": close}
    cap = _cell(table, "M.total_mv", market_date)
    if close <= 0 or cap <= 0:
        raise CalculationError("M.close 与 M.total_mv 须为正数，无法计算当前价格下的回报")
    r, r_low = HURDLE_RATE, STRETCHED_RATE
    target_years = years(table)
    base_year = target_years[0] - 1
    base = _cell(table, f'T.{value["basis"]}', f"{base_year}-12-31")
    exit_date = date(target_years[-1] + 1, 4, 30)
    horizon = Decimal((exit_date - as_of).days) / Decimal("365.25")
    if horizon <= 0:
        raise CalculationError(f"行情日须早于退出日 {exit_date.isoformat()}")
    payout = finite_number(value["payout_pct"]) / 100

    def price(total, rate):
        return close * total / (cap * (1 + rate) ** horizon)

    scenarios = {}
    for name in SCENARIOS:
        assumption = value["scenarios"][name]
        profits = [finite_number(p) for p in assumption["profit"]]
        exit_cap = profits[2] * finite_number(assumption["exit_pe"])
        dividends = payout * (profits[0] + profits[1])
        total = exit_cap + dividends
        scenarios[name] = {"exit_cap": exit_cap, "dividends": dividends,
                           "annual_return": annual_return(total, cap, horizon), "price_at_r": price(total, r)}
    v2 = expected({name: s["exit_cap"] + s["dividends"] for name, s in scenarios.items()},
                  {name: Decimal(value["scenarios"][name]["probability"]) / 100 for name in SCENARIOS},
                  close=close, cap=cap, base_close=close, base_cap=cap, horizon=horizon, r=r, r_low=r_low)
    neutral = value["scenarios"]["中性"]
    p3, pe = finite_number(neutral["profit"][2]), finite_number(neutral["exit_pe"])
    dividends = scenarios["中性"]["dividends"]
    support = scenarios["保守"]["price_at_r"]
    stretched = price(scenarios["中性"]["exit_cap"] + dividends, r_low)
    inverted = support >= stretched
    implied = (cap * (1 + r) ** horizon - dividends) / pe
    history = _annual(table, f'T.{value["basis"]}')
    peak_year = max(history, key=history.get)
    # A negative required profit has no real CAGR against a positive base either.
    cagr = (implied / base) ** (Decimal(1) / (target_years[-1] - base_year)) - 1 if base > 0 and implied >= 0 else None
    factors = [Decimal(n) / 10 for n in (8, 9, 10, 11, 12)]
    multiples = [finite_number(value["scenarios"][name]["exit_pe"]) for name in SCENARIOS]
    comparison = deepcopy(consensus) if consensus is not None else {"status": "none", "years": {}}
    comparison["neutral_vs_median"] = {
        str(year): finite_number(neutral["profit"][i]) / finite_number(stats["median"]) - 1
        for i, year in enumerate(target_years)
        if (stats := comparison.get("years", {}).get(str(year))) and finite_number(stats.get("median")) not in (None, 0)
    }
    assumptions = ["假设股本不变，不计增发、回购或摊薄；利润与市值单位亿元，价格单位元。",
                   "退出日为终点年度次年4月30日；持有期按实际天数除以365.25计算。",
                   "累计分红只计前两年利润乘派息率；终点年分红在退出后，不计入；不考虑分红再投资、税费与交易费用。",
                   "回报门槛属于政策假设；参考区间不是已验证的安全边际，情景不承诺兑现。",
                   "v2 按研究员给出的情景概率加权终点价值，期望年化与 v1 用同一门槛定价；概率是主观判断，与 v1 并行记分。"]
    if value["basis"] == "core_profit":
        assumptions.append("测算采用扣非归母净利润；卖方 np 按归母净利润处理，两者口径不同，对照差异包含口径影响。")
    return {"rule": RULE, "r": r, "r_low": r_low, "as_of": market_date, "close": close, "market_cap": cap,
            "basis": value["basis"], "base_year": base_year, "base_profit": base, "years": target_years,
            "exit_date": exit_date.isoformat(), "horizon": horizon, "scenarios": scenarios,
            "zones": {"support_below": support, "stretched_above": stretched, "inverted": inverted},
            "zone": price_zone(close, support, stretched), "v2": v2,
            "implied": {"profit": implied, "cagr": cagr, "year": target_years[-1],
                        "history_peak": history[peak_year], "history_peak_year": peak_year,
                        "vs_peak": implied / history[peak_year] if history[peak_year] > 0 else None},
            "sensitivity": {"profit_factors": factors, "exit_pe": multiples,
                            "returns": [[annual_return(p3 * factor * multiple + dividends, cap, horizon) for multiple in multiples] for factor in factors]},
            # Multiples of a non-positive base have no meaning; leave them empty as with cagr.
            "bridge": {"profit_change": p3 / base if base > 0 else None,
                       "pe_change": pe / (cap / base) if base > 0 else None, "dividend_share": dividends / cap},
            "pe_reference": pe_reference, "consensus": comparison, "assumptions": assumptions}


def consensus(rows: list[dict], years: list[int], as_of: str, *, coverage=None) -> dict:
    """Latest report per organization/year within the point-in-time 90-day window."""
    cutoff = date.fromisoformat(as_of)
    latest = {}
    for row in rows:
        quarter = re.fullmatch(r"(\d{4})Q4", str(row.get("quarter", "")))
        if not quarter or int(quarter[1]) not in years or not row.get("org_name"):
            continue
        try:
            reported = date.fromisoformat(str(row.get("report_date", "")))
        except ValueError:
            continue
        if not 0 <= (cutoff - reported).days <= 90:
            continue
        key = (row["org_name"], int(quarter[1]))
        if key not in latest or reported > latest[key][0]:
            latest[key] = (reported, finite_number(row.get("np")))
    result = {}
    for year in years:
        samples = [(reported, np / 10000) for (_, y), (reported, np) in latest.items() if y == year and np is not None]
        if not samples:
            continue
        # TuShare report_rc np is 万元. Captured 603606.SH / 华泰 / 2028Q4:
        # np=217800 => 21.78亿元; np/eps ≈ 8.25亿 shares agrees with current capital.
        # Thus np is treated as attributable net profit (inference from this real response),
        # not total profit (tp). Do not use tp or mix np with deducted core profit.
        profits = [np for _, np in samples]
        result[str(year)] = {"median": median(profits), "n_orgs": len(samples), "min": min(profits), "max": max(profits),
                             "oldest_days": max((cutoff - reported).days for reported, _ in samples)}
    status = "ok" if result else "none"
    if coverage is not None:
        if coverage["covered_days"] == 0:
            status = "unavailable"
        elif coverage["covered_days"] < coverage["trading_days"] or coverage["truncated_days"]:
            status = "partial"
    return json_numbers({"status": status, "years": result, "coverage":
                          {key: coverage[key] for key in ("trading_days", "covered_days", "truncated_days")}
                          if coverage is not None else None})


PRICING_FIELDS = ("basis", "years", "scenarios", "payout_pct")
PROGRAM_OPERATION = "valuation_v2"


def pricing_inputs(value) -> dict | None:
    """The fields that determine program prices; rationale wording can change without repricing."""
    return {k: deepcopy(value.get(k)) for k in PRICING_FIELDS} if isinstance(value, dict) and "not_priced" not in value else None


def program_rows(priced: dict, table: list[dict], market_date: str) -> list[dict]:
    """Citable C.n rows for v2 pricing plus each scenario's annual and cumulative return.

    They are the same numbers the report page shows after review, frozen with the pricing inputs
    so a later draft that changes the scenarios cannot keep citing them (see checking).
    """
    calc = compute_validated(priced, table, market_date)
    v2 = calc["v2"]
    rows = {r["id"]: r for r in table}
    inputs = [{"ref": ref, "period": market_date, "label": rows[ref]["label"],
               # Displayed table value; the price itself is computed from the exact cell above.
               "value": rows[ref]["values"][market_date],
               "unit": rows[ref]["unit"]} for ref in ("M.close", "M.total_mv")]
    n = sum(r["id"].startswith("C.") for r in table)
    common = {"operation": PROGRAM_OPERATION, "inputs": inputs, "valuation": priced,
              "exit_date": calc["exit_date"], "horizon_years": calc["horizon"],
              "precision": f"按 {RULE_V2} 规则以 40 位十进制精度计算，显示四舍五入到两位；三情景利润、退出倍数、派息率与概率是研究员假设"}
    hurdle = Decimal(str(v2["support_below"]))
    annual = Decimal(str(v2["annual_return"])) * 100
    formula = "Σ概率×(退出市值+两年分红)"
    result = [
        {"id": f"C.{n + 1}", "label": f"期望回报门槛价（{RULE_V2}，期望年化{calc['r'] * 100:g}%）", "unit": "元",
         "values": {"result": str(hurdle.quantize(Decimal("0.01")))}, "exact_values": {"result": str(hurdle)},
         "calculation": common | {"formula": f"收盘价 × {formula} ÷ (总市值 × (1 + {calc['r']:g})^持有年数)"}},
        {"id": f"C.{n + 2}", "label": f"按收盘价的期望年化回报（{RULE_V2}）", "unit": "%",
         "values": {"result": str(annual.quantize(Decimal("0.01")))}, "exact_values": {"result": str(annual)},
         "calculation": common | {"formula": f"(({formula} ÷ 总市值)^(1 ÷ 持有年数) − 1) × 100"}},
    ]
    for name in SCENARIOS:
        scenario = calc["scenarios"][name]
        for metric, label, formula in (
            ("annual_return", "年化回报", "((退出市值 + 累计分红) ÷ 买入总市值)^(1 ÷ 持有年数) − 1"),
            ("total_return", "累计回报", "(退出市值 + 累计分红) ÷ 买入总市值 − 1"),
        ):
            # Both metrics read compute()'s own scenario values; only the cumulative ratio is formed here.
            value = (Decimal(str(scenario["annual_return"])) if metric == "annual_return"
                     else (Decimal(str(scenario["exit_cap"])) + Decimal(str(scenario["dividends"])))
                     / Decimal(str(calc["market_cap"])) - 1) * 100
            result.append({"id": f"C.{n + len(result) + 1}", "label": f"{name}情景{label}（{RULE_V2}）", "unit": "%",
                           "values": {"result": str(value.quantize(Decimal("0.01")))}, "exact_values": {"result": str(value)},
                           "calculation": common | {"scenario": name, "metric": metric, "formula": f"({formula}) × 100"}})
    implied = calc["implied"]
    profit = Decimal(str(implied["profit"]))
    result.append({"id": f"C.{n + len(result) + 1}", "unit": "亿元",
                   "label": f"现价隐含{implied['year']}年利润（中性退出倍数下达到期望年化{calc['r'] * 100:g}%所需）",
                   "values": {"result": str(profit.quantize(Decimal("0.01")))}, "exact_values": {"result": str(profit)},
                   "calculation": common | {"metric": "implied_profit",
                                            "formula": f"(总市值 × (1 + {calc['r']:g})^持有年数 − 中性两年分红) ÷ 中性退出倍数"}})
    if implied["vs_peak"] is not None:
        ratio = Decimal(str(implied["vs_peak"])) * 100
        result.append({"id": f"C.{n + len(result) + 1}", "unit": "%",
                       "label": f"现价隐含{implied['year']}年利润 ÷ 历史最高年度利润（{implied['history_peak_year']}年）",
                       "values": {"result": str(ratio.quantize(Decimal("0.01")))}, "exact_values": {"result": str(ratio)},
                       "calculation": common | {"metric": "implied_vs_peak",
                                                "formula": f"隐含利润 ÷ T.{calc['basis']}[{implied['history_peak_year']}-12-31] × 100"}})
    return result


def program_summary(value, table: list[dict], market_date: str) -> dict | None:
    """What the report page will show for this draft's valuation, for the reviewer and the repair writer."""
    if not isinstance(value, dict) or "not_priced" in value or problems(value, table):
        return None
    try:
        calc = compute_validated(value, table, market_date)
    except CalculationError as exc:
        return {"error": str(exc)}
    v2 = calc["v2"]
    return {"rule": RULE_V2, "close": calc["close"], "hurdle_price": round(v2["support_below"], 2),
            "expected_annual_return_pct": round(v2["annual_return"] * 100, 2), "zone": v2["zone"],
            "stretched_price": round(v2["stretched_above"], 2), "conservative_support_price": round(calc["zones"]["support_below"], 2)}
