"""Risk-budget sizing for a proposed new or added position. Read-only: no quotes, database or orders.

Size comes from the account's own stop-risk budgets instead of an unstated weight cap:
shares x (price - second-tier stop) must fit both the single-stock budget and what remains of the
portfolio budget in an existing monitor-v1 snapshot. The stop is the framework's second-tier stop
from the proposed buy price, the same rule the ledger applies to a recorded buy."""

from __future__ import annotations

from decimal import Decimal
import re

from a_share_research.account.reconciliation import money
from a_share_research.core import boards
from a_share_research.policy import domain, risk
from a_share_research.policy.models import MonitorSnapshot

TRANCHES = (("1/3", 1), ("2/3", 2), ("1", 3))


def size(snapshot: MonitorSnapshot | dict, code: str, price: Decimal, framework: str, *, cash: Decimal | None = None) -> dict:
    if not isinstance(snapshot, MonitorSnapshot):
        snapshot = MonitorSnapshot.model_validate(snapshot)
    snapshot = snapshot.model_dump()
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("代码须为六位数字")
    if not risk.positive_number(price):
        raise ValueError("拟买入价须为正数")
    if cash is not None and (not risk.finite_number(cash) or cash < 0):
        raise ValueError("可动用资金须为有限非负数")
    if code == domain.BENCHMARK:
        raise ValueError("515800 为准现金基准仓，无个股止损线，无法按止损风险定仓")
    price = money(price)
    cash = money(cash) if cash is not None else None
    account = snapshot["account"]
    total = account.get("portfolio_value")
    if (not risk.positive_number(total) or account.get("denominator_status") != "explicit"
            or account.get("denominator_requires_review") is not False):
        raise ValueError("缺少已确认的组合总资产分母，不能按风险预算定仓")
    if account.get("total_stop_risk") is None:
        raise ValueError("快照组合止损风险不完整，无法确定剩余组合预算")
    label = domain.FRAMEWORK_ALIASES.get(framework)
    if label is None:
        raise ValueError("框架须为 A/B/C/D/E/F 之一")
    stop = domain.stop_price(price, domain.get_stop_loss_pct(label)[1])
    per_share = price - stop
    if per_share <= 0:
        raise ValueError("第二档止损价不低于拟买入价，无法定仓")
    policy = account["risk_policy"]
    if not boards.advisable(code, policy.get("untradable_boards")):
        raise ValueError(f"账户无{boards.LABELS[boards.board(code)]}交易权限（风险政策 untradable_boards），不定仓；研究不受影响")
    holding = next((h for h in snapshot["holdings"] if h["code"] == code), None)
    existing = (holding or {}).get("stop_risk") or Decimal(0)
    single = total * money(policy["max_position_risk_pct"]) / 100 - existing
    portfolio = total * money(policy["max_portfolio_risk_pct"]) / 100 - account["total_stop_risk"]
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
    # Cumulative target per stage; 0 means that stage is below one valid lot. Stages are never
    # shifted forward, so a "first tranche only" cap can always read tranches[0].
    tranches = [{"stage": stage, "cumulative_shares": boards.whole_lots(code, shares * thirds // 3)}
                for stage, thirds in TRANCHES]
    research = snapshot.get("research") or {}
    row = next((r for group in ("holdings", "candidates") for r in research.get(group, [])
                if r["code"] == code), {})
    frozen = (row.get("card") or {}).get("stance_calc") or {}
    checkpoint = frozen.get("add_trigger") if frozen.get("action") == "现在分批" else None
    note = "仅按风险预算给出规模上限；是否买入由研究立场与门禁决定，未核验涨跌停、滑点与可成交数量"
    if checkpoint is not None:
        note += (f"；加仓检查点仅供参考，不阻止首批；动作上限为首批 tranches[0]：{tranches[0]['cumulative_shares']} 股，"
                 "不得反复以首批名义追加；目标期间披露达标且更新的有效研究确认后才加后续批次，未达标复核是否减仓")
    return {
        "version": "position-size-v1", "code": code, "price": price, "framework": label,
        "stop_loss_20": stop, "risk_per_share": per_share,
        "policy": {key: policy[key] for key in ("policy_id", "max_position_risk_pct", "max_portfolio_risk_pct")},
        "portfolio_value": total, "existing_position_stop_risk": existing,
        "limits": limits, "binding_limit": binding if shares else "budget_below_one_lot",
        "max_shares": shares, "amount": shares * price, "weight_pct": shares * price / total * 100,
        "stop_risk_pct": shares * per_share / total * 100, "tranches": tranches,
        "snapshot_as_of": snapshot.get("as_of"),
        "action_status": "not_formed", "execution_status": "not_checked",
        "note": note,
    }
