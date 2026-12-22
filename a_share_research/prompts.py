"""Render task instructions with only the settings supplied by their owner."""
from pathlib import Path

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema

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


type FieldWording = tuple[type[BaseModel], dict[str | None, str]]


def tool_wording(resource: str, bindings: dict[str, tuple[type[BaseModel], tuple[str | None, ...]]],
                 *, templates: dict[str, dict[str, object]] | None = None) -> dict[str, FieldWording]:
    """Keep each role independent, even when two tools have the same argument type."""
    slots = {role: {name: f"{role}.{name}" if name else role for name in names}
             for role, (_, names) in bindings.items()}
    texts = load_texts(resource, *(key for fields in slots.values() for key in fields.values()))
    for key, facts in (templates or {}).items():
        texts[key] = _ENV.from_string(texts[key]).render(**facts)
    return {role: (model, {name: texts[key] for name, key in slots[role].items()})
            for role, (model, _) in bindings.items()}


def schema_for(*roles: FieldWording) -> type[GenerateJsonSchema]:
    """One role per model in this export. Pydantic shares nested definitions across references."""
    slots = dict(roles)
    if len(slots) != len(roles):
        raise ValueError("Conflicting roles for one model in a single schema")

    class ToolSchema(GenerateJsonSchema):
        def model_schema(self, schema):
            node = super().model_schema(schema)
            for name, text in slots.get(schema["cls"], {}).items():
                target = node if name is None else node["properties"][name]
                target["description"] = text
            return node

    return ToolSchema
