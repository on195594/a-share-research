"""Blind research card summaries, comparisons and disclosure review prompts."""
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from a_share_research import stance, valuation
from a_share_research.core import boards
from a_share_research.core.market_data import SHANGHAI_TZ
from a_share_research.core.trading_costs import COMMISSION_RATE, STAMP_TAX_RATE
from a_share_research.report import Verdict

# The only verdict eligible for opportunity prompts; independent of the display order of ratings.
OPPORTUNITY_VERDICT: Verdict = "值得继续研究"


def research_cautions(card: dict | None) -> dict:
    """Preserve supplied cautions; an absent legacy field is not false or an empty list."""
    if card is None:
        return {}
    out = {"open_questions": deepcopy(card["open_questions"])} if "open_questions" in card else {}
    current = card.get("current")
    for field, values in (
        ("report_boundary", card.get("valuation_calc")),
        ("current_boundary", current.get("valuation") if current else None),
    ):
        if values is not None and "boundary" in values:
            out[field] = values["boundary"]
    return out


def project_card(code: str, card: dict | None) -> dict:
    current = card["current"] if card else {}
    valuation = current.get("valuation") or {}
    returns = valuation.get("annual_returns") or {}
    summary = stance.stance_summary(card, valuation)
    return {
        "code": code,
        "card": card,
        "card_status": card["status"] if card else None,
        "verdict": card.get("verdict") if card else None,
        "report_id": card["report_id"] if card else None,
        "completed_at": card.get("completed_at") if card else None,
        "close": current.get("last_close"),
        "close_date": current.get("last_close_date"),
        "zone": current.get("current_zone"),
        "neutral_return": returns.get("中性"),
        "conservative_return": returns.get("保守"),
        "optimistic_return": returns.get("乐观"),
        "note": current.get("note") or valuation.get("reason") or current.get("reason"),
        # Research's caveat for rolled returns (e.g. unverified cumulative dividends).
        "assumption": valuation.get("assumption"),
        **summary,
    }


def at_wait_price(row: dict, snapshot_date: date) -> bool:
    price = stance.active_wait_price(row, snapshot_date)
    return (row["card_status"] == "有效" and row["verdict"] == OPPORTUNITY_VERDICT
            and price is not None and row["close"] is not None and row["close"] <= price
            and bool(row["close_date"]) and row["close_date"] <= row["stance_valid_until"])


def opportunity_reason(row: dict, snapshot_date: date) -> str | None:
    """Why a researched candidate is worth acting on now, or None. Research owns every number."""
    if row["card_status"] != "有效" or row["verdict"] != OPPORTUNITY_VERDICT or row["stance_action"] in {"回避", "等证据"}:
        return None
    if row["v2_zone"] == "测算支持区" and row["expected_return"] is not None:
        return f"按情景概率加权的期望年化 {row['expected_return']:.2%}，处于测算支持区（≥{valuation.HURDLE_RATE:.0%}）"
    if at_wait_price(row, snapshot_date):
        return f"收盘价 {row['close']:g} 已不高于研究立场的等待价 {row['stance_price']:.2f}（有效至 {row['stance_valid_until']}）"
    if row["stance_action"] == "现在分批" and _fresh(row["completed_at"], snapshot_date):
        return "研究立场为现在分批（报告 7 日内）"
    return None


AddTriggerMode = Literal["opening_buy", "holding_add"]
AddTriggerStatus = Literal["met", "missed", "undetermined", "check_failed", "pending"]


class AddTriggerCheck(TypedDict):
    status: AddTriggerStatus
    source: str | None
    announced: str | None
    observed: dict[str, str | None] | None
    reason: str | None


class AddTriggerReference(TypedDict):
    mode: AddTriggerMode
    trigger: dict[str, Any]
    check: AddTriggerCheck
    note: str
    report_id: int
    held_shares: NotRequired[int]
    first_tranche_shares: NotRequired[int]
    risk_budget_max_shares: NotRequired[int]


