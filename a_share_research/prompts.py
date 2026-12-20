"""Render task instructions with only the settings supplied by their owner."""
from pathlib import Path

from a_share_research import gate
from a_share_research.formats import text_environment

_ENV = text_environment("prompts")


def render_prompt(template: str, **facts: object) -> str:
    return _ENV.get_template(template).render(**facts)


def load_texts(resource: str, *keys: str) -> dict[str, str]:
    """Load shipped text in contract order. An asset cannot define tools or answer choices."""
    values = gate.loads_strict((Path(__file__).with_name("prompts") / resource).read_text(encoding="utf-8"))
    if not isinstance(values, dict) or values.keys() != set(keys):
        raise ValueError(f"{resource}: expected keys {keys}")
    if any(not isinstance(v, str) or not v.strip() for v in values.values()):
        raise ValueError(f"{resource}: expected non-empty text")
    return {key: values[key] for key in keys}
