"""Content-addressed account evidence files: account-evidence/<sha256> beside the database.

Writes check only that referenced files exist; backups and the integrity check rehash the originals.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from a_share_research import gate


MAX_BYTES = 20 * 1024 * 1024
_SHA = re.compile(r'[0-9a-f]{64}')


class EvidenceError(ValueError):
    """Missing or corrupted account evidence."""


def _name(sha: str) -> str:
    if not isinstance(sha, str) or _SHA.fullmatch(sha) is None:
        raise EvidenceError('凭证哈希须为64位小写十六进制')
    return sha


def directory_for(conn: sqlite3.Connection) -> Path:
    path, = conn.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()
    if not path:
        raise EvidenceError('内存账本没有关联凭证目录')
    return Path(path).parent / 'account-evidence'


def store(directory: Path, content: bytes) -> str:
    """Install immutable bytes under their SHA-256; storing the same bytes again is a no-op."""
    if not isinstance(content, bytes) or not content or len(content) > MAX_BYTES:
        raise EvidenceError('凭证须为非空bytes，且不超过20MiB')
    sha = hashlib.sha256(content).hexdigest()
    target = Path(directory) / sha
    if target.is_file():
        return sha
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = target.with_name('.pending-' + secrets.token_hex(16))
        try:
            with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise EvidenceError('凭证无法保存') from exc
    return sha


def problems(directory: Path, hashes: Iterable[str]) -> dict[str, str]:
    """Map each malformed or missing hash to its reason."""
    found = {}
    for sha in dict.fromkeys(hashes):
        try:
            if not (Path(directory) / _name(sha)).is_file():
                found[sha] = '凭证原件缺失'
        except EvidenceError as exc:
            found[sha] = str(exc)
    return found


def require(directory: Path, hashes: Iterable[str]) -> None:
    if found := problems(directory, hashes):
        sha, reason = next(iter(found.items()))
        raise EvidenceError(f'账户凭证 {sha}：{reason}')


def verify(directory: Path, sha: str) -> bool:
    """Rehash one original; raise when it is missing or altered."""
    try:
        with open(Path(directory) / _name(sha), 'rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    except OSError as exc:
        raise EvidenceError('凭证原件缺失或无法读取') from exc
    if digest != sha:
        raise EvidenceError('凭证内容与哈希不符')
    return True


def inspect_files(directory: Path, hashes: Iterable[str]) -> list[str]:
    """List every missing or altered original by hash."""
    found = []
    for sha in sorted(set(hashes)):
        try:
            verify(directory, sha)
        except EvidenceError as exc:
            found.append(f'账户凭证 {sha}：{exc}')
    return found


def referenced_hashes(conn: sqlite3.Connection) -> list[str]:
    """Every original the account tables commit to."""
    hashes = set()
    sources = [('account_books', 'opening_evidence'), ('account_observations', 'evidence')]
    # Backups taken before v39 recorded upload-only files too; keep them verifiable and restorable.
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='account_evidence_uploads'").fetchone():
        sources.append(('account_evidence_uploads', 'sha256'))
    for table, column in sources:
        for (value,) in conn.execute(f'SELECT {column} FROM {table}'):
            try:
                hashes.add(_name(value))
            except EvidenceError as exc:
                raise EvidenceError(f'{table}.{column}: {exc}') from exc
    # Backups taken before v41 kept the cost opening in its own table.
    cost = (('account_position_books', 'evidence_hashes', '') if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='account_position_books'").fetchone()
        else ('account_books', 'cost_evidence', ' WHERE cost_evidence IS NOT NULL'))
    for table, column, where in (cost, ('account_analysis_history', 'evidence_hashes', ''),
                                 ('account_batches', 'request', " WHERE status='posted'")):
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