def format_add_trigger(trigger: Mapping[str, Any]) -> str:
    """Format a frozen stance add_trigger without rounding its stored threshold value."""
    # Research's T.op_cash financial table is denominated in 100 million CNY.
    metric = "经营现金流" if trigger["metric"] == "T.op_cash" else str(trigger["metric"])
    unit = "亿元" if trigger["metric"] == "T.op_cash" else "（单位与累计口径同财务表）"
    op = {">=": "≥", "<=": "≤"}[str(trigger["op"])]
    # Shortest round-trip text so the shown threshold equals the frozen value exactly.
    value = trigger["value"]
    shown = str(int(value)) if float(value).is_integer() else repr(float(value))
    return f"{trigger['period']} {metric} {op} {shown} {unit}"


def add_trigger_check_summary(
    checks: Sequence[Mapping[str, Any]] | None,
    check_failure: Mapping[str, Any] | None = None,
) -> AddTriggerCheck:
    """Project factual disclosure-check status for a card's frozen add_trigger."""
    for check in checks or ():
        if check.get("ref") == "add_trigger":
            outcome = check.get("outcome")
            status: AddTriggerStatus = outcome if outcome in ("met", "missed", "undetermined") else "undetermined"
            observed = check.get("observed")
            return AddTriggerCheck(
                status=status,
                source=check.get("source"),
                announced=check.get("announced"),
                observed=dict(observed) if isinstance(observed, Mapping) else None,
                reason=check.get("reason"),
            )
    return AddTriggerCheck(status="check_failed" if check_failure else "pending",
                           source=None, announced=None, observed=None, reason=None)


CHECK_STATUS_LABELS: dict[AddTriggerStatus, str] = {
    "met": "已披露达标，后续批次仍须更新有效研究确认",
    "missed": "已披露未达标，政策指南建议复核是否减仓而非作为加仓依据",
    "undetermined": "披露已见但暂无法判定",
    "check_failed": "披露核对采集失败，状态待核实",
    "pending": "目标期尚未核对到披露（未披露不视为未达到）",
}


def add_trigger_reference(trigger: Mapping[str, Any], check: AddTriggerCheck, *,
                          report_id: int, held_shares: int | None = None) -> AddTriggerReference:
    """Freeze decision-time evidence separately from any later disclosure."""
    mode: AddTriggerMode = "opening_buy" if held_shares is None else "holding_add"
    guidance = ("按政策定仓指南，检查点不阻止首批开仓，不足一手不提前下一批" if held_shares is None else
                "add_ready 仅表示收盘价达当前盲研卡价格门槛，不得重复以首批名义追加")
    ref: AddTriggerReference = {
        "mode": mode, "report_id": report_id, "trigger": dict(trigger), "check": check,
        "note": (f"冻结检查点：{format_add_trigger(trigger)}（{CHECK_STATUS_LABELS[check['status']]}）。"
                 f"{guidance}；后续批次待披露达标且更新有效研究确认。仅供参考，不改变现行价格资格与宿主硬裁决。"),
    }
    if held_shares is not None:
        ref["held_shares"] = held_shares
    return ref


def _checkpoint_detail(row: dict) -> str:
    trigger = row["stance_add_trigger"]
    if trigger is None:
        return ""
    return (
        f"动作上限为首批（position-size tranches[0]，不足一手则为 0）；加仓检查点："
        f"{format_add_trigger(trigger)}（参考，不阻止首批）；"
        "目标期间披露达到阈值且更新的有效研究确认后，才按立场加后续批次；未达到则复核是否减仓；"
        "未披露不视为未达到。"
    )


def _caution_detail(card: dict) -> str:
    """Display Research's warnings without changing eligibility or recomputing its prices."""
    cautions = research_cautions(card)
    parts = []
    if cautions.get("report_boundary") is True:
        parts.append("报告形成时为边界立场：同样材料重跑可能得出相反立场，不代表稳定的买入优势")
    if cautions.get("current_boundary") is True:
        parts.append("当前价格处于边界：现价与期望回报门槛价相差不超过5%")
    if questions := cautions.get("open_questions"):
        prefix = ("已通过复核，但以下复核问题未解决（含遗漏）：" if any(q.get("type") == "omission" for q in questions)
                  else "已通过复核，但以下问题尚未答完：")
        parts.append(prefix + "；".join(f"[{q['id']} / {q['where']}] {q['problem']}" for q in questions))
    unknown = []
    if cautions.get("report_boundary") is None:
        unknown.append("报告边界")
    if card["current"].get("valuation") is not None and cautions.get("current_boundary") is None:
        unknown.append("当前边界")
    if "open_questions" not in cautions:
        unknown.append("未答问题记录")
    if unknown:
        parts.append("/".join(unknown) + "未提供或不可判定，不代表判断稳定或问题已完整回答")
    if not parts:
        return ""
    return f"；Research 风险提示（{card['code']} 报告 #{card['report_id']}）：" + "；".join(parts)


