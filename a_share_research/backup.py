"""Verified SQLite/PDF/account-evidence bundles; restore only into a new private directory.

This stages recovery data, never replaces a live database or rewinds the account ledger.
Originals are hard-linked within one filesystem and copied otherwise; disposable PDF extraction caches are excluded.
"""
import argparse
from collections.abc import Mapping
from contextlib import closing
import errno
from functools import wraps
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints

from a_share_research import db, fs_atomic, gate, integrity, research_queries
from a_share_research.account import evidence

log = logging.getLogger(__name__)
Sha = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
Entry = Annotated[str, StringConstraints(pattern=r'^(app\.db|pdf/[0-9a-f]{64}\.pdf|account-evidence/[0-9a-f]{64})$')]


class BackupError(ValueError):
    pass


def _operation(function):
    @wraps(function)
    def checked(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except BackupError:
            raise
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            raise BackupError(str(exc)) from exc
    return checked


class FileDigest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sha256: Sha
    size: Annotated[StrictInt, Field(ge=0)]


class Required(BaseModel):
    model_config = ConfigDict(extra='forbid')
    pdf: list[Sha]
    account_evidence: list[Sha]


class Manifest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    format: Literal['ashare-backup-v1']
    created_at: str
    user_version: Annotated[StrictInt, Field(ge=0)]
    sqlite_sequences: dict[str, Annotated[StrictInt, Field(ge=0)]]
    required: Required
    files: dict[Entry, FileDigest]


def _safe(path: Path) -> Path:
    path = Path(path).absolute()
    if '..' in path.parts:
        raise BackupError('备份路径不能含上级目录片段')
    for parent in (*reversed(path.parents), path):
        if parent.is_symlink():
            raise BackupError('备份路径不能经过符号链接')
    return path


def _regular(path):
    handle = os.open(_safe(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise BackupError('备份对象必须是普通文件')
    return os.fdopen(handle, 'rb')


def _copy(source, target=None):
    """Stream verified bytes; never follow links or overwrite a destination."""
    digest, size = hashlib.sha256(), 0
    with _regular(source) as stream:
        output = None
        try:
            if target is not None:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                output = os.fdopen(fd, 'wb')
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
                if output:
                    output.write(chunk)
            if output:
                output.flush()
                os.fsync(output.fileno())
        finally:
            if output:
                output.close()
    return dict(sha256=digest.hexdigest(), size=size)


def _link(source, target):
    """Originals are named by content and only ever replaced whole, so bundles on one filesystem share them."""
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        return _copy(source, target)
    digest = _copy(target)
    os.chmod(target, 0o600)
    return digest


def _metadata(database):
    with _regular(database) as stream:
        if stream.read(20)[18:20] != b'\x01\x01':
            raise BackupError('备份数据库必须为独立回滚日志格式，不能依赖 WAL 文件')
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True, isolation_level=None)) as conn:
        conn.execute('BEGIN')
        version = db.check_migratable(conn)
        sequences = dict(conn.execute('SELECT name,seq FROM sqlite_sequence'))
        return dict(user_version=version, sqlite_sequences=sequences, required=required(conn))


def required(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Sorted original hashes referenced by this snapshot."""
    return {'account_evidence': evidence.referenced_hashes(conn), 'pdf': research_queries.referenced_pdfs(conn)}


def _new(directory):
    directory = _safe(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    return directory


def _write_manifest(directory, manifest):
    temporary = directory / '.manifest-pending'
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        stream.write(json.dumps(manifest, ensure_ascii=False, indent=2)+'\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, directory / 'manifest.json')
    fs_atomic.sync_directory(directory)
    fs_atomic.sync_directory(directory.parent)


def _populate_originals_dir(
    name: str,
    source_dir: Path,
    output_dir: Path,
    files: dict[str, dict],
    *,
    staged_sub: Path | None = None,
    staged_files: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    adopted = False
    if staged_sub is not None and staged_sub.is_dir():
        try:
            os.replace(staged_sub, output_dir)
            adopted = True
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
    if not adopted:
        output_dir.mkdir(mode=0o700)
    expected_names: set[str] = set()
    if source_dir.exists():
        for path in sorted(source_dir.iterdir()):
            if name == 'pdf' and path.suffix != '.pdf':
                continue  # Text extraction caches are reproducible.
            if name == 'account-evidence' and path.name.startswith('.pending-'):
                continue  # Unpublished upload; committed references are checked below.
            sha = path.stem if name == 'pdf' else path.name
            if re.fullmatch('[0-9a-f]{64}', sha) is None:
                raise BackupError(f'{name} 包含非法证据文件名')
            rel = f'{name}/{path.name}'
            expected_names.add(path.name)
            dest = output_dir / path.name
            staged_meta = staged_files.get(rel) if (adopted and staged_files is not None) else None
            if staged_meta is not None and staged_meta.get('sha256') == sha:
                try:
                    dest_stat = os.lstat(dest)
                    src_stat = os.lstat(path)
                except OSError:
                    dest_stat = src_stat = None
                if (dest_stat is not None and src_stat is not None
                        and stat.S_ISREG(dest_stat.st_mode) and stat.S_ISREG(src_stat.st_mode)
                        and dest_stat.st_size == staged_meta.get('size')
                        and src_stat.st_size == staged_meta.get('size')):
                    files[rel] = dict(staged_meta)
                    continue
            dest.unlink(missing_ok=True)
            copied = _link(path, dest)
            if copied['sha256'] != sha:
                raise BackupError(f'{name} 文件与内容哈希不一致')
            files[rel] = copied
    if adopted:
        for leftover in list(output_dir.iterdir()):
            if leftover.name not in expected_names:
                leftover.unlink()
    fs_atomic.sync_directory(output_dir)


@_operation
def stage_originals(data_dir: Path, staging_dir: Path) -> dict[str, dict]:
    """Link and hash immutable originals before stopping services to shrink release downtime."""
    data_dir = _safe(data_dir)
    originals = {name: _safe(data_dir / name) for name in ('pdf', 'account-evidence')}
    target = _new(staging_dir)
    files: dict[str, dict] = {}
    try:
        for name, source_dir in originals.items():
            _populate_originals_dir(name, source_dir, target / name, files)
        fs_atomic.sync_directory(target)
        return files
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


@_operation
def create(
    database: Path,
    destination: Path,
    *,
    pdf_directory: Path | None = None,
    evidence_directory: Path | None = None,
    staged_dir: Path | None = None,
    staged_files: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict:
    """Capture a database snapshot, then all stored immutable evidence; reject missing committed references."""
    if (staged_dir is None) != (staged_files is None):
        raise BackupError('预暂存目录与预暂存文件清单须成对传入')
    database = _safe(database)
    # Fail before creating the destination if the source is absent or not a regular file.
    with _regular(database):
        pass
    pdf_directory = _safe(pdf_directory or database.parent / 'pdf')
    evidence_directory = _safe(evidence_directory or database.parent / 'account-evidence')
    staged_root = _safe(staged_dir) if staged_dir is not None else None
    target = _new(destination)
    try:
        snapshot = target / 'app.db'
        fd = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        deadline = time.monotonic() + 300

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise BackupError('SQLite 快照超过五分钟；源库未改，请检查锁或磁盘后重试')

        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source, closing(
            sqlite3.connect(snapshot)
        ) as copy:
            source.execute('BEGIN')
            source.execute('SELECT count(*) FROM sqlite_master').fetchone()  # Pin one read snapshot, including WAL commits.
            source.backup(copy, pages=1024, progress=progress, sleep=.05)
            copy.execute('PRAGMA journal_mode=DELETE')
        files = {'app.db': _copy(snapshot)}
        metadata = _metadata(snapshot)
        for name, source_dir in (('pdf', pdf_directory), ('account-evidence', evidence_directory)):
            staged_sub = (staged_root / name) if staged_root is not None else None
            _populate_originals_dir(
                name, source_dir, target / name, files, staged_sub=staged_sub, staged_files=staged_files
            )
        manifest = Manifest(format='ashare-backup-v1', created_at=db.now(), files=files, **metadata).model_dump(mode='json')
        _write_manifest(target, manifest)
        _verify_bundle(target, trust_files=files)
        log.info('数据库与原始证据备份完成：%s', target)
        return manifest
    except BaseException:
        shutil.rmtree(target)  # Only the exclusive directory created by this call.
        raise


def _read_manifest(directory):
    with _regular(directory/'manifest.json') as stream:
        try:
            manifest = Manifest.model_validate(gate.loads_strict(stream.read()))
        except ValueError as exc:
            raise BackupError('备份清单格式无效') from exc
    if 'app.db' not in manifest.files:
        raise BackupError('备份清单缺少数据库')
    return manifest.model_dump(mode='json')


def _verify_bundle(directory: Path, *, trust_files: Mapping[str, Mapping[str, Any]] | None = None) -> dict:
    directory = _safe(directory)
    if stat.S_IMODE(directory.stat().st_mode) != 0o700:
        raise BackupError('备份目录须为0700')
    manifest = _read_manifest(directory)
    inventory = set()
    for path in directory.rglob('*'):
        _safe(path)
        name = path.relative_to(directory).as_posix()
        if path.is_dir():
            if name not in ('pdf', 'account-evidence') or stat.S_IMODE(path.stat().st_mode) != 0o700:
                raise BackupError('备份包含未知目录或非私有目录')
            continue
        if stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise BackupError('备份文件须为0600')
        if name != 'manifest.json':
            inventory.add(name)
    if inventory != set(manifest['files']):
        raise BackupError('备份文件清单不完整或有额外文件')
    for name, expected in manifest['files'].items():
        if trust_files is not None and name != 'app.db' and trust_files.get(name) == expected:
            st = os.lstat(directory / name)
            if not stat.S_ISREG(st.st_mode) or st.st_size != expected['size']:
                raise BackupError(f'备份文件哈希或长度不符：{name}')
            continue
        actual = _copy(directory / name)
        if actual != expected:
            raise BackupError(f'备份文件哈希或长度不符：{name}')
        if name.startswith('pdf/') and actual['sha256'] != Path(name).stem:
            raise BackupError('PDF 文件名与内容哈希不符')
        if name.startswith('account-evidence/'):
            evidence.verify(directory / 'account-evidence', Path(name).name)
    database = directory / 'app.db'
    metadata = _metadata(database)
    if any(manifest[key] != value for key, value in metadata.items()):
        raise BackupError('数据库版本、序列或证据引用与清单不一致')
    for kind, subdir, suffix in (('pdf', 'pdf', '.pdf'), ('account_evidence', 'account-evidence', '')):
        missing = [sha for sha in metadata['required'][kind] if f'{subdir}/{sha}{suffix}' not in inventory]
        if missing:
            raise BackupError(f'备份缺少 {len(missing)} 份已引用的 {kind} 原始证据')
    if trust_files is not None:
        problems, counts = integrity.check(
            database, directory / 'pdf', directory / 'account-evidence', verified_files=trust_files
        )
        if problems:
            raise BackupError(f'备份完整性检查失败：{problems}')
        return dict(ok=True, manifest=manifest, counts=counts)
    # Keep backup independent of the domain checker while using its read-only
    # CLI to verify the staged database, including research and account replay.
    checked = subprocess.run(
        [sys.executable, '-m', 'a_share_research.integrity', '--db', str(database),
         '--pdf-dir', str(directory / 'pdf'), '--evidence-dir', str(directory / 'account-evidence')],
        cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, check=False,
    )
    if not checked.stdout.strip():
        raise BackupError(f'备份完整性检查未返回结果（退出码 {checked.returncode}）')
    report = json.loads(checked.stdout)
    if checked.returncode or not report['ok']:
        raise BackupError(f"备份完整性检查失败：{report['problems']}")
    return dict(ok=True, manifest=manifest, counts=report['counts'])


@_operation
def verify(directory: Path) -> dict:
    """Verify exact inventory, every content digest, required evidence, SQLite and domain integrity without writes."""
    return _verify_bundle(directory, trust_files=None)


@_operation
def restore(bundle: Path, destination: Path) -> dict:
    """Stage an exact verified recovery copy; never migrate, merge or overwrite a live data directory."""
    bundle = _safe(bundle)
    checked = verify(bundle)
    target = _new(destination)
    try:
        for name in ('pdf','account-evidence'):
            (target/name).mkdir(mode=0o700)
        for name,expected in checked['manifest']['files'].items():
            if _copy(bundle/name,target/name) != expected:
                raise BackupError('复制期间备份内容变化，恢复中止')
        for name in ('pdf', 'account-evidence'):
            fs_atomic.sync_directory(target / name)
        _write_manifest(target,checked['manifest'])
        result = verify(target)
        log.info('已恢复到独立目录，尚未切换任何服务：%s',target)
        return result
    except BaseException:
        shutil.rmtree(target)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action',required=True)
    create_args = actions.add_parser('create')
    create_args.add_argument('database',type=Path)
    create_args.add_argument('destination',type=Path)
    create_args.add_argument('--pdf-directory',type=Path)
    create_args.add_argument('--evidence-directory',type=Path)
    verify_args = actions.add_parser('verify')
    verify_args.add_argument('bundle',type=Path)
    restore_args = actions.add_parser('restore')
    restore_args.add_argument('bundle',type=Path)
    restore_args.add_argument('destination',type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    try:
        if args.action == 'create':
            result = create(args.database,args.destination,pdf_directory=args.pdf_directory,evidence_directory=args.evidence_directory)
            log.info('清单记录 %d 个原始文件',len(result['files']))
        elif args.action == 'verify':
            verify(args.bundle)
            log.info('备份校验通过')
        else:
            restore(args.bundle,args.destination)
    except (ValueError,OSError,sqlite3.Error) as exc:
        parser.exit(1,f'备份操作失败：{exc}\n')


if __name__ == '__main__':
    main()
