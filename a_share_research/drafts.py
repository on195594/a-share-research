"""Draft presentation and projections for reviewed delivery."""
import json
import re

from a_share_research import report as report_body, valuation
from a_share_research.checking import SECTIONS
from a_share_research.material import Material
from a_share_research.prompts import render_prompt
from a_share_research.gate import digest


def program_valuation(report: dict | None, material: Material) -> str:
    """The valuation the report page shows for this draft, so judgments about price use the program's numbers."""
    summary = valuation.program_summary((report or {}).get("valuation"), material.table, material.market_date)
    if summary is None:
        return ""
    return render_prompt("program_valuation.j2", summary=json.dumps(summary, ensure_ascii=False))


def published(report: dict) -> dict:
    """Fields of a passed report that are saved; optional judgment fields only when the contract produced them."""
    return {k: report[k] for k in report_body.PUBLISHED_REQUIRED_FIELDS} | {
        k: report[k] for k in report_body.PUBLISHED_FIELDS if k not in report_body.PUBLISHED_REQUIRED_FIELDS and k in report}


def _verified_facts(report: dict | None, problems: list[dict], *, reviewed: bool = False) -> dict:
    """Retain unflagged claims only after semantic review of this exact report completed."""
    if not report or not reviewed or any(p["where"] == "review" for p in problems):
        return {}
    # A carried issue retains its original target. Reordering/replacing a draft can move that
    # disputed claim; without a new position mapping no subset is safe to endorse.
    draft_sha256 = digest(report)
    if any(p.get("id") and p.get("draft_sha256") != draft_sha256 for p in problems):
        return {}
    flagged = set()
    for problem in problems:
        targets = set()
        for location in problem["where"].split("/"):
            location = location.strip()
            if location == "missing":
                continue
            match = re.fullmatch(r"(risks|business|financial|answer|checkpoints|prior_status)(?:\[(\d+)\])?", location)
            if not match:
                return {}
            section, index = match.groups()
            items = report.get(section)
            if not isinstance(items, list) or not items or (index is not None and int(index) >= len(items)):
                return {}
            targets.add(section if index is None else f"{section}[{int(index)}]")
        # A global or unlocatable finding cannot establish which claims were unaffected.
        if not targets:
            return {}
        flagged.update(targets)
    facts = {
        section: [item for i, item in enumerate(report.get(section) or [])
                  if isinstance(item, dict) and section not in flagged and f"{section}[{i}]" not in flagged]
        for section in (*SECTIONS, "answer")
    }
    return facts if any(facts.values()) else {}


# Where an unanswered part of the user's question can stay open without withholding the verified rest.
OPEN_QUESTION_WHERE = re.compile(r"answer\[\d+\]|prior_status\[\d+\]|valuation|missing|gaps\[\d+\]")


def open_questions(problems: list[dict], reviewed: bool) -> list[dict] | None:
    """Unresolved review issues that may ship as named gaps, or None when any of them must block.

    Only a completed review of the final draft qualifies. An issue the reviewer did not mark as blocking
    (reviewing.ReviewLedger.accept) ships wherever it points; issues recorded before that flag existed count as blocking. When the budget ends with blocking issues
    open, an `omission` still ships: the published content is incomplete, not wrong, and withholding the
    whole report cost more than reading it with the omission named. A blocking `question` ships only about
    the answer, a prior item's status, the scenario valuation, or evidence still missing. A disputed claim
    or a blocking question about a published fact, verdict or stance still blocks."""
    if not problems or not reviewed:
        return None
    if all(p.get("id") and (not p.get("blocking", True) or p.get("type") == "omission"
                            or p.get("type") == "question" and OPEN_QUESTION_WHERE.fullmatch(str(p.get("where"))))
           for p in problems):
        return problems
    return None