def _evidence(row: dict) -> dict:
    return {key: row[key] for key in ("code", "report_id", "close_date", "close")} | research_cautions(row["card"])


def _best_comparison(holding: dict, candidates: list[dict], mismatches: list[str]) -> dict | None:
    """Keep the best candidate whose advantage survives fees and dividend sensitivity."""
    neutral = holding["neutral_return"]
    best = None
    for candidate in candidates:
        if candidate["card_status"] != "有效" or candidate["verdict"] != OPPORTUNITY_VERDICT or candidate["neutral_return"] is None:
            continue
        valuation = candidate["card"]["current"].get("valuation") or {}
        horizon = valuation.get("horizon")
        if horizon is None or horizon <= 0 or candidate["neutral_return"] - neutral < 0.03:
            continue
        pair = f"{holding['code']}/{candidate['code']}"
        if not holding["close_date"] or not candidate["close_date"]:
            mismatches.append(f"{pair} 缺少收盘日，未比较机会成本")
            continue
        days = abs((date.fromisoformat(holding["close_date"]) - date.fromisoformat(candidate["close_date"])).days)
        if days > 3:
            mismatches.append(f"{pair} 收盘日相差 {days} 个自然日（超过3日），未比较机会成本")
            continue
        low = valuation.get("neutral_return_without_dividends")
        holding_low = (holding["card"]["current"].get("valuation") or {}).get("neutral_return_without_dividends")
        if low is None or holding_low is None or not -1 <= low <= candidate["neutral_return"] or not -1 <= holding_low <= neutral:
            mismatches.append(f"{pair} 缺少适用的分红敏感性值，未比较机会成本")
            continue
        # Compare exact decimal returns at the 3pp boundary; the upper holding return includes dividends.
        cost = (Decimal(str(STAMP_TAX_RATE)) + 2 * Decimal(str(COMMISSION_RATE))) / Decimal(str(horizon))
        advantage = Decimal(str(low)) - Decimal(str(neutral)) - cost
        if advantage < Decimal("0.03"):
            nominal = Decimal(str(candidate["neutral_return"])) - Decimal(str(neutral)) - cost
            mismatches.append(f"{pair} 扣费后优势未稳健达到3个百分点"
                              f"（计分红 {nominal * 100:.2f} 个百分点，候选不计累计分红 {advantage * 100:.2f} 个百分点）；"
                              "现金流未核对，不提示换仓优势")
        elif best is None or advantage > best[0]:
            best = advantage, cost, candidate, horizon, low
    if best is None:
        return None
    advantage, cost, candidate, horizon, low = best
    return dict(holding=_evidence(holding), candidate=_evidence(candidate), holding_neutral_return=neutral,
                candidate_neutral_return=candidate["neutral_return"], candidate_horizon=horizon,
                annual_switch_cost=float(cost), net_advantage=float(advantage), candidate_return_without_dividends=low,
                comparison_basis="候选不计累计分红、持仓计全部分红；仅非负冻结分红假设内的敏感性比较，非真实收益上下界")


