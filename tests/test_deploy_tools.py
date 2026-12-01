"""Exercise the release sequence on temporary SQLite files. Docker and Git calls stay local doubles."""
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from a_share_research import api_keys, db, deploy, service


TOOLS = 'a-share-research-tools'
CONTROL = ('docker', 'exec', TOOLS, 'python', '-m', 'a_share_research.tools.control')
UP = ('docker', 'compose', 'up', '-d', '--no-build', '--no-deps', *deploy.COMPOSE_SERVICES)


@pytest.fixture
def operations(tmp_path, monkeypatch):
    def setup(*, legacy=None, missing_fast=False, failure=None):
        data = tmp_path / 'data'
        data.mkdir(mode=0o700)
        db.migrate_database(data / 'app.db').close()
        containers = dict.fromkeys(deploy.COMPOSE_SERVICES, 'old-web')
        if missing_fast:
            del containers['worker-fast']
        if legacy is not None:
            containers.update(worker='old-worker', tools='old-worker')
            if not missing_fast:
                containers['worker-fast'] = 'old-worker'
        state = SimpleNamespace(data=data, evidence=tmp_path / 'release', events=[], containers=containers,
                                running=dict.fromkeys(containers, True), paused=False, latest='old-web',
                                hashes=dict.fromkeys(containers, 'original'))
        if legacy is not None:
            state.running['tools'] = legacy

        def run(*args, env=None):
            state.events.append(args)
            if args[:2] == ('docker', 'compose'):
                assert env['COMPOSE_REMOVE_ORPHANS'] == 'false'
            if args[:2] == ('git', 'rev-parse'):
                return 'previous' if args[-1] == 'previous^{commit}' else 'revision'
            if args[:2] == ('git', 'merge-base'):
                return args[2]
            if args[:2] == ('git', 'status'):
                return ''
            if args[:2] == ('docker', 'ps'):
                name = args[4].removeprefix('name=^/a-share-research-').removesuffix('$')
                return name if name in containers else ''
            if args[:3] == ('docker', 'inspect', '--format'):
                return str(data)
            if args[:2] == ('docker', 'inspect'):
                name = args[-1].removeprefix('a-share-research-')
                return json.dumps([{'State': {'Running': state.running[name]}, 'Image': containers[name],
                                    'Config': {'Labels': {'com.docker.compose.config-hash': state.hashes[name]}}}])
            if args[:3] == ('docker', 'image', 'inspect'):
                if args[3] == 'a-share-research-web:revision': return 'new-web'
                if args[3] == 'a-share-research-web:previous': return 'old-web'
                assert args[3:5] == ('--format', '{{.Created}}')
                return '2026-11-30T12:00:00+08:00'
            if args[:3] == ('docker', 'image', 'ls'):
                assert args[-1] == deploy.IMAGE_REPOSITORY
                return f'{state.latest} latest'
            if args[:4] == ('docker', 'compose', 'config', '--hash'):
                return f'{args[-1]} original'
            if args[:2] == ('docker', 'tag'):
                if args[3] == 'a-share-research-web:latest': state.latest = args[2]
                return ''
            if args[:len(CONTROL)] == CONTROL:
                assert state.running['tools']
                action = args[len(CONTROL)]
                if action == 'pause':
                    state.paused = True
                    if failure == 'pause_timeout':
                        raise subprocess.CalledProcessError(1, args)
                if action == 'resume':
                    if failure == 'backup' and state.events.count(args) == 1:
                        raise subprocess.CalledProcessError(1, args)
                    state.paused = False
                return json.dumps(dict(paused=state.paused, in_flight=int(failure == 'drain')))
            if args == ('docker', 'stop', '-t', '60', TOOLS):
                assert state.paused
                state.running['tools'] = False
                return ''
            if args == ('docker', 'start', TOOLS):
                state.running['tools'] = True
                return ''
            if args[:3] == ('docker', 'compose', 'stop'):
                for name in args[5:]:
                    state.running[name] = False
                if failure == 'stop':
                    raise KeyboardInterrupt('stop interrupted')
                return ''
            if args[:3] == ('docker', 'compose', 'start'):
                for name in args[3:]:
                    state.running[name] = True
                return ''
            if args[:4] == ('docker', 'run', '--rm', '--network'):
                if failure == 'env':
                    raise subprocess.CalledProcessError(1, args)
                return ''
            if args[:2] == ('docker', 'run'):
                assert args[:12] == ('docker', 'run', '--rm', '--user', '1000:1000', '-v', f'{data}:/data',
                                     '-e', 'DATA_DIR=/data', state.latest, 'python', '-m')
                assert not any(state.running.values())
                if failure == 'migration':
                    raise RuntimeError('migration failure')
                return subprocess.check_output([sys.executable, '-m', *args[12:]], text=True,
                                               env=os.environ | {'DATA_DIR': str(data)})
            if args == UP:
                for name in deploy.COMPOSE_SERVICES:
                    containers[name] = 'old-worker' if failure == 'fast_image' and name == 'worker-fast' else state.latest
                    state.running[name] = not (failure == 'slow_stopped' and name == 'worker')
                    state.hashes[name] = 'original'
                return ''
            if args[:3] == ('docker', 'exec', 'a-share-research-worker'):
                if failure == 'preflight': raise subprocess.CalledProcessError(1, args)
                return '{"ready":true}'
            raise AssertionError(f'unexpected command: {args}')

        backup = deploy.create_release_backup

        def create_backup(database, destination):
            state.events.append(('backup',))
            assert not any(state.running.values())
            if failure == 'backup':
                raise RuntimeError('backup failure')
            return backup(database, destination)

        def ready(port):
            state.events.append(('ready', port))
            return dict(status='ready', schema_version=len(db.MIGRATIONS), database_ready=True)

        monkeypatch.setattr(deploy, 'release_lock', nullcontext)
        monkeypatch.setattr(deploy, 'run', run)
        monkeypatch.setattr(deploy, 'wait_ready', ready)
        monkeypatch.setattr(deploy, 'create_release_backup', create_backup)
        monkeypatch.setattr(deploy, 'policy_probe', lambda **_: {'applicable': False})
        return state
    return setup


