"""Byte storage boundaries; these are not financial/screenshot fixtures."""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from a_share_research.account import evidence


def test_atomic_deduplicated_private_storage(tmp_path):
    directory = tmp_path / 'private' / 'evidence'
    content = b'evidence storage boundary sample'
    with ThreadPoolExecutor(max_workers=2) as pool:
        hashes = list(pool.map(lambda _: evidence.store(directory, content), range(8)))
    assert set(hashes) == {hashlib.sha256(content).hexdigest()}
    assert list(directory.iterdir()) == [directory / hashes[0]]
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / hashes[0]).stat().st_mode & 0o777 == 0o600
    assert (directory / hashes[0]).read_bytes() == content
    assert evidence.verify(directory, hashes[0]) is True


def test_bad_inputs_are_rejected_without_files(tmp_path):
    directory = tmp_path / 'evidence'
    for content in ('text', b'', b'x' * (evidence.MAX_BYTES + 1)):
        with pytest.raises(evidence.EvidenceError):
            evidence.store(directory, content)
    for sha in ('../escape', 'A' * 64, 'x', '0' * 64):
        with pytest.raises(evidence.EvidenceError):
            evidence.verify(directory, sha)
    assert not directory.exists()


def test_writes_require_present_files_and_checks_rehash_them(tmp_path):
    directory = tmp_path / 'evidence'
    sha = evidence.store(directory, b'original')
    missing = '0' * 64
    assert evidence.problems(directory, [sha, missing, '../x', missing]) == {
        missing: '凭证原件缺失', '../x': '凭证哈希须为64位小写十六进制'}
    with pytest.raises(evidence.EvidenceError, match=missing):
        evidence.require(directory, [sha, missing])
    evidence.require(directory, [sha])
    (directory / sha).write_bytes(b'changed')
    assert evidence.problems(directory, [sha]) == {}
    assert set(evidence.inspect_files(directory, [sha, missing])) == {
        f'账户凭证 {missing}：凭证原件缺失或无法读取', f'账户凭证 {sha}：凭证内容与哈希不符'}
    # Storing the original again does not repair or replace an existing object.
    assert evidence.store(directory, b'original') == sha
    assert (directory / sha).read_bytes() == b'changed'


def test_failed_install_removes_temporary_file(tmp_path, monkeypatch):
    directory = tmp_path / 'evidence'
    def fail(*args, **kwargs):
        raise OSError('controlled failure')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(evidence.EvidenceError):
        evidence.store(directory, b'input')
    assert not list(directory.iterdir())
