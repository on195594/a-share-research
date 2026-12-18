"""Draft presentation and projections for reviewed delivery."""
import json

from a_share_research import report as report_body, valuation
from a_share_research.material import Material
from a_share_research.prompts import render_prompt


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


def open_questions(problems: list[dict], reviewed: bool) -> list[dict] | None:
    """Only explicitly non-blocking issues from the final review may ship."""
    if reviewed and problems and all(p.get("id") and p.get("blocking") is False for p in problems):
        return problems
    return None
