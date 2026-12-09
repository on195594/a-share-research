"""Render the model-facing templates."""

from pathlib import Path
from typing import TYPE_CHECKING

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from a_share_research import forecasts, report, valuation

if TYPE_CHECKING:
    from a_share_research.material import Material


_PROMPTS = Path(__file__).with_name("prompts")
_ENV = Environment(loader=FileSystemLoader(_PROMPTS), undefined=StrictUndefined,
                   autoescape=False, keep_trailing_newline=True)
_ENV.globals.update(hurdle_pct=f"{float(valuation.HURDLE_RATE) * 100:g}", max_exit_pe=valuation.MAX_EXIT_PE,
                    verdicts=report.VERDICTS)


def render_prompt(template: str, **facts) -> str:
    return _ENV.get_template(template).render(**facts)


def schema_facts(material: "Material") -> dict:
    facts = {key: bool(material.extra.get(key)) for key in ("question", "feedback", "prior", "events")}
    anchor = (material.extra.get("prior") or {}).get("valuation_anchor") or {}
    facts["prior_anchored"] = bool(facts["prior"] and anchor.get("same_period_no_events") is True)
    facts["prior_pure"] = bool(anchor.get("pure_continuation", True))
    if not facts["feedback"]:
        base = forecasts.base_period(material.table)
        facts.update(years=valuation.years(material.table), next_period=forecasts.next_period(base) if base else None)
    return facts


def output_schema(material: "Material") -> str:
    return render_prompt("output_schema.j2", **schema_facts(material))
