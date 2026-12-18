"""Release guards on captured runs in an isolated database; never stops services."""

from contextlib import closing, nullcontext
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from a_share_research import api_keys, backup, db, deploy, gate, service
from a_share_research.account import ledger
from support.backup import database_rows
from support.continuation import load
from support.policy import bind_empty_ledger, scoped_parameters


def test_idle_guard_on_captured_records(tmp_path):
    database = tmp_path / "app.db"
    conn = db.migrate_database(database)
    try:
        load(conn)
        deploy.idle(database)
        for status in ("queued", "running"):
            conn.execute("UPDATE runs SET status=? WHERE id=14", (status,))
            with pytest.raises(RuntimeError, match="尚未空闲"):
                deploy.idle(database)
        conn.execute("UPDATE runs SET status='done' WHERE id=14")
        # Historical judgment_scoring rows in scheduled_runs stay readable and do not block deploy.idle.
        key = conn.execute("INSERT INTO api_keys(name,token_hash,created_at) VALUES('fixture','fixture','now')").lastrowid
        conn.execute("INSERT INTO scheduled_runs(principal_key_id,job,slot,status,created_at) "
                     "VALUES(?,'judgment_scoring','fixture','running','now')", (key,))
        deploy.idle(database)
        conn.execute("UPDATE scheduled_runs SET status='acked'")
        deploy.idle(database)
    finally:
        conn.close()


def test_prune_backups_keeps_the_newest_three_bundles(tmp_path):
    names = [f"backup-pre-{code}-20261031-0{i}0000.bundle" for i, code in enumerate(("aaa", "bbb", "ccc", "ddd", "eee"))]
    for i, name in enumerate(names):
        (tmp_path / name).mkdir()
        (tmp_path / name / "app.db").write_bytes(b"")
        os.utime(tmp_path / name, (1_000 + i, 1_000 + i))
    (tmp_path / "app.db").write_bytes(b"")
    (tmp_path / "app.db-wal").write_bytes(b"")
    assert deploy.prune_backups(tmp_path) == [names[1], names[0]]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(["app.db", "app.db-wal", *names[2:]])
    assert deploy.prune_backups(tmp_path) == []


IMAGES = json.loads((Path(__file__).parent / "data" / "deploy-images-20261108.json").read_text())


def _tags(images, image):
    return set(images[image]["tags"])


def test_prune_images_keeps_current_and_two_rollback_levels_on_the_captured_host():
    images, current = IMAGES["images"], IMAGES["current"]
    previous = next(i for i, info in images.items() if "rollback-5b0b950" in info["tags"])
    older = next(i for i, info in images.items() if "rollback-c34b854" in info["tags"])
    removed = set(deploy.images_to_prune(images, current))
    kept = {current, previous, older}
    assert not removed & set().union(*(_tags(images, i) for i in kept))
    assert removed == set().union(*(_tags(images, i) for i in images if i not in kept))
    # Current 5b0b950, level 1 c34b854, level 2 8f0e70f; 09c3124 and everything older goes.
    assert {"latest", "5b0b950", "rollback-5b0b950", "c34b854", "rollback-c34b854", "8f0e70f"}.isdisjoint(removed)
    assert {"rollback-8f0e70f", "09c3124", "rollback-daa7244", "daa7244"} <= removed


def test_prune_images_never_selects_an_unreleased_build_or_a_dangling_layer():
    images = {**IMAGES["images"],
              # Marked variant: a later build not yet released, and an untagged leftover.
              "sha256:" + "a" * 64: {"created": "2026-11-08T15:00:00.123456789+08:00", "tags": ["feedbee"]},
              "sha256:" + "b" * 64: {"created": "2026-10-01T10:00:00+08:00", "tags": ["<none>"]}}
    removed = deploy.images_to_prune(images, IMAGES["current"])
    assert "feedbee" not in removed and "<none>" not in removed
    # With fewer rollback targets than requested, only those are kept and nothing newer is lost.
    only = {i: info for i, info in IMAGES["images"].items()
            if i == IMAGES["current"] or "rollback-5b0b950" in info["tags"]}
    assert deploy.images_to_prune(only, IMAGES["current"]) == []


