"""Release sequence tests on temporary SQLite files; Docker and Git stay local doubles."""
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from a_share_research import db, deploy, service


UP = ('docker', 'compose', 'up', '-d', '--no-build', '--no-deps', *deploy.COMPOSE_SERVICES)
WORKER = {'environment': {'PI_AGENT_DIR': '/home/owner/.pi/agent', 'PI_RUNTIME': '', 'PI_EXTENSION': ''},
          'volumes': [{'type': 'bind', 'source': '/srv/data', 'target': '/data'},
                      {'type': 'bind', 'source': '/home/owner/.pi', 'target': '/home/owner/.pi'}]}


@pytest.fixture
def operations(tmp_path, monkeypatch, local_policy):
    def setup(*, missing_fast=False, failure=None, previous_schema=None):
        data = tmp_path / 'data'
        data.mkdir(mode=0o700)
        containers = dict.fromkeys(deploy.COMPOSE_SERVICES, 'old-web')
        if missing_fast:
            del containers['worker-fast']
        state = SimpleNamespace(data=data, evidence=tmp_path / 'release', events=[], expected_schemas=[], containers=containers,
                                running=dict.fromkeys(containers, True), latest='old-web',
                                hashes=dict.fromkeys(containers, 'original'), commit=None, entry_diff='')

        def run(*args):
            state.events.append(args)
            if args[:2] == ('git', 'rev-parse'):
                return 'previous' if args[-1] == 'previous^{commit}' else 'revision'
            if args[:2] == ('git', 'merge-base'):
                return args[2]
            if args[:2] == ('git', 'status'):
                return ''
            if args[:3] == ('git', 'diff', '--name-only'):
                assert args[3:6] == (state.commit, 'revision', '--')
                return state.entry_diff
            if args[:2] == ('docker', 'ps'):
                name = args[4].removeprefix('name=^/a-share-research-').removesuffix('$')
                return name if name in containers else ''
            if args[:3] == ('docker', 'inspect', '--format'):
                return str(data)
            if args[:2] == ('docker', 'inspect'):
                name = args[-1].removeprefix('a-share-research-')
                return json.dumps([{'State': {'Running': state.running[name]}, 'Image': containers[name],
                                    'Config': {'Labels': {'com.docker.compose.config-hash': state.hashes[name]},
                                               'Env': [f'GIT_COMMIT={state.commit}'] if state.commit else []}}])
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
            if args == ('docker', 'compose', 'config', '--format', 'json'):
                volumes = [{'type': 'bind', 'source': str(data), 'target': '/data'}, *WORKER['volumes'][1:]]
                return json.dumps({'services': {'worker': WORKER | {'volumes': volumes}}})
            if args[:2] == ('docker', 'tag'):
                if args[3] == 'a-share-research-web:latest': state.latest = args[2]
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
                if args[5] == 'old-web':
                    assert args[4:] == ('none', 'old-web', 'python', '-c',
                                        "from a_share_research import db; print(getattr(db, 'SCHEMA_VERSION', None) or len(db.MIGRATIONS))")
                    return str(previous_schema)
                if failure == 'env':
                    raise subprocess.CalledProcessError(1, args)
                return ''
            if args[:2] == ('docker', 'run'):
                assert args[:12] == ('docker', 'run', '--rm', '--user', '1000:1000', '-v', f'{data}:/data',
                                     '-e', 'DATA_DIR=/data', state.latest, 'python', '-m')
                assert not any(state.running.values())
                if failure == 'migration':
                    raise RuntimeError('migration failure')
                if failure == 'invalid_schema':
                    return '{"schema_version": true}'
                if state.latest == 'old-web' and previous_schema is not None:
                    return json.dumps({'database': '/data/app.db', 'schema_version': previous_schema})
                return subprocess.check_output([sys.executable, '-m', *args[12:]], text=True,
                                               env=os.environ | {'DATA_DIR': str(data)})
            if args == UP:
                for name in deploy.COMPOSE_SERVICES:
                    containers[name] = 'old-web' if failure == 'fast_image' and name == 'worker-fast' else state.latest
                    state.running[name] = not (failure == 'slow_stopped' and name == 'worker')
                    state.hashes[name] = 'original'
                return ''
            raise AssertionError(f'unexpected command: {args}')

        backup = deploy.create_release_backup

        def create_backup(database, destination, **kwargs):
            state.events.append(('backup',))
            assert not any(state.running.values())
            if failure == 'backup':
                raise RuntimeError('backup failure')
            return backup(database, destination, **kwargs)

        def ready(port, expected_schema=None):
            state.events.append(('ready', port))
            state.expected_schemas.append(expected_schema)
            schema = previous_schema if containers['web'] == 'old-web' and previous_schema is not None else db.SCHEMA_VERSION
            return dict(status='ready', schema_version=schema, database_ready=True)

        def preflight(args, env):
            state.events.append(('preflight', args[args.index('python') - 1]))
            return subprocess.CompletedProcess(args, 0, json.dumps(state.preflight), '')

        state.preflight = dict(ok=True, pi_version='1.8.0', profile_sha256='a' * 64, roles={})
        monkeypatch.setattr(deploy, 'release_lock', nullcontext)
        monkeypatch.setattr(deploy, 'preflight_process', preflight)
        monkeypatch.setattr(deploy, 'run', run)
        monkeypatch.setattr(deploy, 'wait_ready', ready)
        monkeypatch.setattr(deploy, 'create_release_backup', create_backup)
        state.policy = local_policy(state)
        return state
    return setup


