"""Identity tests for v4 parameter-only manifests and offline verification of archived v3 manifests."""
import hashlib
import shutil

import pytest

from a_share_research import gate
from a_share_research.policy import identity


def resign(manifest):
    manifest['identity'] = 'policy:' + gate.digest({k: v for k, v in manifest.items() if k != 'identity'})
    return manifest


def _synthetic_v3_manifest(parameters: dict) -> dict:
    guides = {'a-stock-monitor/SKILL.md': '# Archived guide\n', 'rules.json': '{"version":1}\n'}
    guide_hashes = {
        identity.GUIDE + rel: hashlib.sha256(body.encode('utf-8')).hexdigest()
        for rel, body in guides.items()
    }
    rule_hash = hashlib.sha256(b'# Archived rules\n').hexdigest()
    rules = identity._rules(rule_hash, guide_hashes)
    manifest = {
        'schema_version': 3,
        'policy': 'v0',
        'parameters': json_copy(parameters),
        'rules_hash': gate.digest(rules),
        'guide_version': gate.digest(guide_hashes),
        'files': {'rules': rules, 'guides': guide_hashes},
        'guides': guides,
    }
    return resign(manifest)


def json_copy(parameters: dict) -> dict:
    return identity._copy(parameters)


def test_v4_parameter_identity_and_immutability():
    parameters = {'source': 'explicit-identity-test', 'nested': {'values': [1, True, None]}}
    manifest = identity.build(parameters)
    identity.verify(manifest)
    assert manifest['identity'].startswith('policy:')
    assert manifest['schema_version'] == 4
    assert set(manifest) == {'schema_version', 'policy', 'parameters', 'identity'}
    assert identity.installed(manifest) is True
    parameters['nested']['values'].append('later edit')
    assert manifest['parameters']['nested']['values'] == [1, True, None]
    assert identity.build(manifest['parameters']) == manifest


@pytest.mark.parametrize('parameters', [{}, [], {'number': float('inf')}, {'number': float('nan')},
    {'nested': {1: 'numeric key'}}, {'tuple': (1, 2)}, {'text': '\ud800'}])
def test_parameters_require_strict_json(parameters):
    with pytest.raises(identity.IdentityError):
        identity.build(parameters)


def test_different_parameters_have_different_identity():
    first = identity.build({'source': 'explicit-first-parameter-variant'})
    second = identity.build({'source': 'explicit-second-parameter-variant'})
    assert first['identity'] != second['identity']
    assert first['schema_version'] == second['schema_version'] == 4


@pytest.mark.parametrize('mutation', [
    lambda m: m.update(identity='policy:' + '0' * 64),
    lambda m: (m.update(policy='v1'), resign(m)),
    lambda m: (m.update(extra=True), resign(m)),
    lambda m: (m.update(parameters={}), resign(m)),
])
def test_tampered_v4_manifest_is_rejected(mutation):
    manifest = identity.build({'source': 'explicit-identity-test'})
    tampered = dict(manifest)
    mutation(tampered)
    with pytest.raises(identity.IdentityError):
        identity.verify(tampered)


def test_archived_v3_manifest_verifies_offline_and_rejects_tampering(tmp_path, monkeypatch):
    v3 = _synthetic_v3_manifest({'source': 'archived-v3'})
    monkeypatch.setattr(identity, 'ROOT', tmp_path)
    identity.verify(v3)
    assert identity.installed(v3) is True

    for field in ('rules_hash', 'guide_version', 'identity'):
        broken = identity._copy(v3)
        broken[field] = '0' * 64
        with pytest.raises(identity.IdentityError):
            identity.verify(broken)

    body_tampered = identity._copy(v3)
    body_tampered['guides']['a-stock-monitor/SKILL.md'] += '\nExplicit tamper variant.\n'
    with pytest.raises(identity.IdentityError, match='指南正文哈希'):
        identity.verify(resign(body_tampered))

    rule_tampered = identity._copy(v3)
    rule = next(path for path in rule_tampered['files']['rules'] if path.endswith('.json'))
    rule_tampered['files']['rules'][rule] = '0' * 64
    rule_tampered['rules_hash'] = gate.digest(rule_tampered['files']['rules'])
    with pytest.raises(identity.IdentityError, match='规则清单'):
        identity.verify(resign(rule_tampered))


@pytest.mark.parametrize('version', [1, 2, 5, True])
def test_verify_rejects_unsupported_schema_versions(version):
    manifest = identity.build({'source': 'explicit-identity-test'})
    manifest['schema_version'] = version
    assert identity.installed(manifest) is False
    with pytest.raises(identity.IdentityError):
        identity.verify(manifest if version is True else resign(manifest))


def test_editing_rules_or_guides_on_disk_does_not_change_v4_identity(tmp_path, monkeypatch):
    root = tmp_path / 'a_share_research/policy/v0'
    shutil.copytree(identity.ROOT / identity.GUIDE, root / 'guide')
    shutil.copyfile(identity.ROOT / identity.RULES, tmp_path / identity.RULES)
    monkeypatch.setattr(identity, 'ROOT', tmp_path)
    original = identity.build({'source': 'explicit-identity-test'})
    (root / '__init__.py').write_text('# Refactored policy implementation.\n')
    (tmp_path / identity.RULES).write_text('# Edited rules documentation.\n')
    (root / 'guide' / 'example.md').write_text('# New guide document.\n')
    assert identity.build(original['parameters']) == original
