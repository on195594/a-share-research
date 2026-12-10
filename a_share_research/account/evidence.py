"""Private content-addressed account evidence; never logs document contents."""
from __future__ import annotations

import hashlib
import ntpath
import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import unicodedata

from a_share_research import api_keys, gate
from a_share_research.account import LedgerError


MAX_BYTES = 20 * 1024 * 1024
_SHA = re.compile(r'[0-9a-f]{64}')


class EvidenceError(ValueError):
    """Missing, unsafe or corrupted account evidence."""


@dataclass(frozen=True, slots=True)
class FileIdentity:
    st_dev: int
    st_ino: int
    st_size: int
    st_mtime_ns: int
    st_ctime_ns: int
    st_mode: int

    @classmethod
    def from_stat(cls, metadata: os.stat_result) -> FileIdentity:
        return cls(metadata.st_dev, metadata.st_ino, metadata.st_size,
                   metadata.st_mtime_ns, metadata.st_ctime_ns, metadata.st_mode)


def _directory(directory: Path, *, create: bool = False) -> int:
    directory = Path(directory)
    if not directory.is_absolute():
        raise EvidenceError('凭证目录必须为绝对路径')
    # Do not follow symlinks in any directory component, including pre-existing ancestors.
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in directory.parts[1:]:
            if component in ('.', '..'):
                raise EvidenceError('凭证目录不能包含相对路径片段')
            try:
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        metadata = os.fstat(fd)
        if stat.S_IMODE(metadata.st_mode) != 0o700 or metadata.st_uid != os.getuid():
            raise EvidenceError('凭证目录必须由当前用户拥有且权限为0700')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _name(sha: str) -> str:
    if not isinstance(sha, str) or _SHA.fullmatch(sha) is None:
        raise EvidenceError('凭证哈希须为64位小写十六进制')
    return sha


def _check_file(metadata: os.stat_result) -> None:
    if (not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_uid != os.getuid() or not 0 < metadata.st_size <= MAX_BYTES):
        raise EvidenceError('凭证文件类型、权限或大小不合规')


@contextmanager
def _open_file(fd: int, sha: str):
    handle = os.open(sha, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, 'rb') as stream:
        metadata = os.fstat(stream.fileno())
        _check_file(metadata)
        yield stream, metadata


def _hash_file(fd: int, sha: str) -> FileIdentity:
    with _open_file(fd, sha) as (stream, metadata):
        digest = hashlib.sha256()
        size = 0
        while chunk := stream.read(min(1024 * 1024, MAX_BYTES + 1 - size)):
            size += len(chunk)
            if size > MAX_BYTES:
                raise EvidenceError('凭证内容与哈希不符')
            digest.update(chunk)
    if digest.hexdigest() != sha:
        raise EvidenceError('凭证内容与哈希不符')
    return FileIdentity.from_stat(metadata)


@contextmanager
def _read_directory(directory: Path) -> Iterator[int]:
    try:
        fd = _directory(directory)
        try:
            yield fd
        finally:
            os.close(fd)
    except OSError as exc:
        raise EvidenceError('凭证缺失或路径不可安全访问') from exc


def verify(directory: Path, sha: str) -> bool:
    """Verify evidence exists safely and matches its digest; never reads contents into callers."""
    precheck(directory, sha)
    return True


def check_projection_files(directory: Path, hashes: set[str], *, verify_evidence: bool) -> None:
    """Check all referenced originals, streaming their contents only for a full verification."""
    with _read_directory(directory) as fd:
        for sha in sorted(hashes):
            _name(sha)
            if verify_evidence:
                _hash_file(fd, sha)
            else:
                with _open_file(fd, sha):
                    pass


def inspect_files(directory: Path, hashes: Iterable[str]) -> list[str]:
    """List every missing, unsafe or altered original by hash; never reads contents into messages."""
    try:
        with _read_directory(directory) as fd:
            problems = []
            for sha in sorted(set(hashes)):
                try:
                    _hash_file(fd, _name(sha))
                except FileNotFoundError:
                    problems.append(f'账户凭证 {sha}：原件缺失')
                except OSError:  # ELOOP for a symlink, or a FIFO/device that cannot be read safely
                    problems.append(f'账户凭证 {sha}：原件不可安全打开（符号链接或非常规文件）')
                except EvidenceError as exc:
                    problems.append(f'账户凭证 {sha}：{exc}')
            return problems
    except EvidenceError as exc:
        return [f'账户凭证目录 {directory}：{exc}（须为当前用户所有、权限0700且不经符号链接）']


def precheck(directory: Path, sha256: str) -> FileIdentity:
    sha = _name(sha256)
    with _read_directory(directory) as fd:
        return _hash_file(fd, sha)


