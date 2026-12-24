"""Score the review-issue classifier on labelled production issues, before its wording, rule or model changes.

    uv run python scripts/issue_eval.py [--model openai/gpt-6-luna]

issue_labels.json says whether each issue names an error in the draft (`return`) or not (`ship`); `unsure` is not scored.
This repository is public, so the drafts and issues stay in a private file that the labels pin by digest. Every issue is
asked with the categories in shipped and in reversed order, and the worse order must not exceed the accepted misses
(errors that would ship) or false returns.
"""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path

from a_share_research import model_profile, research_mcp

HERE = Path(__file__).resolve().parent
LABELS = HERE / "issue_labels.json"
CASES = Path("~/.local/share/a-share-research-evaluations/luna-issues-20261225/cases.json").expanduser()


def requests(cases: list[dict], *, reverse: bool) -> list[tuple[str, dict]]:
    """Production's own requests, each with its review round."""
    out = []
    for case in cases:
        for request in research_mcp._issue_questions(case["issues"], case["report"]):
            context = request["context"]
            if reverse:
                context = context | {"questions": {k: q | {"criteria": dict(reversed(q["criteria"].items()))}
                                                   for k, q in context["questions"].items()}}
            out.append((case["round"], context))
    return out


def classify(provider: str, model: str, contexts: list[dict]) -> list[dict]:
    done = subprocess.run(["node", str(HERE / "classify.ts")], check=True, stdout=subprocess.PIPE, text=True,
                          input=json.dumps({"provider": provider, "model": model, "contexts": contexts}))
    return json.loads(done.stdout)


def score(returned: dict[str, bool], labels: dict[str, str]) -> dict[str, list[str]]:
    if returned.keys() != labels.keys():
        raise ValueError(f"标签与样本不一致：{sorted(returned.keys() ^ labels.keys())}")
    return {"missed": [k for k, v in labels.items() if v == "return" and not returned[k]],
            "false_returns": [k for k, v in labels.items() if v == "ship" and returned[k]]}


def main() -> int:
    default = model_profile.PROFILE.classifiers["issues"]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=f"{default.provider}/{default.model}", help="provider/model，默认随镜像发布的分类器")
    parser.add_argument("--cases", type=Path, default=CASES)
    args = parser.parse_args()
    pinned = json.loads(LABELS.read_text(encoding="utf-8"))
    raw = args.cases.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pinned["cases_sha256"]:
        raise SystemExit("样本文件与标签不是同一版本")
    cases, labels, accepted = json.loads(raw), pinned["labels"], pinned["accepted"]
    cost, orders = 0.0, {}
    for order in ("shipped", "reversed"):
        asked = requests(cases, reverse=order == "reversed")
        results = classify(*args.model.split("/", 1), [context for _, context in asked])
        returned = {}
        for (round_, _), result in zip(asked, results, strict=True):
            if result["stopReason"] != "stop":
                raise SystemExit(f"{round_} 未得到答案，本次不计分")
            cost += ((result["usage"] or {}).get("cost") or {}).get("total", 0)
            for key, answer in result["answers"].items():
                category = research_mcp.issue_category(answer)
                returned[f"{round_}.{key[1:].split('_')[0]}"] = category in research_mcp.BLOCKING_CATEGORIES
        orders[order] = (returned, score(returned, labels))
    worst = {k: max(len(s[k]) for _, s in orders.values()) for k in accepted}
    kinds = list(labels.values())
    print(json.dumps({"model": args.model, "errors": kinds.count("return"), "not_errors": kinds.count("ship"),
                      "worst": worst, "accepted": accepted, "orders": {k: s for k, (_, s) in orders.items()},
                      "order_flips": [k for k in labels if orders["shipped"][0][k] != orders["reversed"][0][k]],
                      "cost_usd": round(cost, 4)}, ensure_ascii=False, indent=2))
    return int(any(worst[k] > accepted[k] for k in accepted))


if __name__ == "__main__":
    raise SystemExit(main())