def test_closed_batch_is_idle_even_with_old_step(tmp_path):
    captured = json.loads((Path(__file__).parent / 'data/hypotheses_v3.json').read_text())['batch']
    database = tmp_path / 'closed.db'
    conn = db.migrate_database(database)
    try:
        # Lifecycle-only variant of a captured batch; closed never resumes its saved step.
        conn.execute('INSERT INTO batches(status,created_at,rule,entry,marks,step) VALUES (?,?,?,?,?,?)',
                     ('closed', db.now(), json.dumps(captured['rule']),
                      json.dumps(captured['entry']), json.dumps(captured['marks']), 'old-step'))
        deploy.idle(database)
        conn.execute("UPDATE batches SET status='tracking'")
        with pytest.raises(RuntimeError, match='尚未空闲'):
            deploy.idle(database)
        conn.execute('UPDATE batches SET step=NULL')
        deploy.idle(database)
    finally:
        conn.close()


@pytest.mark.parametrize('status, step, passes_when_entry_unchanged', [
    ('queued', None, False), ('screening', 'screen', False), ('frozen', 'entry', False), ('frozen', None, True)])
def test_batch_blocks_release_from_acceptance_until_entry(tmp_path, status, step, passes_when_entry_unchanged):
    database = tmp_path / 'app.db'
    conn = db.migrate_database(database)
    try:
        ident = service.create_batch(conn, 'release-guard')
        conn.execute('UPDATE batches SET status=?, step=? WHERE id=?', (status, step, ident))
        with pytest.raises(RuntimeError, match='尚未空闲'):
            deploy.idle(database)
        # Only a frozen batch merely awaiting its entry may wait out a release that leaves entry code alone.
        if passes_when_entry_unchanged:
            deploy.idle(database, hold_frozen=False)
        else:
            with pytest.raises(RuntimeError, match='尚未空闲'):
                deploy.idle(database, hold_frozen=False)
    finally:
        conn.close()


def test_entry_code_change_is_read_from_git_and_fails_closed():
    # e5d2a90..c066aae: model override and web pages only; 02530fe edits screening.py.
    assert deploy.entry_code_changed('e5d2a901a8a44deb4bae4e2d4b78e86fb1d102cf', 'c066aae') is False
    assert deploy.entry_code_changed('02530fe^', '02530fe') is True
    # db455cb only rewrites docs, including a_share_research/core/PROVIDERS.md.
    assert deploy.entry_code_changed('db455cb^', 'db455cb') is False
    assert deploy.entry_code_changed(None, 'c066aae') is True
    assert deploy.entry_code_changed('0' * 40, 'c066aae') is True


@pytest.mark.parametrize(('module', 'expected'), [('MIGRATIONS = range(31)', 31), ('SCHEMA_VERSION = 32', 32)])
def test_image_schema_version_runs_probe_against_target_db(tmp_path, monkeypatch, module, expected):
    package = tmp_path / 'a_share_research'
    package.mkdir()
    (package / '__init__.py').touch()
    (package / 'db.py').write_text(module)

    def run(*args):
        assert args[:-1] == ('docker', 'run', '--rm', '--network', 'none', 'target-image', 'python', '-c')
        return subprocess.check_output([sys.executable, '-c', args[-1]], cwd=tmp_path, text=True)

    monkeypatch.setattr(deploy, 'run', run)
    assert deploy.image_schema_version('target-image') == expected


@pytest.mark.parametrize('port', [8620, 8621])
def test_ready_retries_until_the_endpoint_confirms_its_current_schema(monkeypatch, port):
    import io
    from urllib.error import HTTPError

    ready = dict(status='ready', schema_version=db.SCHEMA_VERSION, database_ready=True)
    replies = iter([HTTPError('', 503, 'starting', {}, None), ready | {'status': 'not-ready'},
                    ready | {'schema_version': db.SCHEMA_VERSION - 1}, ready | {'database_ready': False}, ready])

    class Opener:
        def open(self, url, timeout):
            assert url == f'http://127.0.0.1:{port}/ready'
            reply = next(replies)
            if isinstance(reply, HTTPError):
                raise reply
            return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(deploy, 'build_opener', lambda *_: Opener())
    monkeypatch.setattr(deploy.time, 'sleep', lambda _: None)
    assert deploy.wait_ready(port) == ready
    assert list(replies) == []


