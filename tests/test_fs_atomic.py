"""Tests for shared atomic file writes and advisory file locks."""

import os
import stat
from pathlib import Path

import pytest

from a_share_research import fs_atomic


def test_write_bytes_atomic_sets_mode_and_replaces_cleanly(tmp_path):
    target = tmp_path / "nested" / "payload.bin"
    fs_atomic.write_bytes_atomic(target, b"first", mode=0o600)
    assert target.read_bytes() == b"first"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    fs_atomic.write_bytes_atomic(target, b"second-version", mode=0o644)
    assert target.read_bytes() == b"second-version"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert [p.name for p in target.parent.iterdir()] == ["payload.bin"]


def test_write_bytes_atomic_cleans_temporary_file_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "out.json"

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        fs_atomic.write_bytes_atomic(target, b"{}")
    assert list(tmp_path.iterdir()) == []


def test_file_lock_nonblocking_rejects_concurrent_holder_and_symlinks(tmp_path):
    lock = tmp_path / "worker.lock"
    with fs_atomic.file_lock(lock, blocking=False):
        with pytest.raises(BlockingIOError):
            with fs_atomic.file_lock(lock, blocking=False):
                pass
    # Lock can be reacquired immediately after context exit.
    with fs_atomic.file_lock(lock, blocking=False):
        pass

    symlink = tmp_path / "bad.lock"
    symlink.symlink_to(Path(tmp_path / "other"))
    if hasattr(os, "O_NOFOLLOW"):
        with pytest.raises(OSError):
            with fs_atomic.file_lock(symlink, blocking=False):
                pass
