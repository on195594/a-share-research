"""Parameter identity of the active policy (v4) and verification of archived manifests."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re

from a_share_research import gate


ROOT = Path(__file__).absolute().parents[2]
GUIDE = 'a_share_research/policy/v0/guide/'
SCHEMA_VERSION = 4
RULES = 'a_share_research/policy/v0/RULES.md'
FIELDS = {'schema_version', 'policy', 'parameters', 'identity'}
V3_FIELDS = {'schema_version', 'policy', 'parameters', 'rules_hash',
             'guide_version', 'files', 'guides', 'identity'}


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


def _rules(rule_hash, guide_hashes):
    return {RULES: rule_hash, **{path: sha for path, sha in guide_hashes.items() if path.endswith('.json')}}


def installed(manifest: dict) -> bool:
    return (isinstance(manifest, dict)
            and manifest.get('schema_version') in (3, SCHEMA_VERSION)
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
    """Verify v4 parameter manifests and archived v3 manifests independently of disk files."""
    value = _copy(manifest)
    if type(value) is not dict or type(value.get('schema_version')) is not int:
        raise IdentityError('政策身份结构不支持')
    version = value['schema_version']
    if version == SCHEMA_VERSION:
        if (set(value) != FIELDS or value['policy'] != 'v0'
                or type(value['parameters']) is not dict or not value['parameters']):
            raise IdentityError('政策身份结构不支持')
        claimed = value.pop('identity')
        if claimed != 'policy:' + gate.digest(value):
            raise IdentityError('政策身份内容哈希不一致')
        return
    if version != 3:
        raise IdentityError('政策身份结构不支持')
    if (set(value) != V3_FIELDS or value['policy'] != 'v0'
            or type(value['parameters']) is not dict or not value['parameters']
            or type(value['files']) is not dict or set(value['files']) != {'rules', 'guides'}
            or type(value['guides']) is not dict or not value['guides']):
        raise IdentityError('政策身份结构不支持')
    files = value['files']
    guide_hashes = {}
    for relative, content in value['guides'].items():
        _path(relative)
        if type(content) is not str:
            raise IdentityError('指南须为 UTF-8 文本')
        guide_hashes[GUIDE + relative] = hashlib.sha256(content.encode('utf-8')).hexdigest()
    if files['guides'] != guide_hashes:
        raise IdentityError('指南正文哈希不一致')
    rules = files['rules']
    rule_hash = rules.get(RULES) if isinstance(rules, dict) else None
    if not isinstance(rule_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', rule_hash):
        raise IdentityError('规则索引哈希无效')
    if rules != _rules(rule_hash, guide_hashes):
        raise IdentityError('规则清单与指南规则不一致')
    if value['rules_hash'] != gate.digest(rules) or value['guide_version'] != gate.digest(guide_hashes):
        raise IdentityError('政策身份的分类哈希不一致')
    claimed = value.pop('identity')
    if claimed != 'policy:' + gate.digest(value):
        raise IdentityError('政策身份内容哈希不一致')