def release(state, **kwargs):
    deploy.deploy('revision', state.evidence, policy_not_applicable=True, **kwargs)


def test_first_release_retains_legacy_tools_and_strips_only_its_web_bearer(operations, caplog):
    state = operations(legacy=True)
    database = state.data / 'app.db'
    with closing(db.open(database)) as conn:
        # Represent the actual pre-S4 PAT shape while keeping current creation rules in force.
        key = conn.execute('INSERT INTO api_keys(name,token_hash,created_at,role) VALUES (?,?,?,?) RETURNING id',
                           (api_keys.WEB_PROXY_NAME, hashlib.sha256(b'old-test-pat').hexdigest(),
                            db.now(), 'assistant')).fetchone()[0]
        other = api_keys.create(conn, 'unrelated-test-pat')

    with caplog.at_level(logging.INFO, logger=deploy.__name__):
        release(state, allow_config=True)
    steps = [*state.events]
    ordered = [CONTROL + ('pause', '--timeout', '30'), ('docker', 'stop', '-t', '60', TOOLS),
               ('docker', 'compose', 'stop', '-t', '65', 'web'),
               ('docker', 'compose', 'stop', '-t', '30', 'worker', 'worker-fast'), ('backup',),
               ('docker', 'tag', 'old-web', 'a-share-research-web:rollback-revision'),
               ('docker', 'tag', 'old-worker', 'a-share-research-worker:rollback-revision'),
               ('docker', 'tag', 'new-web', 'a-share-research-web:latest')]
    env_check, migration, strip = [args for args in steps if args[:2] == ('docker', 'run')]
    assert env_check == ('docker', 'run', '--rm', '--network', 'none', '--env-file', '.env', 'new-web',
                         'python', '-c', 'from a_share_research.web import Settings; Settings.from_env()')
    assert migration[-2:] == ('a_share_research.db', 'migrate')
    assert strip[-3:] == ('a_share_research.api_keys', 'web-proxy', 'strip-token')
    ordered = [env_check, *ordered, migration, strip, UP, ('ready', 8620), ('ready', 8621)]
    assert [steps.index(s) for s in ordered] == sorted(steps.index(s) for s in ordered)
    assert not state.running['tools'] and state.containers['tools'] == 'old-worker'
    assert all(state.containers[s] == 'new-web' and state.running[s] for s in deploy.COMPOSE_SERVICES)
    assert '可手动 docker rm a-share-research-tools' in caplog.text
    receipts = json.loads((state.evidence / 'web-ready.json').read_text())
    assert set(receipts) == {'8620', '8621'} and all(r['database_ready'] for r in receipts.values())
    assert json.loads((state.evidence / 'release-state.json').read_text())['status'] == 'succeeded'
    manifest = json.loads((state.evidence / 'manifest.json').read_text())
    with closing(sqlite3.connect(Path(manifest['backup']))) as before, closing(db.open(database)) as after:
        assert api_keys.authenticate(before, 'old-test-pat').key_id == key
        assert api_keys.authenticate(after, 'old-test-pat') is None
        assert api_keys.web_proxy_principal(after).key_id == key
        assert api_keys.authenticate(after, other)
        assert before.execute('PRAGMA user_version').fetchone()[0] == after.execute('PRAGMA user_version').fetchone()[0]


