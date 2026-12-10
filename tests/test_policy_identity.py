"""Identity tests for v4 parameter-only manifests and strict schema verification."""

import pytest

from a_share_research import gate
from a_share_research.policy import identity


def resign(manifest):
    manifest['identity'] = 'policy:' + gate.digest({k: v for k, v in manifest.items() if k != 'identity'})
    return manifest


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


@pytest.mark.parametrize('version', [1, 2, 3, 5, True])
def test_verify_rejects_unsupported_schema_versions(version):
    manifest = identity.build({'source': 'explicit-identity-test'})
    manifest['schema_version'] = version
    assert identity.installed(manifest) is False
    with pytest.raises(identity.IdentityError):
        identity.verify(manifest if version is True else resign(manifest))