def test_release_backup_is_one_verified_evidence_bundle(backup_source,tmp_path):
    source = backup_source
    target=tmp_path/'backup-pre-structural-20261111-000000.bundle'
    result=deploy.create_release_backup(source[0]/'app.db',target)
    assert result['bundle']==str(target) and result['account_evidence']==1
    assert sorted(p.name for p in tmp_path.iterdir())==sorted([target.name,'source'])
    assert database_rows(target/'app.db')==database_rows(source[0]/'app.db')
    assert backup.verify(target)['ok']


def _worker(data=Path('/srv/data'), **environment):
    return {'environment': {'PI_AGENT_DIR': '/home/owner/.pi/agent', 'PI_RUNTIME': '', 'TUSHARE_TOKEN': 'secret',
                            'OPENAI_API_KEY': 'key', **environment},
            'volumes': [{'type': 'bind', 'source': str(data), 'target': '/data'},
                        {'type': 'bind', 'source': '/srv/pi', 'target': '/home/owner/.pi'},
                        {'type': 'bind', 'source': '/srv/runtimes', 'target': '/opt/pi'}]}


def test_model_preflight_mounts_the_target_workers_pi_read_only_and_passes_values_by_name(tmp_path):
    args, env = deploy.model_preflight_command(
        _worker(tmp_path, PI_EXTENSION='/home/owner/.pi/agent/npm/provider.ts', PI_RUNTIME='/opt/pi/1.8.0'), tmp_path, 'new-web')
    assert args == ['docker', 'run', '--rm', '--network', 'none', '--user', '1000:1000', '-v', f'{tmp_path}:/data:ro',
                    '-v', '/srv/pi:/home/owner/.pi:ro', '-v', '/srv/runtimes:/opt/pi:ro',
                    '-e', 'OPENAI_API_KEY', '-e', 'PI_AGENT_DIR', '-e', 'PI_EXTENSION', '-e', 'PI_RUNTIME',
                    'new-web', 'python', '-c', deploy.MODEL_PREFLIGHT]
    assert env == {'PI_AGENT_DIR': '/home/owner/.pi/agent', 'PI_RUNTIME': '/opt/pi/1.8.0', 'OPENAI_API_KEY': 'key',
                   'PI_EXTENSION': '/home/owner/.pi/agent/npm/provider.ts'}
    assert not any('key' == arg or 'secret' in arg for arg in args)
    # An empty PI_RUNTIME follows current-version inside the agent directory's mount.
    args, _ = deploy.model_preflight_command(_worker(tmp_path), tmp_path, 'new-web')
    assert [a for a in args if a.endswith(':ro')] == [f'{tmp_path}:/data:ro', '/srv/pi:/home/owner/.pi:ro']


@pytest.mark.parametrize('environment, error', [
    (dict(PI_AGENT_DIR=''), 'PI_AGENT_DIR'),
    (dict(PI_AGENT_DIR='/root/.pi/agent'), '/root/.pi/agent'),
    (dict(PI_EXTENSION='/elsewhere/provider.ts'), '/elsewhere/provider.ts'),
    # A sibling path sharing the mount's prefix is not inside it.
    (dict(PI_RUNTIME='/home/owner/.pi-old/1.7.0'), '/home/owner/.pi-old'),
    # The worker would read models.json from another data directory than the one this release migrates.
    (dict(data=Path('/srv/other-data')), '/data 挂载')])
def test_model_preflight_refuses_pi_paths_outside_the_workers_binds(tmp_path, environment, error):
    with pytest.raises(RuntimeError, match=error):
        deploy.model_preflight_command(_worker(**{'data': tmp_path} | environment), tmp_path, 'new-web')


def _local_pi():
    import subprocess
    locate = subprocess.run(['node', '--input-type=module', '-e',
                             "import { loadPi } from './agent-runner/runtime.ts'; console.log((await loadPi()).base);"],
                            cwd=deploy.ROOT, capture_output=True, text=True, timeout=30)
    if locate.returncode != 0 and 'ENOENT' in locate.stderr:
        pytest.skip('local pi runtime unavailable in this environment')
    assert locate.returncode == 0, locate.stderr
    return locate.stdout.strip()


