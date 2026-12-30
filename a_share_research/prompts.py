"""Render task instructions with only the settings supplied by their owner."""
import hashlib
from pathlib import Path

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema

from a_share_research import gate
from a_share_research.formats import text_environment

_ROOT = Path(__file__).with_name("prompts")
_ENV = text_environment("prompts")


def render_prompt(template: str, **facts: object) -> str:
    return _ENV.get_template(template).render(**facts)


def load_texts(resource: str, *keys: str, source_order: bool = False,
               templates: dict[str, dict[str, object]] | None = None) -> dict[str, str]:
    """Verify the contract's keys. Prose can order them independently of the tool schema."""
    values = gate.loads_strict((_ROOT / resource).read_text(encoding="utf-8"))
    if not isinstance(values, dict) or values.keys() != set(keys):
        raise ValueError(f"{resource}: expected keys {keys}")
    if any(not isinstance(v, str) or not v.strip() for v in values.values()):
        raise ValueError(f"{resource}: expected non-empty text")
    for key, facts in (templates or {}).items():
        values[key] = _ENV.from_string(values[key]).render(**facts)
        if not values[key].strip():
            raise ValueError(f"{resource}: empty rendered text for {key}")
    return values if source_order else {key: values[key] for key in keys}


def meanings(resource: str, choices: tuple[str, ...], **facts: object) -> dict[str, str]:
    """One explanation for every allowed answer, in the author's presentation order."""
    return load_texts(resource, *choices, source_order=True,
                      templates={label: dict(label=label, **facts) for label in choices})


def wording_version(capability: str, *, tools: bool = True) -> str:
    """Digest one capability's shipped text, so a revision can never keep its old version."""
    root = _ROOT / capability
    files = {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in root.rglob("*") if path.is_file()}
    if not tools:
        files = {name: digest for name, digest in files.items() if not name.startswith("tools/")}
    if not files:
        raise ValueError(f"{capability}: no shipped wording")
    return hashlib.sha256(gate.canonical(files).encode()).hexdigest()


type FieldWording = tuple[type[BaseModel], dict[str | None, str]]


def tool_wording(resource: str, bindings: dict[str, tuple[type[BaseModel], tuple[str | None, ...]]],
                 *, templates: dict[str, dict[str, object]] | None = None) -> dict[str, FieldWording]:
    """Keep each role independent, even when two tools have the same argument type."""
    slots = {role: {name: f"{role}.{name}" if name else role for name in names}
             for role, (_, names) in bindings.items()}
    texts = load_texts(resource, *(key for fields in slots.values() for key in fields.values()), templates=templates)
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