def summarize(result: dict, holding_codes: list[str], snapshot_date: date,
              untradable_boards: list[str] | None = None) -> tuple[dict, list[dict], list[dict]]:
    """Return research, informational prompts, and thesis-only review escalations.

    Candidates on a board the account cannot trade stay in research but are never named by
    buy/switch advice.
    """
    cards = {card["code"]: card for card in result.get("cards", [])}
    research = {
        "status": result["status"],
        "holdings": [project_card(code, cards.get(code)) for code in dict.fromkeys(holding_codes)],
        "candidates": [
            project_card(code, cards[code]) for code in sorted(cards.keys() - holding_codes) if cards[code]["status"] == "有效"
        ],
        "missing": [item["code"] for item in result.get("missing", [])],
        "opportunity_costs": [],
    }
    prompts, escalations = [], []
    def prompt(code, kind, detail, evidence):
        prompts.append(dict(code=code, kind=kind, detail=detail, evidence=evidence))

    if result["status"] == "unavailable":
        prompt(None, "research_unavailable", f"论点卡状态未知：{result['reason']}", {})
    mismatches = [result["reason"]] if result.get("reason") else []
    blocked = [c["code"] for c in research["candidates"] if not boards.advisable(c["code"], untradable_boards)]
    if blocked:
        labels = dict.fromkeys(boards.LABELS[boards.board(c)] for c in blocked)
        mismatches.append(f"{'、'.join(blocked)} 所属板块（{'、'.join(labels)}）账户无交易权限（风险政策 untradable_boards），"
                          "保留研究，不作机会提示或换仓候选")
    advisable = [c for c in research["candidates"] if c["code"] not in blocked]
    grouped = {}
    for holding in research["holdings"]:
        code, card = holding["code"], holding["card"]
        if holding["card_status"] == "待复核":
            labels = []
            for event in card["pending_events"]:
                kind = event.get('kind') or event.get('type') or '未分类'
                review = '；' + event['review']['label'] if isinstance(event.get('review'), dict) else ''
                labels.append(f"{event.get('title') or '待复核事件'}（{kind}{review}）")
            events = "；".join(labels) or "Research 论点卡待复核"
            escalations.append(dict(code=code, reason_code="research_thesis_review", report_id=card["report_id"], events=events))
            continue
        if holding["card_status"] != "有效":
            continue
        if holding["zone"] == "测算透支区":
            detail = f"{code} 收盘价 {holding['close']} 处于测算透支区，复核经营假设与退出倍数"
            prompt(code, "valuation_stretched", detail + _caution_detail(card), _evidence(holding))
        if holding["neutral_return"] is not None:
            comparison = _best_comparison(holding, advisable, mismatches)
            if comparison:
                research["opportunity_costs"].append(comparison)
                grouped.setdefault(comparison["candidate"]["code"], []).append(comparison)
    for code, comparisons in grouped.items():
        compared_codes = [code, *(item["holding"]["code"] for item in comparisons)]
        if not any(_fresh(cards[c].get("completed_at"), snapshot_date) for c in compared_codes):
            continue
        candidate = cards[code]
        names = "/".join(cards[c].get("name") or c for c in compared_codes[1:])
        maximum = max(item["net_advantage"] for item in comparisons)
        caveats = dict.fromkeys(caveat for c in compared_codes
                               if (caveat := (cards[c]["current"].get("valuation") or {}).get("assumption")))
        detail = (f"{candidate.get('name') or code} {code} 中性年化 "
                  f"{comparisons[0]['candidate_neutral_return']:.2%}，按候选不计累计分红、持仓计全部分红，扣费后比 {names} "
                  f"高 ≥3 个百分点（最大差 {maximum * 100:.4f} 个百分点），仅冻结分红敏感性、非真实收益界限；情景未经记分，仅提示复核")
        detail += "".join(_caution_detail(cards[c]) for c in dict.fromkeys(compared_codes))
        detail += "".join(f"；Research 注：{caveat}" for caveat in caveats)
        prompt(code, "opportunity_cost", detail, {"comparisons": comparisons})
    for candidate in advisable:
        if reason := opportunity_reason(candidate, snapshot_date):
            code = candidate["code"]
            name = candidate["card"].get("name") or code
            detail = f"{name} {code}：{reason}；研究立场 {candidate['stance_action'] or '未记录'}。"
            detail += _checkpoint_detail(candidate) + "情景未经记分，按 position-size 定仓后再决定，不构成已形成的交易动作"
            keys = ("stance_action", "stance_price", "stance_valid_until", "stance_add_trigger", "expected_return", "v2_zone")
            evidence = _evidence(candidate) | {key: candidate[key] for key in keys}
            prompt(code, "research_opportunity", detail + _caution_detail(candidate["card"]), evidence)
    if mismatches:
        research["reason"] = "；".join(mismatches)
    return research, prompts, escalations


def _fresh(completed_at: object, snapshot_date: date) -> bool:
    if not isinstance(completed_at, str):
        return False
    try:
        completed = datetime.fromisoformat(completed_at)
    except ValueError:
        return False
    # Research timestamps are Shanghai dates; naive values are treated as already local.
    if completed.tzinfo is not None:
        completed = completed.astimezone(SHANGHAI_TZ)
    return 0 <= (snapshot_date - completed.date()).days <= 7