def test_model_preflight_script_checks_the_effective_profile_without_writing_the_host_pi(tmp_path):
    import subprocess
    import sys
    from a_share_research import model_profile
    base = _local_pi()
    data, source = tmp_path / 'data', tmp_path / 'pi-agent'
    data.mkdir()
    source.mkdir()
    model = model_profile.PROFILE.roles['author'].model_dump() | {'provider': 'openai', 'model': 'gpt-4o'}
    (data / 'models.json').write_text(json.dumps(dict.fromkeys(model_profile.PROFILE.roles, model)))
    (source / 'auth.json').write_text('{}')
    source.chmod(0o500)  # Stands in for the read-only host mount: a lock or write here fails the check.
    try:
        def preflight(**environment):
            result = subprocess.run([sys.executable, '-c', deploy.MODEL_PREFLIGHT], cwd=deploy.ROOT, capture_output=True,
                                    text=True, timeout=60, env={'PATH': os.environ['PATH'], 'HOME': str(tmp_path),
                                    'DATA_DIR': str(data), 'PI_AGENT_DIR': str(source), 'PI_RUNTIME': base, **environment})
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        ok = preflight(OPENAI_API_KEY='offline-test')
        active = model_profile.load_active(override=data / 'models.json')
        assert ok['ok'] is True and ok['override_active'] is True and ok['profile_sha256'] == active.sha256
        assert ok['pi_version'] and ok['roles']['author']['model'] == 'gpt-4o'
        missing = preflight()
        assert missing['ok'] is False and missing['exit_code'] == 2
        assert 'No configured credentials for author (openai/gpt-4o)' in missing['error']
        assert sorted(p.name for p in source.iterdir()) == ['auth.json']
    finally:
        source.chmod(0o700)


@pytest.fixture
def local_policy(tmp_path, monkeypatch):
    def setup(state=None, *, parameters=None):
        data = state.data if state else tmp_path / 'data'
        data.mkdir(exist_ok=True)
        database = data / 'app.db'
        params = parameters or scoped_parameters()
        with closing(db.migrate_database(database)) as conn:
            from a_share_research.policy import registry

            principal = api_keys.authenticate(conn, api_keys.create(conn, 'local-policy'))
            bind_empty_ledger(conn, principal, data)
            manifest = registry.register(conn, params)
            activation = registry.activate(
                conn, manifest['identity'], expected_id=0,
                request_id='predecessor', reason='synthetic initial fixture',
            )

        def count():
            with closing(sqlite3.connect(database)) as conn:
                return conn.execute('SELECT COUNT(*) FROM policy_activations').fetchone()[0]

        summary = dict(
            activation_id=activation['id'],
            identity=manifest['identity'],
            schema_version=manifest['schema_version'],
            policy=manifest['policy'],
        )
        local = SimpleNamespace(
            current='old-web',
            database=database,
            manifest=manifest,
            activation=activation,
            summary=summary,
            count=count,
        )
        if not state:
            monkeypatch.setattr(deploy, 'describe', lambda service: dict(image=local.current, running=True))
        return local
    return setup


def test_verify_active_policy_requires_a_ready_baseline_and_v4_identity(local_policy, tmp_path):
    local = local_policy()
    verified = deploy.verify_active_policy(local.database)
    assert verified == local.summary
    assert verified['schema_version'] == 4 and local.count() == 1

    old_db = tmp_path / 'pre_cutover.db'
    with closing(sqlite3.connect(old_db)) as conn:
        conn.execute('PRAGMA user_version=31')
    before = old_db.read_bytes()
    with pytest.raises(RuntimeError, match='v32 基线'):
        deploy.verify_active_policy(old_db)
    assert old_db.read_bytes() == before

    # Partial table structure or missing database file fails closed.
    with pytest.raises(RuntimeError, match='数据库不存在'):
        deploy.verify_active_policy(tmp_path / 'missing.db')
    partial_db = tmp_path / 'partial.db'
    with closing(sqlite3.connect(partial_db)) as conn:
        conn.execute('CREATE TABLE policy_versions (identity TEXT PRIMARY KEY)')
        conn.commit()
    with pytest.raises(RuntimeError, match='schema'):
        deploy.verify_active_policy(partial_db)


