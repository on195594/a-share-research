"""Render the model-facing templates."""

from pathlib import Path
from typing import Protocol

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from a_share_research import forecasts, report, valuation
from a_share_research.model_profile import ActiveProfile

MAX_ALTERNATIVES = 4
KEEP_REASON_CHARS = 200


class PromptMaterial(Protocol):
    intent: report.RunIntent | None
    extra: dict
    table: list[dict]


_PROMPTS = Path(__file__).with_name("prompts")
_ENV = Environment(loader=FileSystemLoader(_PROMPTS), undefined=StrictUndefined,
                   autoescape=False, keep_trailing_newline=True)
_ENV.globals.update(hurdle_pct=f"{float(valuation.HURDLE_RATE) * 100:g}", max_exit_pe=valuation.MAX_EXIT_PE,
                    verdicts=report.VERDICTS)


def render_prompt(template: str, **facts) -> str:
    return _ENV.get_template(template).render(**facts)


def render_capital_system_prompt(active_profile: ActiveProfile) -> str:
    return render_prompt("capital_decide_system.j2", limits=active_profile.profile.limits,
                         max_alternatives=MAX_ALTERNATIVES, keep_reason_chars=KEEP_REASON_CHARS,
                         return_drift_pp=(valuation.RETURN_DRIFT * 100).normalize())


def schema_facts(material: PromptMaterial) -> dict:
    facts = {key: bool(material.extra.get(key)) for key in ("question", "feedback", "prior", "events")}
    anchor = (material.extra.get("prior") or {}).get("valuation_anchor") or {}
    facts["prior_anchored"] = bool(facts["prior"] and anchor.get("same_period_no_events") is True)
    facts["prior_pure"] = material.intent == "continuation"
    if not facts["feedback"]:
        base = forecasts.base_period(material.table)
        facts.update(years=valuation.years(material.table), next_period=forecasts.next_period(base) if base else None)
    return facts


def output_schema(material: PromptMaterial) -> str:
    return render_prompt("output_schema.j2", **schema_facts(material))