@pytest.mark.parametrize('legacy', [None, False])
def test_normal_release_does_not_start_or_drain_a_retained_container(operations, legacy):
    state = operations(legacy=legacy)
    release(state)
    assert not any(args[:len(CONTROL)] == CONTROL for args in state.events)
    if legacy is None:
        assert ('docker', 'tag', 'old-web', 'a-share-research-worker:rollback-revision') not in state.events
    else:
        assert not state.running['tools']
    assert ('docker', 'start', TOOLS) not in state.events


@pytest.mark.parametrize('change', ['legacy', 'service', 'hash'])
def test_config_changes_need_explicit_flag_before_switch(operations, change):
    state = operations(legacy=True if change == 'legacy' else None, missing_fast=change == 'service')
    if change == 'hash':
        state.hashes['worker-fast'] = 'changed'
    with pytest.raises(RuntimeError, match='--allow-config'):
        release(state)
    assert not any(e[:3] == ('docker', 'compose', 'stop') for e in state.events)
    release(state, allow_config=True)
    assert UP in state.events


@pytest.mark.parametrize('failure,error', [('stop', KeyboardInterrupt), ('backup', RuntimeError)])
def test_interrupted_stop_or_backup_restores_running_containers(operations, failure, error):
    state = operations(legacy=True, failure=failure, missing_fast=True)
    with pytest.raises(error):
        release(state, allow_config=True)
    assert ('docker', 'compose', 'start', 'web', 'worker') in state.events
    assert state.events.index(('docker', 'start', TOOLS)) < state.events.index(CONTROL + ('resume', '--timeout', '30'))
    assert all(state.running.values()) and not state.paused
    assert not any(e[:2] == ('docker', 'tag') for e in state.events)


@pytest.mark.parametrize('failure', ['prepaused', 'drain', 'pause_timeout', 'previous_image', 'env'])
def test_first_release_requires_legacy_drain_before_stopping(operations, failure):
    state = operations(legacy=True, failure=failure)
    state.paused = failure == 'prepaused'
    if failure == 'previous_image': state.containers['tools'] = 'other'
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        release(state, allow_config=True)
    assert all(state.running.values())
    assert ('backup',) not in state.events
    assert not any(e[:2] == ('docker', 'stop') for e in state.events)
    if failure in ('drain', 'pause_timeout'):
        assert not state.paused
        assert CONTROL + ('resume', '--timeout', '30') in state.events
    else:
        assert CONTROL + ('resume', '--timeout', '30') not in state.events
        assert ('docker', 'start', TOOLS) not in state.events


