"""Pydantic schema and validation messages for model-facing tools."""

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema


def inline_json_schema_defs(schema: dict) -> dict:
    """Inline references to local Pydantic definitions, retaining field overrides."""
    definitions = schema.get('$defs', {})

    def expand(node):
        if isinstance(node, list):
            return [expand(item) for item in node]
        if not isinstance(node, dict):
            return node
        if '$ref' in node:
            target = definitions[node['$ref'].removeprefix('#/$defs/')]
            node = target | {key: value for key, value in node.items() if key != '$ref'}
        return {key: expand(value) for key, value in node.items()}

    return expand({key: value for key, value in schema.items() if key != '$defs'})


def omit_null(node):
    """Advertise fields defaulting to None as omittable, retaining their value constraints."""
    if isinstance(node, list):
        return [omit_null(item) for item in node]
    if not isinstance(node, dict):
        return node
    if node.get('default', ...) is None and {'type': 'null'} in node.get('anyOf', ()):
        branches = [branch for branch in node['anyOf'] if branch != {'type': 'null'}]
        value = branches[0] if len(branches) == 1 else {'anyOf': branches}
        node = value | {key: item for key, item in node.items() if key not in ('anyOf', 'default')}
    return {key: omit_null(value) for key, value in node.items()}


def strict_tool_schema(model: type[BaseModel], *, omit_optional_nulls: bool = False,
                       schema_generator: type[GenerateJsonSchema] = GenerateJsonSchema) -> dict:
    """Inline a strict tool model's schema, optionally representing nullable defaults by omission."""
    schema = inline_json_schema_defs(model.model_json_schema(schema_generator=schema_generator))
    return omit_null(schema) if omit_optional_nulls else schema


def validation_message(errors) -> str:
    """Format a bounded validation error with the paths of the rejected fields."""
    fields = []
    for error in errors[:8]:
        path = '.'.join(str(part) for part in error['loc']) or 'arguments'
        reason = error['msg'].removeprefix('Value error, ')
        fields.append(f'{path[:160]}: {reason[:240]}')
    return '；'.join(fields)[:1000]
