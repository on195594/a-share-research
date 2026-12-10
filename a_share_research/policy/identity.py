"""Pure parameter identity of an installable v4 policy."""
from __future__ import annotations

import json
import math
from pathlib import PurePosixPath

from a_share_research import gate


GUIDE = 'a_share_research/policy/guide/'
SCHEMA_VERSION = 4
RULES = 'a_share_research/policy/RULES.md'
FIELDS = {'schema_version', 'policy', 'parameters', 'identity'}


class IdentityError(ValueError):
    """The manifest is invalid or the policy files cannot be read."""


def _json_value(value: object) -> None:
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _json_value(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _json_value(item)
        return
    raise IdentityError('政策身份只能包含有限数字和标准 JSON 类型，键须为字符串')


def _copy(value: dict) -> dict:
    try:
        _json_value(value)
        return json.loads(gate.canonical(value).encode('utf-8'))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise IdentityError('政策身份包含无效 JSON 内容') from exc


def _path(value: object) -> str:
    if (type(value) is not str or not value or '\\' in value
            or PurePosixPath(value).is_absolute() or value != PurePosixPath(value).as_posix()
            or any(part in ('', '.', '..') for part in value.split('/'))):
        raise IdentityError('政策文件路径须为规范的相对路径')
    return value


def installed(manifest: dict) -> bool:
    return (isinstance(manifest, dict)
            and type(manifest.get('schema_version')) is int and manifest['schema_version'] == SCHEMA_VERSION
            and manifest.get('policy') == 'v0')


def build(parameters: dict) -> dict:
    """Capture explicit account policy parameters as an immutable v4 policy identity."""
    if type(parameters) is not dict or not parameters:
        raise IdentityError('政策参数须为非空 JSON 对象')
    manifest = {'schema_version': SCHEMA_VERSION, 'policy': 'v0', 'parameters': _copy(parameters)}
    manifest['identity'] = 'policy:' + gate.digest(manifest)
    verify(manifest)
    return manifest


def verify(manifest: dict) -> None:
    """Verify a v4 manifest against its canonical parameter identity."""
    value = _copy(manifest)
    if type(value) is not dict or type(value.get('schema_version')) is not int:
        raise IdentityError('政策身份结构不支持')
    if (not installed(value) or set(value) != FIELDS
            or type(value['parameters']) is not dict or not value['parameters']):
        raise IdentityError('政策身份结构不支持')
    claimed = value.pop('identity')
    if claimed != 'policy:' + gate.digest(value):
        raise IdentityError('政策身份内容哈希不一致')
