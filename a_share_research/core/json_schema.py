"""Pydantic schema and validation messages for model-facing tools."""

from pydantic import BaseModel


def _inline_tagged_union(schema: dict) -> dict:
    """Fold equal object branches into a tag enum that pi can sample strictly."""
    tag = schema.pop('discriminator')['propertyName']
    shapes, tags = [], []
    for branch in schema['oneOf']:
        props = branch.get('properties', {})
        tag_schema = props.get(tag, {})
        if 'const' not in tag_schema or tag not in branch.get('required', ()):
            return schema
        tags.append(tag_schema['const'])
        common = props | {tag: {k: v for k, v in tag_schema.items() if k != 'const'}}
        shapes.append({k: v for k, v in branch.items() if k != 'title'} | {'properties': common})
    if any(shape != shapes[0] for shape in shapes[1:]):
        return schema  # Distinct shapes require oneOf and host-validated plain calls.
    shared = shapes[0]
    shared['properties'][tag]['enum'] = tags
    return shared | {k: v for k, v in schema.items() if k != 'oneOf'}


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
        result = {key: expand(value) for key, value in node.items()}
        if 'discriminator' in result and 'oneOf' in result:
            return _inline_tagged_union(result)
        return result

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


def strict_tool_schema(model: type[BaseModel], *, omit_optional_nulls: bool = False) -> dict:
    """Inline a strict tool model's schema, optionally representing nullable defaults by omission."""
    schema = inline_json_schema_defs(model.model_json_schema())
    return omit_null(schema) if omit_optional_nulls else schema


def validation_message(errors) -> str:
    """Format a bounded validation error with the paths of the rejected fields."""
    fields = []
    for error in errors[:8]:
        path = '.'.join(str(part) for part in error['loc']) or 'arguments'
        reason = error['msg'].removeprefix('Value error, ')
        fields.append(f'{path[:160]}: {reason[:240]}')
    return '；'.join(fields)[:1000]