def release(state, **kwargs):
    deploy.deploy('revision', state.evidence, **kwargs)


@pytest.mark.parametrize('reported_schema', [db.SCHEMA_VERSION, db.SCHEMA_VERSION - 1])
def test_wait_ready_requires_target_schema(monkeypatch, tmp_path, reported_schema):
    ready = dict(status='ready', database_ready=True, schema_version=reported_schema)
    (tmp_path / 'ready').write_text(json.dumps(ready))
    clock = iter([0, 31])
    monkeypatch.setattr(deploy, 'time', SimpleNamespace(monotonic=clock.__next__))
    handler = partial(SimpleHTTPRequestHandler, directory=tmp_path)
    with HTTPServer(('127.0.0.1', 0), handler) as server, ThreadPoolExecutor(1) as pool:
        server.timeout = 2
        request = pool.submit(server.handle_request)
        if reported_schema == db.SCHEMA_VERSION:
            assert deploy.wait_ready(server.server_port, expected_schema=db.SCHEMA_VERSION) == ready
        else:
            with pytest.raises(RuntimeError, match='schema 版本未就绪'):
                deploy.wait_ready(server.server_port, expected_schema=db.SCHEMA_VERSION)
        request.result()


def test_release_sequence_checks_env_stops_backs_up_migrates_and_verifies(operations):
    state = operations()
    release(state)
    steps = [*state.events]
    env_check, migration = [args for args in steps if args[:2] == ('docker', 'run')]
    assert env_check == ('docker', 'run', '--rm', '--network', 'none', '--env-file', '.env', 'new-web',
                         'python', '-c', 'from a_share_research.web import Settings; Settings.from_env()')
    assert migration[-2:] == ('a_share_research.db', 'migrate')
    ordered = [
        env_check,
        ('preflight', 'new-web'),
        ('docker', 'compose', 'stop', '-t', '65', 'web'),
        ('docker', 'compose', 'stop', '-t', '30', 'worker', 'worker-fast'),
        ('backup',),
        ('docker', 'tag', 'old-web', 'a-share-research-web:rollback-revision'),
        ('docker', 'tag', 'new-web', 'a-share-research-web:latest'),
        migration,
        UP,
        ('ready', 8620),
        ('ready', 8621),
    ]
    assert [steps.index(s) for s in ordered] == sorted(steps.index(s) for s in ordered)
    assert all(state.containers[s] == 'new-web' and state.running[s] for s in deploy.COMPOSE_SERVICES)
    receipts = json.loads((state.evidence / 'web-ready.json').read_text())
    assert set(receipts) == {'8620', '8621'} and all(r['database_ready'] for r in receipts.values())
    assert json.loads((state.evidence / 'release-state.json').read_text())['status'] == 'succeeded'
    manifest = json.loads((state.evidence / 'manifest.json').read_text())
    assert Path(manifest['backup']).exists()
    assert json.loads((state.evidence / 'model-preflight.json').read_text())['pi_version'] == '1.8.0'


