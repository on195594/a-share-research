"""Static sale comparisons and host feasibility decisions on frozen account inputs."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from decimal import Decimal
import re

from a_share_research.account.reconciliation import money
from a_share_research.core import boards, trading_costs
from a_share_research.policy import domain, risk
from a_share_research.policy.models import MonitorSnapshot


@dataclass(frozen=True)
class Holding:
    shares: int
    sellable_shares: int
    stop_loss_20: Decimal | None  # None only for the benchmark sleeve
    framework: str | None
    suspended: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class Leg:
    side: trading_costs.Side
    code: str
    shares: int
    framework: str | None = None  # Required only for an opening buy.


def risk_denominator(total_assets: Decimal, risk_policy: dict) -> Decimal:
    """In-account assets plus policy off-account strategy cash; risk denominator only, never buyable cash."""
    return total_assets + Decimal(str(risk_policy.get("off_account_strategy_cash", 0)))


def _reduction(code: str, holding: Holding, close: Decimal, risk_per_share: Decimal,
               risk_base: Decimal, single_fraction: Decimal, slippage: Decimal) -> dict:
    """Find the first whole-lot sale that fits, including the cost of the sale itself."""
    minimum = boards.minimum(code)
    sell_price = trading_costs.fill_price("sell", close, slippage)

    def within_budget(lots: int) -> bool:
        sold = lots * boards.LOT
        proceeds = trading_costs.cash_delta("sell", code, sold, sell_price)
        return (holding.shares - sold) * risk_per_share <= (risk_base - sold * close + proceeds) * single_fraction

    lots = range(minimum // boards.LOT, holding.shares // boards.LOT + 1)
    index = bisect_left(lots, True, key=within_budget)
    available = boards.whole_lots(code, holding.sellable_shares)
    if index == len(lots):
        return dict(required_shares=None, executable_shares=available)
    required = lots[index] * boards.LOT
    return dict(required_shares=required, executable_shares=min(required, available))


def opening_risk(framework: str, close: Decimal, fill: Decimal, shares: int) -> tuple[Decimal, Decimal]:
    """Second stop from the assumed fill, and the loss to it marked from the close."""
    second = domain.get_stop_loss_pct(domain.FRAMEWORK_ALIASES[framework])[1]
    stop = domain.stop_price(fill, second)
    return stop, shares * risk.stop_risk_per_share(close, stop)


def adjudicate(holdings: dict[str, Holding], closes: dict[str, Decimal], legs: list[Leg], *,
               cash: Decimal, total_assets: Decimal, risk_policy: dict,
               pool_drawdown: Decimal) -> dict:
    """Apply sales then buys, retaining proposal order within each side and the original leg index.

    Callers must supply closes for every holding, using the last valid close and sellable_shares=0 for suspended holdings.
    Mark at the frozen closes. The supplied total assets lose only fees and slippage on accepted
    legs; risk percentages and limits add policy off_account_strategy_cash to the denominator only,
    never to buyable cash. Existing shares retain their frozen stops. Added shares use the
    framework's second stop from the assumed fill, as in position_size.
    """
    single_fraction = Decimal(str(risk_policy["max_position_risk_pct"])) / 100
    portfolio_fraction = Decimal(str(risk_policy["max_portfolio_risk_pct"])) / 100
    slippage = Decimal(str(risk_policy["slippage_bps"]))
    sellable = {code: h.sellable_shares for code, h in holdings.items()}
    frameworks = {code: h.framework for code, h in holdings.items()}
    per_share = {code: Decimal(0) if code == domain.BENCHMARK
                 else risk.stop_risk_per_share(closes[code], h.stop_loss_20)
                 for code, h in holdings.items()}
    risks = {code: h.shares * per_share[code] for code, h in holdings.items()}
    initial_denominator = risk_denominator(total_assets, risk_policy)
    reductions = {code: _reduction(code, holdings[code], closes[code], per_share[code], initial_denominator,
                                   single_fraction, slippage)
                  for code, amount in risks.items() if amount > initial_denominator * single_fraction}

    def apply(leg: Leg) -> tuple[int, str | None, str]:
        nonlocal cash, total_assets
        code = leg.code
        if not risk.valid_shares(leg.shares):
            return 0, "invalid_shares", f"{code} 股数须为正整数，请按 {boards.LOT} 股整手提交。"
        if leg.side == "sell" and leg.shares > (available := sellable.get(code, 0)):
            return 0, "insufficient_sellable", f"{code} 申请卖出 {leg.shares} 股，T+1 剩余可卖 {available} 股。"
        if leg.side == "buy":
            if code in holdings and holdings[code].suspended:
                return 0, "suspended", f"{code} 停牌，估值价格不能用于买入。"
            if not boards.advisable(code, risk_policy.get("untradable_boards")):
                return 0, "untradable_board", f"{code} 属于{boards.LABELS[boards.board(code)]}，账户无买入权限，请更换标的。"
            if risk.drawdown_halted(pool_drawdown, risk_policy):
                drawdown_limit = money(risk_policy["drawdown_halt_amount"])
                return 0, "drawdown_halt", f"资金池回落 {pool_drawdown:.2f} 元，已达 {drawdown_limit:g} 元停买线，请移除买入腿。"
        shares = boards.whole_lots(code, leg.shares)
        if shares == 0:
            return 0, "below_lot", f"{code} 至少申报 {boards.minimum(code)} 股，且须为 {boards.LOT} 股整手。"
        if code not in closes:
            return 0, "missing_close", f"{code} 缺冻结时点收盘价，请补齐该价格后重算。"
        fill = trading_costs.fill_price(leg.side, closes[code], slippage)
        delta = trading_costs.cash_delta(leg.side, code, shares, fill)
        if cash + delta < 0:
            return 0, "insufficient_cash", f"{code} 该腿含滑点和税费需 {-delta:.2f} 元，可用 {cash:.2f} 元，缺 {-delta-cash:.2f} 元。"
        market_value = closes[code] * shares
        assets_after = total_assets + delta + (market_value if leg.side == "buy" else -market_value)
        denominator_after = risk_denominator(assets_after, risk_policy)
        if leg.side == "sell":
            sellable[code] -= shares
            risks[code] -= shares * per_share[code]
        elif code == domain.BENCHMARK:  # quasi-cash: adds no stop risk and needs no framework
            risks.setdefault(code, Decimal(0))
        else:
            framework = frameworks.get(code, leg.framework)
            if framework not in domain.FRAMEWORK_ALIASES:
                return 0, "missing_framework", f"{code} 新开仓须指定 A/B/C/D/E/F 框架，以计算第二档参考止损线。"
            _, added_risk = opening_risk(framework, closes[code], fill, shares)
            projected = risks | {code: risks.get(code, 0) + added_risk}
            single_limit = denominator_after * single_fraction
            for stock, amount in projected.items():
                if amount > single_limit:
                    return 0, "position_risk_limit", (f"{stock} 执行后止损风险 {amount:.2f} 元，单股上限 "
                                                      f"{single_limit:.2f} 元，请减少买量或先减持 {stock}。")
            combined = sum(projected.values())
            portfolio_limit = denominator_after * portfolio_fraction
            if combined > portfolio_limit:
                return 0, "portfolio_risk_limit", (f"执行后组合止损风险 {combined:.2f} 元，"
                                                    f"上限 {portfolio_limit:.2f} 元，请先减仓或减少买量。")
            risks[code] = projected[code]
            frameworks[code] = framework
        cash += delta
        total_assets = assets_after
        if shares != leg.shares:
            return shares, "rounded_to_lot", f"{code} 已从 {leg.shares} 股向下调整到 {shares} 股整手。"
        return shares, None, f"{code} 可执行 {shares} 股。"

    results = []
    for index, leg in sorted(enumerate(legs), key=lambda pair: pair[1].side == "buy"):
        before_cash = cash
        executed, reason, detail = apply(leg)
        status = "rejected" if not executed else "adjusted" if executed != leg.shares else "executable"
        denominator = risk_denominator(total_assets, risk_policy)
        results.append(dict(index=index, side=leg.side, code=leg.code, requested_shares=leg.shares,
                            executed_shares=executed, status=status, reason_code=reason, detail=detail,
                            cash_delta=cash - before_cash, cash_after=cash, total_assets_after=total_assets,
                            position_stop_risk_pct=risks.get(leg.code, Decimal(0)) * 100 / denominator,
                            total_stop_risk_pct=sum(risks.values(), Decimal(0)) * 100 / denominator))
    denominator = risk_denominator(total_assets, risk_policy)
    return dict(legs=results, reductions=reductions, cash_after=cash, total_assets_after=total_assets,
                total_stop_risk_pct=sum(risks.values(), Decimal(0)) * 100 / denominator)


def compare(snapshot: MonitorSnapshot | dict, sales: dict[str, int], *, fees: Decimal, cash: Decimal | None = None) -> dict:
    if not isinstance(snapshot, MonitorSnapshot):
        snapshot = MonitorSnapshot.model_validate(snapshot)
    snapshot = snapshot.model_dump()
    if not sales or any(not re.fullmatch(r"[0-9]{6}", code) or not risk.valid_shares(n)
                        for code, n in sales.items()):
        raise ValueError("须明确指定代码和正整数卖出股数")
    if not risk.finite_number(fees) or fees < 0:
        raise ValueError("费用须为显式、有限、非负数")
    if cash is not None and (not risk.finite_number(cash) or cash < 0):
        raise ValueError("同一快照时点的现金须为有限非负数")
    account = snapshot["account"]
    total = account.get("portfolio_value")
    if (not risk.positive_number(total) or account.get("denominator_status") != "explicit"
            or account.get("denominator_requires_review") is not False
            or not snapshot["quote_coverage"]["complete"] or snapshot["valuation_status"] != "exact"):
        raise ValueError("缺少已确认分母或完整估值，不能形成组合情景")
    fees = money(fees)
    cash = money(cash) if cash is not None else None
    if fees >= total:
        raise ValueError("费用必须小于组合总资产")
    policy = account["risk_policy"]  # Already checked by the monitor contract.
    holdings = snapshot["holdings"]
    codes = [h["code"] for h in holdings]
    if len(codes) != len(set(codes)) or not set(sales) <= set(codes):
        raise ValueError("持仓代码重复或指定股票不在快照中")
    before, after, trades = [], [], []
    gross = Decimal(0)
    for holding in holdings:
        code, shares, quote = holding["code"], holding.get("shares"), holding["quote"]
        price, stop = quote.get("price"), holding.get("stop_loss_20")
        if (not risk.valid_shares(shares) or quote.get("status") not in {"fresh", "prior_close"}
                or not quote.get("as_of") or not quote.get("source")
                or not risk.positive_number(price) or (code != domain.BENCHMARK and not risk.positive_number(stop))):
            raise ValueError(f"{code} 缺少快照当时的完整报价、股数或止损线")
        sold = sales.get(code, 0)
        if sold > shares:
            raise ValueError(f"{code} 指定卖出数量超过持仓；不代表已验证可卖数量")
        reference = holding.get("reference_cost")
        benchmark = code == domain.BENCHMARK
        original = risk.calculate_position_risk(shares, price, stop, total, reference, benchmark=benchmark)
        remaining = risk.calculate_position_risk(shares - sold, price, stop, total - fees, reference, benchmark=benchmark)
        if shares == sold:
            remaining = {key: Decimal(0) for key in original}
        if any(original[key] is None for key in ("market_value", "stop_risk", "stop_risk_pct")):
            raise ValueError(f"{code} 风险计算溢出或缺失")
        before.append({"code": code, "shares": shares, **original})
        after.append({"code": code, "shares": shares - sold, **remaining})
        if sold:
            proceeds = sold * price
            gross += proceeds
            trades.append({"code": code, "shares": sold, "assumed_price": price,
                           "quote_as_of": quote["as_of"], "gross_proceeds": proceeds})
    if fees > gross:
        raise ValueError("费用大于卖出所得；请检查输入")

    def totals(items: list[dict], value: Decimal) -> dict:
        market_value = sum((item["market_value"] for item in items), Decimal(0))
        return {"portfolio_value": value, "stock_market_value": market_value,
                "stock_weight_pct": market_value / value * 100,
                **risk.assess(items, value, policy,
                                     account_scope=account.get("account_scope"),
                                     denominator_source="static_snapshot")}

    baseline = totals(before, total)
    for key in ("stock_market_value", "total_stop_risk", "total_stop_risk_pct"):
        if account.get(key) is None:
            continue
        observed, calculated = money(account[key]), baseline[key]
        tolerance = max(Decimal("1e-8"), Decimal("1e-9") * max(abs(observed), abs(calculated)))
        if abs(observed - calculated) > tolerance:
            raise ValueError(f"快照汇总 {key} 与明细冲突；先核对，不能用情景覆盖")
    if cash is not None and cash + sum(item["market_value"] for item in before) > total + Decimal("0.01"):
        raise ValueError("现金与股票市值超过组合分母；检查同一时点和账户范围")
    result = {"version": "portfolio-scenario-v1", "kind": "static_sell_comparison",
              "snapshot_as_of": snapshot["as_of"], "account_scope": account.get("account_scope"),
              "source_denominator": {key: account.get(key) for key in
                                     ("denominator_components", "denominator_status", "portfolio_value_as_of",
                                      "denominator_scope_status", "denominator_freshness_status",
                                      "denominator_requires_review")},
              "risk_policy": policy, "before": baseline, "after": totals(after, total - fees),
              "positions_before": before, "positions_after": after, "user_specified_sales": trades,
              "estimated_fees": fees, "cash_delta": gross - fees,
              "cash_before": cash, "cash_after": cash + gross - fees if cash is not None else None,
              "action_status": "not_formed", "execution_status": "not_checked", "writes": False,
              "source_action_status": snapshot["action_status"],
              "source_review_status": snapshot["review_status"], "source_data_status": snapshot["data_status"],
              "source_data_gaps": snapshot["data_gaps"],
              "source_escalations": snapshot["escalations"],
              "limits": ["仅按历史快照价格静态比较，不代表当前报价或投资建议；未生成交易候选。",
                         "费用为用户估计；成交价、滑点、T+1可卖数量、交易单位和成交可行性均未核验。",
                         "卖出所得转为现金，不重复计入总资产；总资产仅扣估计费用。",
                         "风险预算改善不清除原门禁、L3、估值或复核缺口；不自动更新账户。"]}
    return result