@pytest.mark.parametrize('failure', ['migration', 'fast_image', 'slow_stopped'])
def test_wrong_schema_or_worker_does_not_pass_release_gates(operations, failure):
    state = operations(legacy=True, failure=failure)
    with pytest.raises(RuntimeError):
        release(state, allow_config=True)
    assert not any(state.running.values())
    assert (UP not in state.events) == (failure == 'migration')
    assert json.loads((state.evidence / 'release-state.json').read_text())['status'] != 'succeeded'
    assert not (state.evidence / 'policy-gate.json').exists()


def test_offline_preflight_failure_records_model_ready_false(operations):
    state = operations(failure='preflight')
    release(state)
    assert json.loads((state.evidence / 'worker-preflight.json').read_text()) == {'ready': False, 'returncode': 1}
    assert json.loads((state.evidence / 'release-state.json').read_text())['model_ready'] is False
    assert all(state.running.values())


@pytest.mark.parametrize('entry', ['mcp_before_drain', 'web_before_shutdown'])
def test_new_batch_in_shutdown_window_is_preserved(operations, monkeypatch, entry):
    state = operations(legacy=True)
    original = deploy.run
    month = datetime.now(db.SHANGHAI).strftime('%Y-%m')
    accepted = []
    def run(*args, **kwargs):
        when = CONTROL + ('pause', '--timeout', '30') if entry == 'mcp_before_drain' else ('docker', 'compose', 'stop', '-t', '65', 'web')
        if args == when:
            with closing(db.open(state.data / 'app.db')) as conn:
                accepted.append(service.monthly_batch(conn, month, submit=True)['batch']['id'])
        return original(*args, **kwargs)
    monkeypatch.setattr(deploy, 'run', run)
    with pytest.raises(RuntimeError, match='尚未空闲'):
        release(state, allow_config=True)
    assert all(state.running.values()) and not state.paused
    assert ('backup',) not in state.events
    with closing(db.open(state.data / 'app.db')) as conn:
        replay = service.monthly_batch(conn, month, submit=True)
        assert not replay['created'] and accepted == [replay['batch']['id']]


def test_plan_then_release_with_standing_authorization(operations, local_policy):
    state = operations()
    local = local_policy(state)
    deploy.deploy('revision', state.evidence.parent / 'plan', plan_policy=True)
    plan = json.loads((state.evidence.parent / 'plan' / 'policy-plan.json').read_text())
    assert plan['policy']['target_identity'] == local.target['identity'] and local.count() == 1
    assert ('backup',) not in state.events and UP not in state.events
    deploy.deploy('revision', state.evidence)
    actual = json.loads((state.evidence / 'release-state.json').read_text())['actual_policy']
    assert actual['activation']['activated_by'] == 'local:deploy' and actual['installed']
    assert local.count() == 2
    state.events.clear()
    deploy.deploy('revision', state.evidence.parent / 'repeat')
    assert ('backup',) not in state.events and UP not in state.events
    assert local.count() == 2


@pytest.mark.parametrize('offline', [True, False])
def test_rollback_uses_restored_or_current_policy(operations, local_policy, offline):
    state = operations()
    local = local_policy(state)
    deploy.deploy('revision', state.evidence, approval_path=local.approve())
    if offline:
        state.running = dict.fromkeys(state.running, False)
        backup = json.loads((state.evidence / 'manifest.json').read_text())['backup']
        shutil.copyfile(backup, local.database)
        with pytest.raises(RuntimeError, match='wal'):
            db.open(local.database)
    rollback = state.evidence.parent / 'rollback'
    deploy.deploy('previous', rollback)
    assert all(state.running.values()) and set(state.containers.values()) == {'old-web'}
    assert local.count() == (1 if offline else 3)
    assert json.loads((rollback / 'policy-gate.json').read_text())['installed']


def test_post_switch_activation_failure_stops_new_containers(operations, local_policy):
    state = operations(legacy=True)
    local = local_policy(state)
    local.failed_writes = True
    with pytest.raises(RuntimeError, match='activation failure'):
        deploy.deploy('revision', state.evidence, allow_config=True)
    assert local.count() == 1 and not any(state.running.values())
    assert not (state.evidence / 'policy-gate.json').exists()