@pytest.mark.parametrize('change', ['service', 'hash'])
def test_config_changes_need_explicit_flag_before_switch(operations, change):
    state = operations(missing_fast=change == 'service')
    if change == 'hash':
        state.hashes['worker-fast'] = 'changed'
    with pytest.raises(RuntimeError, match='--allow-config'):
        release(state)
    assert not any(e[:3] == ('docker', 'compose', 'stop') for e in state.events)
    release(state, allow_config=True)
    assert UP in state.events


@pytest.mark.parametrize('config, entry_diff, held', [
    (False, '', False), (False, 'a_share_research/screening.py', True), (True, '', True)])
def test_frozen_batch_passes_only_when_entry_code_and_config_are_unchanged(operations, config, entry_diff, held):
    state = operations()
    state.commit, state.entry_diff = 'running', entry_diff
    if config:  # e.g. the slow worker's --lane in compose.yaml
        state.hashes['worker'] = 'changed'
    with closing(db.open(state.data / 'app.db')) as conn:
        ident = service.create_batch(conn, 'release-guard')
        conn.execute("UPDATE batches SET status='frozen', step=NULL WHERE id=?", (ident,))
    if held:
        with pytest.raises(RuntimeError, match='尚未空闲'):
            release(state, allow_config=config)
        assert not any(e[:3] == ('docker', 'compose', 'stop') for e in state.events)
    else:
        release(state)
        assert json.loads((state.evidence / 'release-state.json').read_text())['frozen_batches_held'] is False


def test_allow_frozen_entry_releases_waiting_batch_but_still_blocks_active_entry(operations):
    state = operations()
    state.commit, state.entry_diff = 'running', 'a_share_research/screening.py'
    with closing(db.open(state.data / 'app.db')) as conn:
        ident = service.create_batch(conn, 'release-override')
        conn.execute("UPDATE batches SET status='frozen', step='entry' WHERE id=?", (ident,))
    with pytest.raises(RuntimeError, match='尚未空闲'):
        release(state, allow_frozen_entry=True)
    assert not any(e[:3] == ('docker', 'compose', 'stop') for e in state.events)

    with closing(db.open(state.data / 'app.db')) as conn:
        conn.execute("UPDATE batches SET step=NULL WHERE id=?", (ident,))
    release(state, allow_frozen_entry=True)
    released = json.loads((state.evidence / 'release-state.json').read_text())
    assert released['frozen_batches_held'] is False
    assert released['allow_frozen_entry'] is True
    assert UP in state.events


@pytest.mark.parametrize('failure,error', [('stop', KeyboardInterrupt), ('backup', RuntimeError)])
def test_interrupted_stop_or_backup_restores_running_containers(operations, failure, error):
    state = operations(failure=failure, missing_fast=True)
    with pytest.raises(error):
        release(state, allow_config=True)
    assert ('docker', 'compose', 'start', 'web', 'worker') in state.events
    assert all(state.running.values())
    assert not any(e[:2] == ('docker', 'tag') for e in state.events)
    assert json.loads((state.evidence / 'release-state.json').read_text())['status'] == 'aborted_restarted'


def test_env_precheck_failure_aborts_before_stopping_containers(operations):
    state = operations(failure='env')
    with pytest.raises(subprocess.CalledProcessError):
        release(state)
    assert all(state.running.values())
    assert ('backup',) not in state.events
    assert not any(e[:3] == ('docker', 'compose', 'stop') for e in state.events)


@pytest.mark.parametrize('reply, error', [
    (dict(ok=False, exit_code=2, error='Incompatible pi 1.9.0: FileModelsStore is neither exported nor in '
                                       'dist/core/models-store.js (ERR_MODULE_NOT_FOUND)'), 'FileModelsStore'),
    (dict(ok=False, exit_code=2, error='No configured credentials for author (openai-codex/gpt-6.2-sol)'), 'author'),
    (dict(ok=True), '输出无效')])
def test_model_preflight_failure_aborts_before_stopping_containers(operations, reply, error):
    state = operations()
    state.preflight = reply
    with pytest.raises(RuntimeError, match=error):
        release(state)
    assert all(state.running.values())
    assert ('backup',) not in state.events
    assert not any(e[:3] == ('docker', 'compose', 'stop') or e[:2] == ('docker', 'tag') for e in state.events)
    if reply['ok'] is False:
        assert json.loads((state.evidence / 'model-preflight.json').read_text())['error'] == reply['error']


