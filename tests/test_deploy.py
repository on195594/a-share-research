"""Release guards on captured runs in an isolated database; never stops services."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from a_share_research import backup, db, deploy, service
from support.backup import database_rows
from support.continuation import load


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


def test_prune_backups_keeps_the_newest_three_with_their_sidecars(tmp_path):
    names = [f"backup-pre-{code}-20261031-0{i}0000.db" for i, code in enumerate(("aaa", "bbb", "ccc", "ddd", "eee"))]
    for i, name in enumerate(names):
        for suffix in ("", "-shm", "-wal"):
            path = tmp_path / (name + suffix)
            path.write_bytes(b"")
            os.utime(path, (1_000 + i, 1_000 + i))
    (tmp_path / "app.db").write_bytes(b"")
    (tmp_path / "app.db-wal").write_bytes(b"")
    assert deploy.prune_backups(tmp_path) == [names[1], names[0]]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["app.db", "app.db-wal"] + [n + s for n in names[2:] for s in ("", "-shm", "-wal")])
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


def test_release_backup_keeps_legacy_db_entry_and_verified_evidence_bundle(backup_source,tmp_path):
    source = backup_source
    target=tmp_path/'backup-pre-structural-20261111-000000.db'
    result=deploy.create_release_backup(source[0]/'app.db',target)
    bundle=target.with_suffix('.bundle')
    assert result['bundle']==str(bundle) and result['account_evidence']==1
    assert target.read_bytes()==(bundle/'app.db').read_bytes()
    assert target.stat().st_ino!=(bundle/'app.db').stat().st_ino
    assert database_rows(target)==database_rows(source[0]/'app.db')
    assert backup.verify(bundle)['ok']


def test_release_pruning_removes_only_matched_complete_old_pairs(backup_source,tmp_path):
    source = backup_source
    targets=[]
    for index in range(4):
        target=tmp_path/f'backup-pre-structural-20261111-00000{index}.db'
        deploy.create_release_backup(source[0]/'app.db',target)
        os.utime(target,(1000+index,1000+index))
        targets.append(target)
    assert deploy.prune_backups(tmp_path)==[targets[0].name]
    assert not targets[0].exists() and not targets[0].with_suffix('.bundle').exists()
    assert all(t.exists() and t.with_suffix('.bundle').exists() for t in targets[1:])
    assert (source[0]/'app.db').exists()


def test_unmatched_or_incomplete_bundle_is_preserved_during_pruning(backup_source,tmp_path):
    source = backup_source
    target=tmp_path/'backup-pre-structural-20261111-000000.db'
    deploy.create_release_backup(source[0]/'app.db',target)
    bundle=target.with_suffix('.bundle')
    extra=bundle/'unrelated.txt'
    extra.write_text('Must not delete unrelated bytes even inside a matching-name directory')
    extra.chmod(0o600)
    assert deploy.prune_backups(tmp_path,keep=0)==[]
    assert extra.exists() and target.exists()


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
    (data / 'models.json').write_text(json.dumps({'author': model, 'reviewer': model}))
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


def test_deploy_prestop_staging_cleans_up_on_abort_without_touching_database(backup_source, tmp_path, monkeypatch):
    source_dir, conn, _, sha, _ = backup_source
    conn.execute("UPDATE runs SET status='done'")
    conn.commit()
    evidence_dir = tmp_path / 'evidence'
    before_bytes = (source_dir / 'app.db').read_bytes()
    commands = []

    def fake_run(*args):
        commands.append(args)
        if args[:2] == ('git', 'rev-parse'):
            return 'a' * 40
        if args[:2] == ('git', 'merge-base'):
            return 'a' * 40
        if args[:2] == ('git', 'status'):
            return ''
        if args[:2] == ('docker', 'image'):
            return 'sha256:' + 'b' * 64
        if args[:2] == ('docker', 'inspect') and '--format' in args:
            return str(source_dir)
        if args[:2] == ('docker', 'inspect'):
            return json.dumps([{'Image': 'sha256:' + 'c' * 64, 'State': {'Running': True},
                               'Config': {'Labels': {'com.docker.compose.config-hash': 'h'}, 'Env': ['GIT_COMMIT=' + 'a' * 40]}}])
        if args[:2] == ('docker', 'ps'):
            return 'cid'
        if args[:2] == ('docker', 'run') and 'Settings' in args[-1]:
            return ''
        return ''

    def fake_compose(*args):
        if args[:2] == ('config', '--hash'):
            return f'{args[2]} h'
        if args[:2] == ('stop', '-t') and 'web' in args:
            # Verify pre-stop staging happened while services were still running, then abort before backup.
            assert any(p.name.startswith('.backup-staging-') for p in source_dir.iterdir())
            raise RuntimeError('injected stop abort')
        return ''

    (tmp_path / '.git').mkdir()
    monkeypatch.setattr(deploy, 'ROOT', tmp_path)
    monkeypatch.setattr(deploy, 'run', fake_run)
    monkeypatch.setattr(deploy, 'compose', fake_compose)
    monkeypatch.setattr(deploy, 'verify_active_policy', lambda database: {'activation_id': 1, 'identity': 'ok'})
    monkeypatch.setattr(deploy, 'model_preflight', lambda img, d: {'ok': True, 'pi_version': '1.0', 'profile_sha256': '0' * 64})
    monkeypatch.setattr(deploy, 'entry_code_changed', lambda *a: False)

    with pytest.raises(RuntimeError, match='injected stop abort'):
        deploy.deploy('aaaaaaa', evidence_dir)

    assert not any(p.name.startswith('.backup-staging-') for p in source_dir.iterdir())
    assert (source_dir / 'app.db').read_bytes() == before_bytes
    assert (source_dir / 'account-evidence' / sha).is_file()
    state = json.loads((evidence_dir / 'release-state.json').read_text())
    assert state['status'] == 'aborted_restarted'