def test_verify_active_policy_rejects_inactive_uninstalled_or_corrupt_records(local_policy):
    local = local_policy()

    # Tampered stored manifest fails closed.
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute('DROP TRIGGER policy_versions_no_update')
        broken = dict(local.manifest)
        broken['parameters'] = dict(local.manifest['parameters'], max_position_risk_pct=99.0)
        conn.execute('UPDATE policy_versions SET manifest=? WHERE identity=?',
                     (gate.canonical(broken), local.manifest['identity']))
        conn.commit()
    with pytest.raises(RuntimeError, match='不可发布|校验失败'):
        deploy.verify_active_policy(local.database)

    # Restore valid manifest, then point to unregistered legacy identity.
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute('UPDATE policy_versions SET manifest=? WHERE identity=?',
                     (gate.canonical(local.manifest), local.manifest['identity']))
        conn.execute('INSERT INTO policy_activations(policy,activated_at,activated_by,identity) VALUES (?,?,?,?)',
                     ('v0', db.now(), 'legacy', 'policy:unregistered'))
        conn.commit()
    with pytest.raises(RuntimeError, match='unregistered'):
        deploy.verify_active_policy(local.database)

    # Uninstalled schema_version=2 manifest fails closed.
    with closing(sqlite3.connect(local.database)) as conn:
        v2 = dict(schema_version=2, policy='v0', parameters=local.manifest['parameters'], identity='policy:v2')
        conn.execute('INSERT INTO policy_versions VALUES (?,?,?,?,?)',
                     ('policy:v2', 'v0', db.now(), 0, gate.canonical(v2)))
        conn.execute('INSERT INTO policy_activations(policy,activated_at,activated_by,identity,request_id,expected_id,reason) '
                     'VALUES (?,?,?,?,?,?,?)',
                     ('v0', db.now(), 'local:test', 'policy:v2', 'v2-ptr', 2, 'legacy schema'))
        conn.commit()
    with pytest.raises(RuntimeError, match='implementation_changed'):
        deploy.verify_active_policy(local.database)

    # Empty activations table fails closed.
    with closing(sqlite3.connect(local.database)) as conn:
        conn.execute('DROP TRIGGER policy_activations_no_delete')
        conn.execute('DELETE FROM policy_activations')
        conn.commit()
    with pytest.raises(RuntimeError, match='inactive'):
        deploy.verify_active_policy(local.database)


def test_real_expiry_and_account_scope_reject_without_altering_parameters(local_policy):
    now = datetime.now(db.SHANGHAI)
    params = scoped_parameters(
        source='policy_file', account_scope='real', currency='CNY',
        effective_from=(now - timedelta(days=1)).isoformat(),
        effective_to=(now + timedelta(hours=1)).isoformat(),
        confirmed_at=(now - timedelta(hours=2)).isoformat(),
        confirmation_ref='isolated-owner-confirmation',
    )
    local = local_policy(parameters=params)
    assert deploy.verify_active_policy(local.database, now=now) == local.summary

    with pytest.raises(RuntimeError, match='expired'):
        deploy.verify_active_policy(local.database, now=now + timedelta(hours=2))
    with pytest.raises(RuntimeError, match='not_effective'):
        deploy.verify_active_policy(local.database, now=now - timedelta(days=2))

    with closing(db.open(local.database)) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'test-ledger-scope'))
        bind_empty_ledger(conn, principal, local.database.parent, account_id='paper-book', account_scope='paper')
    with pytest.raises(RuntimeError, match='作用域'):
        deploy.verify_active_policy(local.database, now=now)
    with closing(db.open(local.database)) as conn:
        ledger.bind_account(conn, 'a', 'real')
    assert deploy.verify_active_policy(local.database, now=now) == local.summary
    assert local.count() == 1


def test_host_flock_serializes_releases(tmp_path, monkeypatch):
    (tmp_path / '.git').mkdir()
    monkeypatch.setattr(deploy, 'ROOT', tmp_path)
    with deploy.release_lock():
        with pytest.raises(RuntimeError, match='正在运行'):
            deploy.deploy('not-even-inspected', tmp_path / 'release')
    with deploy.release_lock():
        pass