@pytest.mark.parametrize('failure', ['migration', 'invalid_schema', 'fast_image', 'slow_stopped'])
def test_wrong_schema_or_worker_does_not_pass_release_gates(operations, failure):
    state = operations(failure=failure)
    with pytest.raises(RuntimeError, match='数据库迁移输出缺少有效 schema_version' if failure == 'invalid_schema' else None):
        release(state)
    assert not any(state.running.values())
    assert (UP not in state.events) == (failure in ('migration', 'invalid_schema'))
    assert json.loads((state.evidence / 'release-state.json').read_text())['status'] == 'failed_offline'
    assert not (state.evidence / 'policy-gate.json').exists()


def test_new_batch_in_shutdown_window_is_preserved(operations, monkeypatch, annual_clock):
    state = operations()
    original = deploy.run
    accepted = []

    def run(*args):
        if args == ('docker', 'compose', 'stop', '-t', '65', 'web'):
            with closing(db.open(state.data / 'app.db')) as conn:
                accepted.append(service.request_batch(conn, 'web-owner', 'during-shutdown'))
        return original(*args)

    monkeypatch.setattr(deploy, 'run', run)
    with pytest.raises(RuntimeError, match='尚未空闲'):
        release(state)
    assert all(state.running.values())
    assert ('backup',) not in state.events
    with closing(db.open(state.data / 'app.db')) as conn:
        assert accepted == [service.request_batch(conn, 'web-owner', 'during-shutdown')]


def test_release_verifies_active_policy_without_mutating_activations(operations):
    state = operations()
    local = state.policy
    deploy.deploy('revision', state.evidence)
    released = json.loads((state.evidence / 'release-state.json').read_text())
    assert released['status'] == 'succeeded'
    assert released['policy'] == released['actual_policy'] == local.summary
    assert local.count() == 1
    state.events.clear()
    deploy.deploy('revision', state.evidence.parent / 'repeat')
    assert ('backup',) not in state.events and UP not in state.events
    assert local.count() == 1
    assert state.expected_schemas == [db.SCHEMA_VERSION] * 4


@pytest.mark.parametrize('offline', [True, False])
def test_rollback_uses_restored_or_current_policy(operations, offline):
    state = operations()
    local = state.policy
    deploy.deploy('revision', state.evidence)
    if offline:
        state.running = dict.fromkeys(state.running, False)
        backup = json.loads((state.evidence / 'manifest.json').read_text())['backup']
        shutil.copyfile(backup, local.database)
        with pytest.raises(RuntimeError, match='wal'):
            db.open(local.database)
    rollback = state.evidence.parent / 'rollback'
    with pytest.raises(RuntimeError, match='--rollback'):
        deploy.deploy('previous', rollback)
    deploy.deploy('previous', rollback, rollback=True)
    assert all(state.running.values()) and set(state.containers.values()) == {'old-web'}
    assert local.count() == 1
    assert json.loads((rollback / 'release-state.json').read_text())['actual_policy'] == local.summary


def test_offline_rollback_and_repeat_verify_previous_image_schema(operations):
    # Both images use the v32 baseline. Crossing the cutover requires the original v31 data and release.
    state = operations(previous_schema=32)
    state.containers.update(dict.fromkeys(deploy.COMPOSE_SERVICES, 'new-web'))
    state.running = dict.fromkeys(deploy.COMPOSE_SERVICES, False)
    rollback = state.evidence.parent / 'rollback'
    deploy.deploy('previous', rollback, rollback=True)
    assert state.expected_schemas == [32, 32]
    assert all(state.running.values()) and set(state.containers.values()) == {'old-web'}
    # The previous image may predate the runner's check mode; it already ran on this host.
    assert not any(e[0] == 'preflight' for e in state.events)
    assert not (rollback / 'model-preflight.json').exists()
    assert json.loads((rollback / 'release-state.json').read_text())['status'] == 'succeeded'

    state.events.clear()
    state.expected_schemas.clear()
    deploy.deploy('previous', state.evidence.parent / 'repeat-rollback', rollback=True)
    assert state.expected_schemas == [32, 32]
    assert UP not in state.events and ('backup',) not in state.events


