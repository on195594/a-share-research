"""Release a prebuilt local image for a commit on origin/main."""

import argparse
import fcntl
import stat
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

from a_share_research import backup as recovery, db, gate

ROOT = Path(__file__).resolve().parents[1]
IMAGE_REPOSITORY = "a-share-research-web"
COMPOSE_SERVICES = ("web", "worker", "worker-fast")
log = logging.getLogger(__name__)


def run(*args, env=None):
    return subprocess.check_output(args, cwd=ROOT, text=True, env=env).strip()


def idle(database: Path) -> None:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as conn:
        active = conn.execute("SELECT id FROM runs WHERE status IN ('queued','running')").fetchall()
        busy = conn.execute("SELECT id FROM batches WHERE status NOT IN ('failed','done','closed')"
                            " AND (status != 'tracking' OR step IS NOT NULL)").fetchall()
        scans = conn.execute("SELECT id FROM scans WHERE status IN ('queued','running')").fetchall()
        # The initial release checks the predecessor database before migration.
        capital = []
        if conn.execute("PRAGMA user_version").fetchone()[0] >= 28:
            capital = conn.execute("SELECT id FROM capital_decision_tasks WHERE status IN ('queued','running')").fetchall()
    if active or busy or scans or capital:
        raise RuntimeError(f"发布中止：研究任务 {active}、批次 {busy}、扫描 {scans} 或资金决定 {capital} 尚未空闲")


KEEP_BACKUPS = 3


def prune_backups(data: Path, keep: int = KEEP_BACKUPS) -> list[str]:
    """Keep the newest release backups (owner's standing rule, 10-31); never touches app.db."""
    backups = sorted(data.glob("backup-pre-*.db"), key=lambda path: path.stat().st_mtime, reverse=True)
    removed = []
    for old in backups[keep:]:
        bundle = old.with_suffix('.bundle')
        if bundle.exists() or bundle.is_symlink():
            try:
                checked = recovery.verify(bundle)
                if recovery._copy(old) != checked['manifest']['files']['app.db']:
                    raise recovery.BackupError('独立数据库与备份包不匹配')
            except (recovery.BackupError, OSError) as exc:
                log.warning('保留无法核对归属的发布备份 %s：%s',old,exc)
                continue
            shutil.rmtree(bundle)
        for path in (old, old.with_name(old.name + "-shm"), old.with_name(old.name + "-wal")):
            path.unlink(missing_ok=True)
        removed.append(old.name)
    return removed


def create_release_backup(database: Path, destination: Path) -> dict:
    """Keep the existing .db recovery entry alongside its verified raw-evidence bundle."""
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    manifest = recovery.create(database,destination.with_suffix('.bundle'))
    # A standalone copy preserves the documented .db entry and cannot mutate bundle bytes.
    if recovery._copy(destination.with_suffix('.bundle')/'app.db',destination) != manifest['files']['app.db']:
        raise recovery.BackupError('发布备份数据库复制不一致')
    recovery._sync_directory(destination.parent)
    return dict(bundle=str(destination.with_suffix('.bundle')),files=len(manifest['files']),
                pdfs=sum(name.startswith('pdf/') for name in manifest['files']),
                account_evidence=sum(name.startswith('account-evidence/') for name in manifest['files']))


KEEP_ROLLBACK_IMAGES = 2


def _created(value: str) -> datetime:
    """Docker's RFC 3339 creation time; nanoseconds are cut to what datetime holds."""
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value))


def images_to_prune(images: dict[str, dict], current: str, keep: int = KEEP_ROLLBACK_IMAGES) -> list[str]:
    """Tags of one repository's images older than the current image and its newest `keep` rollback targets.

    `images` maps image id to {"created", "tags"}. A rollback target is an image carrying a
    `rollback-*` tag. Images newer than the oldest kept one (built but not released) are never chosen.
    """
    created = {image: _created(info["created"]) for image, info in images.items()}
    rollbacks = sorted((image for image, info in images.items()
                        if image != current and any(tag.startswith("rollback-") for tag in info["tags"])),
                       key=created.__getitem__, reverse=True)[:keep]
    kept = {current, *rollbacks}
    cutoff = min(created[image] for image in kept)
    return sorted(tag for image, info in images.items() if image not in kept and created[image] < cutoff
                  for tag in info["tags"] if tag != "<none>")


