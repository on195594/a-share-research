"""Byte storage safety boundaries; these are not financial/screenshot fixtures."""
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


def test_missing_and_bad_hash_do_not_create_files(tmp_path):
    directory = tmp_path / 'missing'
    for sha in ('../escape', 'A' * 64, 'x', '0' * 64):
        with pytest.raises(evidence.EvidenceError):
            evidence.verify(directory, sha)
    assert not directory.exists()


@pytest.mark.parametrize('verify_evidence', [True, False])
def test_empty_original_is_rejected_even_if_its_hash_matches(tmp_path, verify_evidence):
    directory = tmp_path / 'evidence'
    directory.mkdir(mode=0o700)
    sha = hashlib.sha256(b'').hexdigest()
    (directory / sha).touch(mode=0o600)
    with pytest.raises(evidence.EvidenceError, match='大小'):
        evidence.check_projection_files(directory, {sha}, verify_evidence=verify_evidence)


def test_directory_permissions_and_symlinks_rejected(tmp_path):
    public = tmp_path / 'public'
    public.mkdir(mode=0o755)
    with pytest.raises(evidence.EvidenceError):
        evidence.store(public, b'input')
    assert public.stat().st_mode & 0o777 == 0o755
    private = tmp_path / 'private'
    private.mkdir(mode=0o700)
    link = tmp_path / 'link'
    link.symlink_to(private, target_is_directory=True)
    for directory in (link, link / 'nested'):
        with pytest.raises(evidence.EvidenceError):
            evidence.store(directory, b'input')
    assert not list(private.iterdir())


def test_tampering_and_existing_link_never_overwritten(tmp_path):
    directory = tmp_path / 'evidence'
    content = b'original'
    sha = evidence.store(directory, content)
    target = directory / sha
    assert evidence.verify(directory, sha) is True and target.read_bytes() == content
    original = target.stat()
    target.write_bytes(b'tampered')
    os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
    for operation in (lambda: evidence.verify(directory, sha), lambda: evidence.store(directory, content)):
        with pytest.raises(evidence.EvidenceError):
            operation()
    assert target.read_bytes() == b'tampered'
    target.unlink()
    external = tmp_path / 'external'
    external.write_bytes(content)
    external.chmod(0o600)
    target.symlink_to(external)
    with pytest.raises(evidence.EvidenceError):
        evidence.store(directory, content)
    assert target.is_symlink() and external.read_bytes() == content


def test_bad_inputs_and_file_permissions(tmp_path):
    for content in ('text', b'', b'x' * (evidence.MAX_BYTES + 1)):
        with pytest.raises(evidence.EvidenceError):
            evidence.store(tmp_path / 'evidence', content)
    with pytest.raises(evidence.EvidenceError):
        evidence.store(__import__('pathlib').Path('relative'), b'input')
    directory = tmp_path / 'evidence'
    sha = evidence.store(directory, b'input')
    (directory / sha).chmod(0o644)
    with pytest.raises(evidence.EvidenceError):
        evidence.verify(directory, sha)
    assert (directory / sha).stat().st_mode & 0o777 == 0o644


def test_failed_install_removes_temporary_file(tmp_path, monkeypatch):
    directory = tmp_path / 'evidence'
    def fail(*args, **kwargs):
        raise OSError('controlled failure')
    monkeypatch.setattr(os, 'link', fail)
    with pytest.raises(evidence.EvidenceError):
        evidence.store(directory, b'input')
    assert not list(directory.iterdir())


def test_precheck_all_hashes_once_and_defers_each_error(tmp_path, monkeypatch):
    directory = tmp_path / 'evidence'
    good = evidence.store(directory, b'original' * (256 * 1024))
    corrupt = evidence.store(directory, b'second')
    (directory / corrupt).write_bytes(b'broken')
    missing = '0' * 64
    calls = []
    hash_file = evidence._hash_file

    def track_hash(fd, sha):
        calls.append(sha)
        return hash_file(fd, sha)

    monkeypatch.setattr(evidence, '_hash_file', track_hash)
    checked = evidence.precheck_all(directory, iter([missing, corrupt, good, good, missing]))
    assert isinstance(checked[good], evidence.FileIdentity)
    assert evidence.verify_checked(directory, good, checked) is True
    for sha, reason in [(missing, '缺失'), (corrupt, '哈希不符')]:
        with pytest.raises(evidence.EvidenceError, match=reason) as error:
            evidence.verify_checked(directory, sha, checked)
        assert error.value is checked[sha]
    assert calls == [missing, corrupt, good]
    with pytest.raises(KeyError):
        evidence.verify_checked(directory, good, {})


def test_precheck_binds_identity_to_open_file_during_replacement(tmp_path, monkeypatch):
    directory = tmp_path / 'evidence'
    sha = evidence.store(directory, b'original')
    target = directory / sha
    original = target.stat()
    other = directory / evidence.store(directory, b'tampered')
    fdopen = os.fdopen

    def replace_after_open(fd, mode):
        other.replace(target)
        return fdopen(fd, mode)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fdopen', replace_after_open)
        identity = evidence.precheck(directory, sha)
    assert identity.st_ino == original.st_ino
    with pytest.raises(evidence.EvidenceError, match='哈希不符'):
        evidence.verify_checked(directory, sha, {sha: identity})


def test_checked_rehashes_changed_files_and_rejects_unsafe_metadata(tmp_path):
    directory = tmp_path / 'evidence'
    content = b'original'
    sha = evidence.store(directory, content)
    target = directory / sha
    checked = evidence.precheck_all(directory, [sha])
    replacement = tmp_path / 'replacement'
    replacement.write_bytes(content)
    replacement.chmod(0o600)
    replacement.replace(target)
    assert evidence.verify_checked(directory, sha, checked) is True

    checked = evidence.precheck_all(directory, [sha])
    import time
    time.sleep(0.01)
    target.write_bytes(b'tampered')
    os.utime(target, ns=(0, checked[sha].st_mtime_ns))
    assert target.stat().st_mtime_ns == checked[sha].st_mtime_ns
    with pytest.raises(evidence.EvidenceError, match='哈希不符'):
        evidence.verify_checked(directory, sha, checked)

    target.write_bytes(content)
    target.chmod(0o644)
    with pytest.raises(evidence.EvidenceError, match='权限'):
        evidence.verify_checked(directory, sha, checked)
    target.chmod(0o600)
    target.rename(replacement)
    target.symlink_to(replacement)
    with pytest.raises(evidence.EvidenceError, match='文件类型'):
        evidence.verify_checked(directory, sha, checked)
    target.unlink()
    with pytest.raises(evidence.EvidenceError, match='缺失'):
        evidence.verify_checked(directory, sha, checked)
