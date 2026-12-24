"""Offline submissions against the captured financial table. All investment judgments are synthetic."""
import json

from a_share_research import agenda, forecasts
from a_share_research.research_mcp import ISSUE_CATEGORIES

TEXT = """## 结论
现金转化仍需核对。[T.op_cash]
## 立场
首批之后观察现金流。[T.op_cash]
## 估值
利润基期待核。[T.revenue]
## 风险
- 现金流波动。[T.op_cash]
## 检查点
- 观察经营现金流。[T.op_cash]
"""
APPROVE = {"agree": True, "critique": "主要判断有依据。", "issues": []}


def decision(material):
    period = forecasts.next_period(forecasts.base_period(material.table))
    result = {"verdict": "需要谨慎", "valuation": {"not_priced": True, "next_evidence": "补齐利润基期"},
              "stance": {"action": "现在分批", "add_trigger": {"metric": "T.op_cash", "period": period, "op": ">=", "value": 200}},
              "forecasts": [{"checkpoint": 1, "metric": "T.op_cash", "period": period, "low": 100,
                             "high": 260, "confidence": 60}]}
    if prior := material.extra.get("prior"):
        result["prior_status"] = [{"ref": ref, "text": "缺少后续披露。", "status": "无法判断"}
                                  for ref in agenda.expected_refs(prior)]
    return result


def write(session, text=TEXT, **fields):
    if session.material.question:
        text += "\n## 回答\n观察现金流回收。[T.op_cash]\n"
    (session.workspace.author / "report.md").write_text(text)
    (session.workspace.author / "decision.json").write_text(json.dumps(decision(session.material) | fields))


def issue_answer(**likely):
    """A category answer whose remaining probability is spread evenly over the other categories."""
    rest = [c for c in ISSUE_CATEGORIES if c not in likely]
    p = likely | dict.fromkeys(rest, (1 - sum(likely.values())) / len(rest))
    return {"type": "choice", "choice": max(p, key=p.get), "probabilities": p, "confidence": max(p.values())}


def classified(receipt, *choices):
    """Every cited sentence consistent; `choices` are the categories of the review issues."""
    def answer(key, question):
        if question["type"] == "bool":
            return {"probability": 0.95}
        if key.endswith("_category"):
            return issue_answer(**{choices[int(key[1:].split("_")[0])]: 0.95})
        return {"choice": "consistent", "probabilities": {"consistent": 0.96, "contradicted": 0.02, "absent": 0.02}}
    return {"results": [{"answers": {k: answer(k, q) for k, q in request["context"]["questions"].items()},
                         "stop_reason": "stop", "usage": {}, "seconds": 0.1,
                         "identity": {"pi_version": "1.9.1"}} for request in receipt["requests"]]}


def reviewed(session, text=TEXT, **fields):
    write(session, text, **fields)
    receipt = session._submit({})
    assert receipt["status"] == "classify", receipt
    assert session._classify_result(classified(receipt))["status"] == "review"
    assert session._review(APPROVE)["status"] == "complete"