def prune_images(current: dict[str, str], keep: int = KEEP_ROLLBACK_IMAGES) -> dict:
    """Untag old release images after a verified release (owner's standing rule, 11-08).

    Docker deletes an image once its last tag is gone and no container uses it. A tag Docker
    refuses to remove is reported, not retried: the release itself has already been verified.
    """
    removed, failed = [], {}
    try:
        images = {}
        for line in run("docker", "image", "ls", "--no-trunc", "--format", "{{.ID}} {{.Tag}}", IMAGE_REPOSITORY).splitlines():
            image, tag = line.split()
            images.setdefault(image, {"tags": []})["tags"].append(tag)
        for image in images:
            images[image]["created"] = run("docker", "image", "inspect", "--format", "{{.Created}}", image)
        tags = images_to_prune(images, current["web"], keep)
    except subprocess.CalledProcessError as exc:
        log.warning("镜像列表读取失败，本次不清理：%s", exc)
        return {"web": {"removed": [], "failed": {"list": str(exc)}}}
    for tag in tags:
        try:
            run("docker", "image", "rm", f"{IMAGE_REPOSITORY}:{tag}")
            removed.append(tag)
        except subprocess.CalledProcessError as exc:
            log.warning("%s:%s 未能删除：%s", IMAGE_REPOSITORY, tag, exc)
            failed[tag] = str(exc)
    return {"web": {"removed": removed, "failed": failed}}


# Injected, bounded stdin protocol uses only APIs already present in policy-capable
# images. It cannot import a new release helper from the host into an old image.
POLICY_PROBE = '''
import json, sqlite3, sys
from datetime import datetime
from a_share_research import db
p = json.load(sys.stdin)
if p['action'] == 'candidate':
    from a_share_research.policy import identity
    print(json.dumps(identity.build(p['parameters'])))
else:
    database = db.DATA.absolute() / 'app.db'
    conn = sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute('BEGIN')
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {'policy_activations', 'policy_versions'}
    if not required & tables:
        print(json.dumps(dict(applicable=False)))
    else:
        if not required <= tables: raise ValueError('incomplete policy schema')
        from a_share_research.policy import registry
        from a_share_research.policy.evaluation import validate_parameters
        state = registry._read_state(conn)
        manifest = state['manifest']
        if manifest is None:
            print(json.dumps(dict(applicable=False)))
            sys.exit(0)
        parameters = manifest['parameters']
        validate_parameters(parameters)
        now = datetime.fromisoformat(db.now())
        valid = parameters.get('source') != 'not_applied_account_scope_required'
        for key in ('effective_from', 'confirmed_at'):
            if key in parameters and datetime.fromisoformat(parameters[key]) > now: valid = False
        if parameters.get('effective_to') is not None and now > datetime.fromisoformat(parameters['effective_to']): valid = False
        source = conn.execute('SELECT mode,watermark FROM account_source WHERE id=1').fetchone()
        if source is None: valid = False
        elif source[0] == 'ledger':
            valid = valid and parameters.get('account_scope') == json.loads(source[1])['account_scope']
        elif source[0] != 'mirror': valid = False
        result = dict(applicable=True, activation=state['activation'], manifest=manifest,
                      identity=manifest['identity'], installed=state['installed'], valid=bool(valid))
        print(json.dumps(result))
'''

POLICY_ACTIVATE = '''
import json, sys
from a_share_research import db
from a_share_research.policy import registry
p = json.load(sys.stdin)
conn = db.open()
manifest = registry.register(conn, p.pop('parameters'))
if manifest['identity'] != p.pop('identity'): raise ValueError('unapproved identity')
print(json.dumps(registry.activate(conn, manifest['identity'], **p)))
'''


