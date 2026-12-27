"""Atomic file writes, directory fsync, and advisory file locks."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import tempfile


def sync_directory(directory: Path) -> None:
    """Flush directory entry updates to disk without following symlinks."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def is_temporary(path: Path) -> bool:
    """Whether a crash left this file behind before write_bytes_atomic could publish it."""
    return path.name.startswith(".") and path.suffix == ".tmp"


def write_bytes_atomic(path: Path, payload: bytes, *, mode: int = 0o600) -> None:
    """Write bytes to a unique temporary file, fsync, atomically replace, and sync parent dir."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb",
            dir=parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        tmp_path.replace(path)
        tmp_path = None
        sync_directory(parent)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


@contextmanager
def file_lock(path: Path, *, blocking: bool = True) -> Generator[None]:
    """Acquire an exclusive advisory flock without following a symlink at the lock path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        operation = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(stream.fileno(), operation)
        yield
