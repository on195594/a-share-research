"""Real registry + full identities in local installations and temporary SQLite.

Docker orchestration remains simulated by test_deploy_tools; not production acceptance.
"""
from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from a_share_research import db, deploy
from a_share_research.policy.v0 import risk_budget


def freeze(image='new-web'):
    return deploy.freeze_policy({'web': image}, code='abc1234')


def test_standing_authorization_and_matched_gate_are_idempotent(local_policy):
    local = local_policy()
    frozen = freeze()
    assert frozen['parameters'] == local.old['parameters'] == local.target['parameters']
    assert frozen['diff']['parameters_changed'] is False
    assert frozen['diff']['rules'] == [local.old['rules_hash'], local.target['rules_hash']]
    assert local.old['rules_hash'] != local.target['rules_hash']
    assert frozen['intent']['identity'] == local.target['identity']
    assert frozen['intent']['expected_id'] == local.activation['id']
    assert frozen['intent']['request_id'] == f"release-abc1234-after-{local.activation['id']}"
    local.current = 'new-web'
    result = deploy.policy_gate(frozen)
    assert result['activation']['activated_by'] == 'local:deploy'
    assert result['installed'] is True and local.count() == 2
    assert deploy.policy_gate(frozen) == result
    assert local.count() == 2
    # A release of a fully matched actual installation needs no new activation.
    frozen = freeze()
    deploy.policy_gate(frozen)
    assert local.count() == 2


@pytest.mark.parametrize('fault', ['cas', 'write', 'expired', 'uninstalled', 'unknown', 'historical'])
def test_gate_failures_never_accept_unknown_or_historical_latest(local_policy, monkeypatch, fault):
    local = local_policy()
    frozen = freeze()
    local.current = 'new-web'
    if fault == 'cas':
        local.command(deploy.POLICY_ACTIVATE, dict(identity=local.target['identity'], parameters=local.target['parameters'],
            expected_id=1, request_id='other-owner-choice', reason='do not bypass CAS'))
    if fault == 'write': local.failed_writes = True
    if fault == 'expired':
        original = deploy.policy_probe
        monkeypatch.setattr(deploy, 'policy_probe', lambda **k: original(**k) | dict(valid=False))
    if fault == 'uninstalled':
        # No intent: an installed mismatch is not tolerated by a supposedly matched release.
        frozen['intent'] = None
    if fault == 'unknown': monkeypatch.setattr(deploy, 'policy_probe', lambda **k: None)
    if fault == 'historical':
        deploy.policy_gate(frozen)
        local.command(deploy.POLICY_ACTIVATE, dict(identity=local.target['identity'], parameters=local.target['parameters'],
            expected_id=2, request_id='later-owner', reason='latest differs from receipt'))
    with pytest.raises((RuntimeError, AttributeError)):
        deploy.policy_gate(frozen)


def test_lost_activation_reply_retries_same_request_then_reads_latest(local_policy):
    local = local_policy()
    frozen = freeze()
    local.current = 'new-web'
    local.lose_reply = True
    current = deploy.policy_gate(frozen)
    assert current['activation']['id'] == 2 and local.count() == 2


def test_matching_request_fields_from_a_different_actor_are_not_our_activation(local_policy):
    local_policy()
    intent = freeze()['intent']
    assert not deploy._our_activation(intent | dict(activated_by='key:1'), intent)


@pytest.mark.parametrize('output', [None, {}, {'applicable': False}, {'installed': True}])
def test_missing_or_malformed_policy_blocks_release(monkeypatch, output):
    monkeypatch.setattr(deploy, 'policy_command', lambda *a, **k: output)
    with pytest.raises(RuntimeError):
        freeze()


def test_host_flock_serializes_releases(tmp_path, monkeypatch):
    (tmp_path / '.git').mkdir()
    monkeypatch.setattr(deploy, 'ROOT', tmp_path)
    with deploy.release_lock():
        with pytest.raises(RuntimeError, match='正在运行'):
            deploy.deploy('not-even-inspected', tmp_path / 'release')
    with deploy.release_lock(): pass


def test_policy_command_hides_child_secrets_and_timeout(monkeypatch):
    for result in (SimpleNamespace(returncode=1, stdout='', stderr='private-account-details'),
                   SimpleNamespace(returncode=0, stdout='bad-json', stderr='private-account-details')):
        monkeypatch.setattr(deploy.subprocess, 'run', lambda *a, **k: result)
        with pytest.raises(RuntimeError) as error:
            deploy.policy_command('script', {'parameters': 'private-account-details'})
        assert 'private-account-details' not in str(error.value)
    def timeout(*a, **k): raise subprocess.TimeoutExpired('safe', 40, stderr='private-account-details')
    monkeypatch.setattr(deploy.subprocess, 'run', timeout)
    with pytest.raises(RuntimeError) as error: deploy.policy_probe()
    assert 'private-account-details' not in str(error.value)


def test_real_expiry_and_account_scope_reject_without_altering_parameters(local_policy):
    now = datetime.now(db.SHANGHAI)
    params = risk_budget.policy() | dict(source='policy_file', account_scope='isolated-account', currency='CNY',
        effective_from=(now-timedelta(days=1)).isoformat(), effective_to=(now+timedelta(hours=1)).isoformat(),
        confirmed_at=(now-timedelta(hours=2)).isoformat(), confirmation_ref='isolated-owner-confirmation')
    local = local_policy(parameters=params)
    frozen = freeze()
    local.probe_time = (now+timedelta(hours=2)).isoformat()
    with pytest.raises(RuntimeError, match='参数'):
        freeze()
    local.current = 'new-web'
    with pytest.raises(RuntimeError, match='参数'):
        deploy.policy_gate(frozen)
    local.probe_time = None
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute("UPDATE account_source SET mode='ledger',watermark=?", (json.dumps({'account_scope':'other-account'}),))
        conn.commit()
    with pytest.raises(RuntimeError, match='账户'):
        deploy.policy_gate(frozen)
    assert local.count() == 1


def test_real_activation_insert_failure_does_not_move_pointer(local_policy):
    local = local_policy()
    frozen = freeze()
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute("CREATE TRIGGER reject_new_activation BEFORE INSERT ON policy_activations BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
    local.current = 'new-web'
    with pytest.raises(RuntimeError): deploy.policy_gate(frozen)
    assert local.count() == 1


def test_historical_success_receipt_is_not_latest(local_policy):
    local = local_policy()
    frozen = freeze()
    local.current = 'new-web'
    def intervening_choice():
        local.command(deploy.POLICY_ACTIVATE, dict(identity=local.target['identity'], parameters=local.target['parameters'],
            expected_id=2, request_id='different-choice', reason='must not be undone'))
    local.after_activate = intervening_choice
    with pytest.raises(RuntimeError, match='latest'):
        deploy.policy_gate(frozen)
    assert local.count() == 3
    # The exact idempotent receipt is still returned by registry but never accepted as latest.
    receipt = local.command(deploy.POLICY_ACTIVATE, frozen['intent'] | dict(parameters=frozen['parameters']))
    assert receipt['id'] == 2


def test_target_already_matches_pointer_repairs_installation_without_new_activation(local_policy):
    local = local_policy()
    local.current = 'new-web'  # Simulate an existing incorrectly installed release.
    assert deploy.policy_probe()['installed'] is False
    frozen = freeze('old-web')
    assert frozen['intent'] is None
    local.current = 'old-web'
    result = deploy.policy_gate(frozen)
    assert result['installed'] is True and local.count() == 1