@contextmanager
def release_lock():
    """Serialize releases on this host."""
    with (ROOT / '.git' / 'ashare-deploy.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('已有发布正在运行') from None
        yield


def private_json(path):
    """Read approval, not shell code; credentials never enter argv or evidence."""
    path = Path(path).absolute()
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise RuntimeError('批准输入须为私有常规文件')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise RuntimeError('批准输入须为属主的 0600 常规文件')
        limit = 65536
        raw = stream.read(limit + 1)
    try:
        if len(raw) > limit: raise ValueError
        return gate.loads_strict(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise RuntimeError('批准输入无效') from None


def policy_command(script, payload, *, image=None, data=None):
    if image:
        mount = ['-v', f'{data}:/data'] if data else []
        args = ['docker', 'run', '--rm', '-i', '--network', 'none', *mount, '--entrypoint', 'python', image]
    else:
        args = ['docker', 'exec', '-i', 'a-share-research-worker', 'python']
    try:
        result = subprocess.run([*args, '-c', script], input=json.dumps(payload), text=True,
                                capture_output=True, timeout=40, cwd=ROOT)
        if result.returncode or len(result.stdout) > 2*1024*1024:
            raise ValueError
        value = json.loads(result.stdout)
        if not isinstance(value, dict): raise ValueError
        return value
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # Child stderr can contain credentials or database details; never include it.
        raise RuntimeError('镜像内政策操作失败、输出无效或超时；保持 fail-closed') from None


def policy_probe(*, image=None, data=None):
    value = policy_command(POLICY_PROBE, dict(action='probe'), image=image, data=data)
    if not isinstance(value, dict):
        raise RuntimeError('镜像内政策状态未知')
    if value.get('applicable') is False and set(value) == {'applicable'}:
        return value
    try:
        if (value['applicable'] is not True or type(value['installed']) is not bool
                or type(value['valid']) is not bool or not isinstance(value['manifest'], dict)
                or type(value['activation']['id']) is not int or value['activation']['id'] < 1
                or value['activation']['identity'] != value['identity']
                or value['manifest']['identity'] != value['identity']):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise RuntimeError('镜像内政策状态未知或不完整') from None
    return value


def save_evidence(directory, name, value):
    """Write release evidence atomically."""
    temporary = directory / (name + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, directory / name)
    recovery._sync_directory(directory)


def policy_summary(state):
    return {k: state.get(k) for k in ('applicable', 'activation', 'identity', 'installed', 'valid')}


def identity_diff(old, new):
    """Only hashes/paths and parameter equality; never approval credentials."""
    def changed(a, b):
        return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
    return dict(identity=[old['identity'], new['identity']],
                parameters_changed=old['parameters'] != new['parameters'],
                rules=[old.get('rules_hash'), new.get('rules_hash')],
                guides=changed(old['files']['guides'], new['files']['guides']))


def approval_for(approval, manifest, predecessor):
    try:
        allowed = {'identity', 'expected_id', 'request_id', 'reason'}
        if (set(approval) != allowed or approval['identity'] != manifest['identity']
                or type(approval['expected_id']) is not int or approval['expected_id'] != predecessor):
            raise ValueError
        from a_share_research.policy.registry import _text
        for key, limit in (('request_id', 128), ('reason', 1000)):
            _text(approval[key], key, limit)
        return dict(approval)
    except (KeyError, ValueError, TypeError):
        raise RuntimeError('缺少本次精确 identity/expected_id/request_id/reason 的明确批准') from None


def freeze_policy(images, *, approval, not_applicable, preview=False, standing=None, offline_data=None):
    """Bind the release to the observed activation and its unchanged parameters."""
    current = policy_probe(image=images['web'], data=offline_data) if offline_data else policy_probe()
    if current.get('applicable') is False:
        if not not_applicable or approval:
            raise RuntimeError('required 政策缺失；不得发布')
        # The explicit opt-out is only for a policy-free old research instance.
        return dict(required=False)
    if not current['valid']:
        raise RuntimeError('原政策参数无效、过期或不适用账户')
    old = current['manifest']
    candidate = policy_command(POLICY_PROBE, dict(action='candidate', parameters=old['parameters']), image=images['web'])
    from a_share_research.policy.identity import verify
    verify(candidate)
    if candidate['parameters'] != old['parameters']:
        raise RuntimeError('候选政策更改了原参数')
    intent = None
    if candidate['identity'] != current['identity'] and not preview:
        pred = current['activation']['id']
        if approval is None and standing is not None:
            approval = dict(identity=candidate['identity'], expected_id=pred, request_id=f'release-{standing}-after-{pred}',
                            reason=f'所有者常设授权：发布 {standing} 时激活新政策身份，原参数不变')
        intent = approval_for(approval, candidate, pred)
    return dict(required=True, predecessor=current['activation'], parameters=old['parameters'],
                target_identity=candidate['identity'], target_manifest=candidate,
                intent=intent,
                diff=identity_diff(old, candidate))


def policy_gate(frozen, *, save=lambda *_: None):
    """Verify the latest active policy even after a successful idempotent replay."""
    current = policy_probe()
    save('policy-observed.json', policy_summary(current) | dict(at=db.now()))
    if not frozen['required']:
        if current.get('applicable') is not False:
            raise RuntimeError('政策不适用声明与实际状态不符')
        save('policy-gate.json', policy_summary(current))
        return current
    if not current.get('applicable') or not current['valid'] or current['manifest']['parameters'] != frozen['parameters']:
        raise RuntimeError('政策门禁：状态未知、参数无效或账户不适用')
    predecessor = frozen['predecessor']
    intent = frozen['intent']
    expected = predecessor
    if intent is not None:
        if _our_activation(current['activation'], intent):
            expected = current['activation']
        else:
            if current['activation']['id'] != intent['expected_id']:
                raise RuntimeError('政策门禁 CAS 冲突；不改 expected_id')
            payload = intent | dict(parameters=frozen['parameters'])
            # A lost reply can follow a committed write. Retry the identical CAS.
            for attempt in range(2):
                try:
                    expected = policy_command(POLICY_ACTIVATE, payload)
                    break
                except RuntimeError:
                    if attempt:
                        raise
        if not isinstance(expected, dict) or not _our_activation(expected, intent):
            raise RuntimeError('激活回执与本次冻结批准不符')
        # Also reread if an earlier process committed and lost its reply.
        current = policy_probe()
    if (not current.get('applicable') or current['identity'] != frozen['target_identity'] or current['installed'] is not True or current['valid'] is not True
            or current['manifest']['parameters'] != frozen['parameters'] or current['activation'] != expected):
        raise RuntimeError('政策门禁未通过：latest activation/identity/installed 不匹配')
    save('policy-gate.json', policy_summary(current) | dict(at=db.now()))
    return current


def _our_activation(activation, intent):
    return (all(activation.get(k) == intent[k] for k in ('identity', 'expected_id', 'request_id', 'reason'))
            and activation.get('activated_by') == 'local:deploy')


def describe(service: str) -> dict:
    container = json.loads(run("docker", "inspect", f"a-share-research-{service}"))[0]
    return {"image": container["Image"], "running": container["State"]["Running"],
            "config_hash": container["Config"]["Labels"].get("com.docker.compose.config-hash")}


def container_exists(service: str) -> bool:
    return bool(run('docker', 'ps', '-a', '--filter', f'name=^/a-share-research-{service}$', '--format', '{{.ID}}'))


def release_images(code: str) -> dict:
    image = run("docker", "image", "inspect", f"{IMAGE_REPOSITORY}:{code}", "--format", "{{.Id}}")
    return dict.fromkeys(COMPOSE_SERVICES, image)


def wait_ready(port: int) -> dict:
    deadline = time.monotonic() + 30
    opener = build_opener(ProxyHandler({}))
    while True:
        try:
            with opener.open(f'http://127.0.0.1:{port}/ready', timeout=2) as response:
                result = json.load(response)
                if (result.get('status') == 'ready' and result.get('database_ready') is True
                        and result.get('schema_version') == len(db.MIGRATIONS)):
                    return result
        except HTTPError as exc:
            exc.close()
            if exc.code != 503:
                raise
        except (URLError, TimeoutError, ConnectionError, ValueError):
            pass  # The listener can start before the database is ready.
        if time.monotonic() >= deadline:
            raise RuntimeError(f'本机端口 {port} 的数据库或 schema 版本未就绪')
        time.sleep(.5)


def check_ready(images, save) -> bool:
    save('web-ready.json', {str(port): wait_ready(port) for port in (8620, 8621)})
    for service in COMPOSE_SERVICES:
        actual = describe(service)
        if not actual['running'] or actual['image'] != images['web']:
            raise RuntimeError(f'{service} 未运行或实际镜像不匹配')
    try:
        result = run('docker', 'exec', 'a-share-research-worker', 'python', '-c',
                     'import json; from a_share_research.runner_process import preflight; print(json.dumps(preflight()))')
        preflight = json.loads(result)
    except subprocess.CalledProcessError as exc:
        log.warning('慢槽模型预检失败（退出码 %s）；worker 将定期复查', exc.returncode)
        preflight = dict(ready=False, returncode=exc.returncode)
    save('worker-preflight.json', preflight)
    return bool(preflight.get('ready'))


def compose(*args):
    # The S3 tools container is deliberately an orphan until the owner removes it.
    return run('docker', 'compose', *args, env=os.environ | {'COMPOSE_REMOVE_ORPHANS': 'false'})


def resume_legacy_tools(container, cli):
    run('docker', 'start', container)
    deadline = time.monotonic() + 30
    while True:
        try:
            result = json.loads(run(*cli, 'resume', '--timeout', '30'))
        except subprocess.CalledProcessError:
            # Docker can report "started" before the old process accepts control commands.
            if time.monotonic() >= deadline:
                raise
            time.sleep(.5)
        else:
            if result.get('paused') is not False:
                raise RuntimeError('旧 tools 未恢复受理')
            return


def deploy(code: str, evidence: Path, allow_config: bool = False, approval_path: Path | None = None,
           policy_not_applicable: bool = False, plan_policy: bool = False) -> None:
    with release_lock():
        revision = run('git', 'rev-parse', f'{code}^{{commit}}')
        head = run('git', 'rev-parse', 'HEAD')
        if (head != run('git', 'rev-parse', 'origin/main') or not revision.startswith(code)
                or run('git', 'merge-base', revision, head) != revision):
            raise RuntimeError('须在 origin/main 的 HEAD 上按已推送的提交号发布预构建镜像')
        if run('git', 'status', '--porcelain', '--', 'a_share_research', 'agent-runner', 'Dockerfile', 'compose.yaml', 'method-cards',
               'pyproject.toml', 'uv.lock'):
            raise RuntimeError('应用或部署文件有未提交修改')
        existing_services = tuple(s for s in COMPOSE_SERVICES if container_exists(s))
        if not {'web', 'worker'}.issubset(existing_services):
            raise RuntimeError('发布需要现有 web 与 worker 容器')
        images = release_images(code)
        before = {s: describe(s) for s in existing_services}
        legacy = describe('tools') if container_exists('tools') else None
        legacy_running = bool(legacy and legacy['running'])
        offline = not any(info['running'] for info in before.values()) and not legacy_running
        if not all(info['running'] for info in before.values()) and not (offline and revision != head and not plan_policy):
            raise RuntimeError('现有服务未同时运行；恢复发布前备份后，可在全部停服时重新发布上一个提交的镜像')
        config_changed = legacy_running or existing_services != COMPOSE_SERVICES or any(
            compose('config', '--hash', s).split() != [s, before[s]['config_hash']] for s in existing_services)
        if config_changed and not allow_config:
            raise RuntimeError('Compose 或环境配置发生变化；须指定 --allow-config')
        data = Path(run('docker', 'inspect', '--format',
                        '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}',
                        'a-share-research-web'))
        database = data / 'app.db'
        idle(database)
        approval = private_json(approval_path) if approval_path else None
        frozen = freeze_policy(images, approval=approval, not_applicable=policy_not_applicable, preview=plan_policy,
                               standing=code, offline_data=data if offline else None)
        evidence.mkdir(mode=0o700, parents=True, exist_ok=False)

        def save(name, value):
            save_evidence(evidence, name, value)

        state = dict(code=revision, before=before, images=images, policy=frozen, at=db.now())
        if legacy:
            state['before'] = before | {'tools': legacy}
        if plan_policy:
            save('policy-plan.json', state | dict(status='planned'))
            return

        def verify_release():
            model_ready = check_ready(images, save)
            current = policy_gate(frozen, save=save)
            save('release-state.json', state | dict(status='succeeded', model_ready=model_ready,
                                                    actual_policy=policy_summary(current)))

        if (not offline and not config_changed and not frozen.get('intent')
                and all(before[s]['image'] == images[s] for s in COMPOSE_SERVICES)):
            verify_release()
            return

        legacy_container = 'a-share-research-tools'
        legacy_cli = ('docker', 'exec', legacy_container, 'python', '-m', 'a_share_research.tools.control')
        if legacy_running:
            if legacy['image'] != before['worker']['image']:
                raise RuntimeError('旧 tools 与 worker 镜像不同，须先核对部分发布状态')
            if json.loads(run(*legacy_cli, 'status', '--timeout', '30')).get('paused') is not False:
                raise RuntimeError('旧 tools 已暂停；本次发布不接管已有暂停状态')
        run('docker', 'run', '--rm', '--network', 'none', '--env-file', '.env', images['web'],
            'python', '-c', 'from a_share_research.web import Settings; Settings.from_env()')
        backup = data / f"backup-pre-{code}-{datetime.now(db.SHANGHAI):%Y%m%d-%H%M%S}.db"
        manifest = dict(code=revision, before=state['before'], new=images, backup=str(backup),
                        backup_bundle=str(backup.with_suffix('.bundle')))
        save('manifest.json', manifest)
        save('release-state.json', state | dict(status='switching'))
        try:
            if legacy_running:
                drained = json.loads(run(*legacy_cli, 'pause', '--timeout', '30'))
                if (drained.get('paused') is not True or type(drained.get('in_flight')) is not int
                        or drained['in_flight'] != 0):
                    raise RuntimeError('旧 tools 尚未排空，不得停服')
                run('docker', 'stop', '-t', '60', legacy_container)
            if not offline:
                compose('stop', '-t', '65', 'web')
                idle(database)  # Catch requests accepted before shutdown while workers can still finish.
                compose('stop', '-t', '30', *(s for s in existing_services if s != 'web'))
            idle(database)
            manifest['backup_counts'] = create_release_backup(database, backup)
            run('docker', 'tag', before['web']['image'], f'{IMAGE_REPOSITORY}:rollback-{code}')
            if before['worker']['image'] != before['web']['image']:
                run('docker', 'tag', before['worker']['image'], f'a-share-research-worker:rollback-{code}')
            run('docker', 'tag', images['web'], f'{IMAGE_REPOSITORY}:latest')
        except BaseException:
            # Before migration the retained containers can reopen their original database.
            try:
                if not offline:
                    compose('start', *existing_services)
            finally:
                if legacy_running:
                    resume_legacy_tools(legacy_container, legacy_cli)
            raise

        image_python = ('docker', 'run', '--rm', '--user', '1000:1000', '-v', f'{data}:/data', '-e', 'DATA_DIR=/data',
                   images['web'], 'python', '-m')
        run(*image_python, 'a_share_research.db', 'migrate')
        run(*image_python, 'a_share_research.api_keys', 'web-proxy', 'strip-token')
        try:
            compose('up', '-d', '--no-build', '--no-deps', *COMPOSE_SERVICES)
            verify_release()
        except BaseException:
            compose('stop', '-t', '65', *COMPOSE_SERVICES)
            raise
        manifest.update(pruned_backups=prune_backups(data), pruned_images=prune_images(images))
        save('manifest.json', manifest)
        log.info('切换完成，发布前备份 %s', backup)
        if legacy:
            log.info('旧 a-share-research-tools 已停止保留；确认 Nginx 切换与公网稳定后可手动 docker rm a-share-research-tools')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('code', help='short commit used as the prebuilt image tag')
    parser.add_argument('evidence', type=Path, help='new private directory for release evidence')
    parser.add_argument('--approval', type=Path, help='0600 JSON confirming the exact identity, predecessor, request ID and reason')
    parser.add_argument('--policy-not-applicable', action='store_true', help='explicit policy-free research instance only')
    parser.add_argument('--plan-policy', action='store_true', help='read-only exact candidate and diff; no pause/switch/activation')
    parser.add_argument("--allow-config", action="store_true",
                        help="allow authorized Compose or environment configuration changes")
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    deploy(args.code, args.evidence, allow_config=args.allow_config, approval_path=args.approval,
           policy_not_applicable=args.policy_not_applicable, plan_policy=args.plan_policy)


if __name__ == "__main__":
    main()