@pytest.mark.parametrize('previous_version', [32, 33])
def test_pre_migration_release_steps_accept_the_previous_schema(local_policy, tmp_path, previous_version):
    """Releases run the new code's idle, policy and backup checks before migrating the live database."""
    local = local_policy()
    expected = deploy.verify_active_policy(local.database)
    with closing(sqlite3.connect(local.database)) as conn:
        retired_tables = (
            "CREATE TABLE prices ("
            " id INTEGER PRIMARY KEY,"
            " run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),"
            " code TEXT NOT NULL,"
            " name TEXT,"
            " as_of TEXT NOT NULL,"
            " expires TEXT NOT NULL,"
            " body TEXT NOT NULL,"
            " created_at TEXT NOT NULL,"
            " company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL"
            ");"
            "CREATE INDEX prices_by_code ON prices(code, id);"
            "CREATE INDEX prices_by_company_id ON prices(company_key, id);"
            "CREATE TABLE subscriptions ("
            " code TEXT PRIMARY KEY,"
            " origin TEXT NOT NULL DEFAULT 'external',"
            " added_at TEXT NOT NULL,"
            " last_close REAL,"
            " last_close_date TEXT,"
            " company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL"
            ");"
            "INSERT INTO runs(request_id,kind,code,status,created_at,intent,request)"
            " VALUES ('legacy-price','price','603606.SH','done','2026-11-13T15:00:00+08:00','price','{}');"
            "INSERT INTO prices(run_id,code,name,as_of,expires,body,created_at)"
            " VALUES (last_insert_rowid(),'603606.SH','东方电缆','2026-11-13','2026-11-20','{}','2026-11-13T15:00:00+08:00');"
            "INSERT INTO subscriptions(code,added_at) VALUES ('603606.SH','2026-11-13T15:00:00+08:00');"
        )
        v32_revert = (
            "DROP INDEX capital_decision_tasks_by_scope_day; DROP INDEX capital_recommendations_by_scope_day;"
            "ALTER TABLE capital_decision_tasks DROP COLUMN scope;"
            "ALTER TABLE capital_decision_tasks DROP COLUMN close_day;"
            "ALTER TABLE capital_decision_tasks DROP COLUMN ledger_version;"
            "ALTER TABLE capital_recommendations DROP COLUMN close_day;"
            "ALTER TABLE capital_recommendations DROP COLUMN ledger_version;"
        ) if previous_version == 32 else ""
        conn.executescript(retired_tables + v32_revert + f"PRAGMA user_version = {previous_version};")

    deploy.idle(local.database)
    assert deploy.verify_active_policy(local.database) == expected
    target = tmp_path / f'backup-pre-v{previous_version}.bundle'
    deploy.create_release_backup(local.database, target)
    with closing(db.migrate_database(local.database)) as conn:
        assert db.check_ready(conn) == db.SCHEMA_VERSION
        assert conn.execute("SELECT count(*) FROM runs WHERE kind='price'").fetchone()[0] == 1
    with closing(sqlite3.connect(target / 'app.db')) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == previous_version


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

        backup_fn = deploy.create_release_backup

        def create_backup(database, destination, **kwargs):
            state.events.append(('backup',))
            assert not any(state.running.values())
            if failure == 'backup':
                raise RuntimeError('backup failure')
            return backup_fn(database, destination, **kwargs)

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
    released = json.loads((state.evidence / 'release-state.json').read_text())
    assert released['status'] == 'succeeded'
    assert released['policy'] == released['actual_policy'] == state.policy.summary
    assert state.policy.count() == 1
    manifest = json.loads((state.evidence / 'manifest.json').read_text())
    assert Path(manifest['backup']).exists()
    assert json.loads((state.evidence / 'model-preflight.json').read_text())['pi_version'] == '1.8.0'

    state.events.clear()
    deploy.deploy('revision', state.evidence.parent / 'repeat')
    assert ('backup',) not in state.events and UP not in state.events
    assert state.policy.count() == 1
    assert state.expected_schemas == [db.SCHEMA_VERSION] * 4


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


@pytest.mark.parametrize('offline', [True, False])
def test_rollback_uses_restored_or_current_policy(operations, offline):
    state = operations()
    local = state.policy
    deploy.deploy('revision', state.evidence)
    if offline:
        state.running = dict.fromkeys(state.running, False)
        backup_path = json.loads((state.evidence / 'manifest.json').read_text())['backup']
        shutil.copyfile(Path(backup_path) / 'app.db', local.database)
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