def precheck_all(directory: Path, sha256s: Iterable[str]) -> dict[str, FileIdentity | EvidenceError]:
    checked = {}
    for sha in dict.fromkeys(sha256s):
        try:
            checked[sha] = precheck(directory, sha)
        except EvidenceError as exc:
            checked[sha] = exc
    return checked


def verify_checked(directory: Path, sha256: str,
                   checked: Mapping[str, FileIdentity | EvidenceError]) -> bool:
    identity = checked[sha256]
    if isinstance(identity, EvidenceError):
        raise identity
    sha = _name(sha256)
    with _read_directory(directory) as fd:
        metadata = os.stat(sha, dir_fd=fd, follow_symlinks=False)
        _check_file(metadata)
    if FileIdentity.from_stat(metadata) == identity:
        return True
    return verify(directory, sha)


def authorize(conn: sqlite3.Connection, principal: api_keys.Principal) -> None:
    if not api_keys.is_active(conn, principal.key_id):
        raise LedgerError('研究凭据无效或已撤销', 403)


def directory_for(conn: sqlite3.Connection) -> Path:
    path, = conn.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()
    if not path:
        raise EvidenceError('内存账本没有关联凭证目录')
    return Path(path).parent / 'account-evidence'


def referenced_hashes(conn: sqlite3.Connection) -> list[str]:
    """Every committed original, including upload-only files and frozen batch requests."""
    hashes = set()
    for table, column in (('account_evidence_uploads', 'sha256'), ('account_books', 'opening_evidence'),
                          ('account_observations', 'evidence')):
        for (value,) in conn.execute(f'SELECT {column} FROM {table}'):
            try:
                hashes.add(_name(value))
            except EvidenceError as exc:
                raise EvidenceError(f'{table}.{column}: {exc}') from exc
    for table, column in (('account_position_books', 'evidence_hashes'),
                          ('account_analysis_history', 'evidence_hashes'), ('account_batches', 'request')):
        where = " WHERE status='posted'" if table == 'account_batches' else ''
        for (value,) in conn.execute(f'SELECT {column} FROM {table}{where}'):
            try:
                items = gate.loads_strict(value)
                if table == 'account_batches':
                    items = items['evidence_hashes']
                if not isinstance(items, list):
                    raise ValueError
                hashes.update(_name(sha) for sha in items)
            except (KeyError, TypeError, ValueError) as exc:
                raise EvidenceError(f'{table}.{column}: 无效的凭证哈希列表') from exc
    return sorted(hashes)


def record_upload(conn: sqlite3.Connection, sha: str, key_id: int,
                  filename: str | None = None, label: str | None = None) -> None:
    """Append an upload after its content has been stored."""
    if filename is not None:
        filename = ''.join(c for c in ntpath.basename(filename) if unicodedata.category(c) != 'Cc') or None
    conn.execute('''INSERT INTO account_evidence_uploads (sha256, uploaded_at, key_id, filename, label)
                    VALUES (?, ?, ?, ?, ?)''',
                 (sha, datetime.now(UTC).isoformat(timespec='microseconds'), key_id, filename, label))


def recent_uploads(conn: sqlite3.Connection, directory: Path, limit: int) -> list[dict]:
    rows = conn.execute('''SELECT sha256, uploaded_at, filename, label FROM (
        SELECT *, row_number() OVER (PARTITION BY sha256 ORDER BY uploaded_at DESC, id DESC) AS rank
        FROM account_evidence_uploads
    ) WHERE rank=1 ORDER BY uploaded_at DESC, id DESC LIMIT ?''', (limit,)).fetchall()
    if not rows:
        return []
    items = []
    with _read_directory(directory) as fd:
        for row in rows:
            metadata = os.stat(_name(row['sha256']), dir_fd=fd, follow_symlinks=False)
            _check_file(metadata)
            items.append(dict(row) | {'size_bytes': metadata.st_size})
    return items


def store(directory: Path, content: bytes) -> str:
    """Atomically install immutable bytes without replacing an existing object."""
    if not isinstance(content, bytes) or not content or len(content) > MAX_BYTES:
        raise EvidenceError('凭证须为非空bytes，且不超过20MiB')
    sha = hashlib.sha256(content).hexdigest()
    try:
        fd = _directory(directory, create=True)
        temporary = '.pending-' + secrets.token_hex(16)
        created = False
        try:
            try:
                _hash_file(fd, sha)
                return sha
            except FileNotFoundError:
                pass
            handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            created = True
            with os.fdopen(handle, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, sha, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                _hash_file(fd, sha)
            os.fsync(fd)
            return sha
        finally:
            if created:
                os.unlink(temporary, dir_fd=fd)
            os.close(fd)
    except OSError as exc:
        raise EvidenceError('凭证无法安全保存') from exc
