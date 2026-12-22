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


def tool_wording(resource: str, bindings: dict[str, tuple[type[BaseModel], tuple[str | None, ...]]],
                 **facts: object) -> type[GenerateJsonSchema]:
    """Bind public roles to model fields (None describes the object), before Pydantic emits $refs."""
    slots = {model: {name: f"{role}.{name}" if name else role for name in names}
             for role, (model, names) in bindings.items()}
    texts = load_texts(resource, *(key for fields in slots.values() for key in fields.values()))
    if facts:
        texts = {k: _ENV.from_string(v).render(**facts) for k, v in texts.items()}

    class ToolSchema(GenerateJsonSchema):
        def model_schema(self, schema):
            node = super().model_schema(schema)
            for name, key in slots.get(schema["cls"], {}).items():
                target = node if name is None else node["properties"][name]
                target["description"] = texts[key]
            return node

    return ToolSchema