def test_post_switch_policy_drift_stops_new_containers(operations, monkeypatch):
    import sqlite3
    from a_share_research.policy import registry
    state = operations()
    local = state.policy
    original_ready = deploy.wait_ready
    mutated = False

    def drift_on_ready(port, expected_schema=None):
        nonlocal mutated
        res = original_ready(port, expected_schema=expected_schema)
        if not mutated:
            mutated = True
            with closing(sqlite3.connect(local.database, isolation_level=None)) as conn:
                registry.activate(conn, local.manifest['identity'], expected_id=local.activation['id'],
                                  request_id='concurrent-drift', reason='concurrent switch during release')
        return res

    monkeypatch.setattr(deploy, 'wait_ready', drift_on_ready)
    with pytest.raises(RuntimeError, match='发布期间生效政策发生改变'):
        deploy.deploy('revision', state.evidence)
    assert local.count() == 2 and not any(state.running.values())
    assert json.loads((state.evidence / 'release-state.json').read_text())['status'] == 'failed_offline'


def test_recover_offline_requires_config_and_rechecks_head(operations):
    state = operations()
    with pytest.raises(RuntimeError, match='--recover-offline'):
        release(state, recover_offline=True, allow_config=True)
    state.running = dict.fromkeys(state.running, False)
    with pytest.raises(RuntimeError, match='--allow-config'):
        release(state, recover_offline=True)
    with pytest.raises(RuntimeError, match='跨提交'):
        release(state, recover_offline=True, allow_config=True)
    state.commit = 'revision'
    state.containers.update(dict.fromkeys(deploy.COMPOSE_SERVICES, 'new-web'))
    release(state, recover_offline=True, allow_config=True)
    assert all(state.running.values()) and (state.evidence / 'model-preflight.json').exists()
    assert not any(e[:2] == ('docker', 'tag') and e[3] == 'a-share-research-web:rollback-revision' for e in state.events)
    assert ('docker', 'tag', 'new-web', 'a-share-research-web:latest') in state.events


def test_online_same_image_config_change_keeps_rollback_tag(operations):
    state = operations()
    state.containers.update(dict.fromkeys(deploy.COMPOSE_SERVICES, 'new-web'))
    state.hashes['worker-fast'] = 'changed'
    release(state, allow_config=True)
    assert all(state.running.values())
    assert not any(e[:2] == ('docker', 'tag') and e[3] == 'a-share-research-web:rollback-revision' for e in state.events)
    assert ('docker', 'tag', 'new-web', 'a-share-research-web:latest') in state.events


def test_after_cutover_requires_offline_head_and_older_image_schema(operations, monkeypatch):
    state = operations(previous_schema=31)
    with pytest.raises(RuntimeError, match='--after-cutover'):
        release(state, after_cutover=True)

    state.running = dict.fromkeys(state.running, False)
    with pytest.raises(RuntimeError, match='--after-cutover|--recover-offline'):
        release(state, recover_offline=True, allow_config=True, after_cutover=True)
    with pytest.raises(RuntimeError, match='--after-cutover'):
        deploy.deploy('previous', state.evidence.parent / 'rollback-cutover', rollback=True, after_cutover=True)

    with monkeypatch.context() as scoped:
        scoped.setattr(deploy, 'image_schema_version', lambda _image: db.SCHEMA_VERSION)
        with pytest.raises(RuntimeError, match='旧版 schema 容器'):
            release(state, after_cutover=True)

    release(state, after_cutover=True)
    steps = [*state.events]
    ordered = [
        ('backup',),
        ('docker', 'tag', 'old-web', 'a-share-research-web:rollback-revision'),
        ('docker', 'tag', 'new-web', 'a-share-research-web:latest'),
        UP,
        ('ready', 8620),
        ('ready', 8621),
    ]
    assert [steps.index(s) for s in ordered] == sorted(steps.index(s) for s in ordered)
    assert all(state.running[s] and state.containers[s] == 'new-web' for s in deploy.COMPOSE_SERVICES)
    assert (state.evidence / 'model-preflight.json').exists()
    released = json.loads((state.evidence / 'release-state.json').read_text())
    assert released['status'] == 'succeeded'
    assert released['actual_policy'] == state.policy.summary
