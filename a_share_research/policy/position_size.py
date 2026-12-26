"""Risk-budget sizing for a proposed new or added position. Read-only: no quotes, database or orders.

Size comes from the account's own stop-risk budgets instead of an unstated weight cap:
shares x (price - second-tier stop) must fit both the single-stock budget and what remains of the
portfolio budget in an existing monitor-v1 snapshot. The stop is the framework's second-tier stop
from the proposed buy price, the same rule the ledger applies to a recorded buy."""

from __future__ import annotations

from decimal import Decimal

from a_share_research.account.cycle_models import ADDS_PAUSED_BY
from a_share_research.account.reconciliation import money
from a_share_research.core import boards
from a_share_research.policy import domain
from a_share_research.policy.models import MonitorSnapshot

TRANCHES = (("1/3", 1), ("2/3", 2), ("1", 3))


def tranches(code: str, shares: int) -> list[dict]:
    """Cumulative lots; a zero-sized first stage never advances the next one."""
    return [{"stage": stage, "cumulative_shares": boards.whole_lots(code, shares * thirds // 3)}
            for stage, thirds in TRANCHES]


def size(snapshot: MonitorSnapshot, code: str, price: Decimal, framework: str | None, *, cash: Decimal | None = None) -> dict:
    if code == domain.BENCHMARK:
        raise ValueError("515800 为准现金基准仓，无个股止损线，无法按止损风险定仓")
    account = snapshot.account
    total = account.portfolio_value
    if total is None or account.denominator_requires_review:
        raise ValueError("缺少已确认的组合总资产分母，不能按风险预算定仓")
    if account.total_stop_risk is None:
        raise ValueError("快照组合止损风险不完整，无法确定剩余组合预算")
    holding = next((h for h in snapshot.holdings if h.code == code), None)
    if holding and any(c["status"] in ADDS_PAUSED_BY for c in holding.l3["conditions"]):
        raise ValueError(f"{code} 有持仓论点条件在观察期或已触发，暂停加仓，不定仓")
    # The cycle froze its framework at the opening buy; the ruling prices added shares by it too.
    frozen = holding.framework if holding else None
    label = domain.FRAMEWORK_ALIASES[framework] if framework else frozen
    if label is None:
        raise ValueError(f"{code} 没有已登记的持仓框架，须提供 framework")
    if frozen and label != frozen:
        raise ValueError(f"{code} 建仓时冻结的框架是 {frozen}，与传入的 {label} 不一致；加仓沿用冻结框架")
    stop = domain.stop_price(price, domain.get_stop_loss_pct(label)[1])
    per_share = price - stop
    if per_share <= 0:
        raise ValueError("第二档止损价不低于拟买入价，无法定仓")
    policy = account.risk_policy
    if not boards.advisable(code, policy.get("untradable_boards")):
        raise ValueError(f"账户无{boards.LABELS[boards.board(code)]}交易权限（风险政策 untradable_boards），不定仓；研究不受影响")
    existing = holding.stop_risk if holding and holding.stop_risk is not None else Decimal(0)
    single = total * money(policy["max_position_risk_pct"]) / 100 - existing
    portfolio = total * money(policy["max_portfolio_risk_pct"]) / 100 - account.total_stop_risk
    budget = min(single, portfolio)
    limits = {"single_stock_remaining": single, "portfolio_remaining": portfolio}
    risk_shares = int(max(budget, 0) // per_share)
    raw = risk_shares
    if cash is not None:
        raw = min(raw, int(cash // price))
        limits["cash"] = cash
    shares = boards.whole_lots(code, raw)
    binding = ("cash" if cash is not None and int(cash // price) < risk_shares
               else "single_stock_remaining" if single <= portfolio else "portfolio_remaining")
    stages = tranches(code, shares)
    research = snapshot.research
    row = next((r for group in ("holdings", "candidates") for r in research.get(group, [])
                if r["code"] == code), {})
    stance = (row.get("card") or {}).get("stance_calc") or {}
    checkpoint = stance.get("add_trigger") if stance.get("action") == "现在分批" else None
    note = "仅按风险预算给出规模上限；是否买入由研究立场与门禁决定，未核验涨跌停、滑点与可成交数量"
    if checkpoint is not None:
        note += "；研究立场为现在分批并设有加仓检查点，tranches 为分批参考，不是上限"
    return {
        "version": "position-size-v1", "code": code, "price": price, "framework": label,
        "stop_loss_20": stop, "risk_per_share": per_share,
        "policy": {key: policy[key] for key in ("policy_id", "max_position_risk_pct", "max_portfolio_risk_pct")},
        "portfolio_value": total, "existing_position_stop_risk": existing,
        "limits": limits, "binding_limit": binding if shares else "budget_below_one_lot",
        "max_shares": shares, "amount": shares * price, "weight_pct": shares * price / total * 100,
        "stop_risk_pct": shares * per_share / total * 100, "tranches": stages,
        "snapshot_as_of": snapshot.as_of,
        "action_status": "not_formed", "execution_status": "not_checked",
        "note": note,
    }
