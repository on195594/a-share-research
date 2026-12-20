"""Render task instructions with only the settings supplied by their owner."""
from a_share_research.formats import text_environment

_ENV = text_environment("prompts")


def render_prompt(template: str, **facts: object) -> str:
    return _ENV.get_template(template).render(**facts)
