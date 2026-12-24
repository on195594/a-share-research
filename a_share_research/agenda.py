"""A continuation's verdict on each risk and checkpoint of the report it follows: report-time rules."""
import re
from typing import Literal, get_args

RiskStatus = Literal["已发生", "仍存在", "已缓解", "已证伪", "无法判断"]
CheckpointStatus = Literal["已触发", "未触发", "未到期", "无法判断"]
RISK_STATUSES = get_args(RiskStatus)
CHECKPOINT_STATUSES = get_args(CheckpointStatus)
STATUSES = {"risks": RISK_STATUSES, "checkpoints": CHECKPOINT_STATUSES}
# Only these state an absence of evidence, so only these may stand without a source.
NO_EVIDENCE = frozenset({"无法判断", "未到期"})

_REF = re.compile(r"(risks|checkpoints)\[(0|[1-9]\d*)\]")


def expected_refs(prior: dict) -> list[str]:
    """Every position of the frozen agenda; a section an older report lacked counts as zero items."""
    return [f"{section}[{i}]" for section in STATUSES for i in range(len(prior.get(section) or []))]


def problems(value, prior: dict) -> list[dict]:
    """Structural checks: one entry per old item, a status from that item's section, a stated reason."""
    wanted = expected_refs(prior)
    if not isinstance(value, list):
        return [{"where": "prior_status", "problem": "接续研究必须提供 prior_status 数组，逐项覆盖："
                 + ("、".join(wanted) or "旧议程为空，预期 []")}]
    found, seen = [], set()
    for i, item in enumerate(value):
        where = f"prior_status[{i}]"
        if not isinstance(item, dict):
            found.append({"where": where, "problem": "条目必须包含 ref、status、text"})
            continue
        ref, status = item.get("ref"), item.get("status")
        match = _REF.fullmatch(ref) if isinstance(ref, str) else None
        if ref not in wanted:
            found.append({"where": where, "problem": f"ref {ref!r} 不在旧议程中；可用："
                          + ("、".join(wanted) or "旧议程为空，prior_status 应为 []")})
        elif ref in seen:
            found.append({"where": where, "problem": f"ref {ref} 重复；每个旧条目只判定一次"})
        else:
            seen.add(ref)
        allowed = STATUSES.get(match[1]) if match else None
        if allowed and status not in allowed:
            assert match is not None
            found.append({"where": where, "problem": f"{match[1]} 的状态不能是 {status!r}；可用：{'、'.join(allowed)}"})
        if isinstance(item.get("text"), str) and not item["text"].strip():
            found.append({"where": where, "problem": "text 须说明本期状态；无法判断时写明缺什么"})
    if missing := [ref for ref in wanted if ref not in seen]:
        found.append({"where": "prior_status", "problem": "缺少这些旧条目的状态：" + "、".join(missing)})
    return found
