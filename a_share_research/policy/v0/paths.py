"""Private files read by the policy runtime."""

from __future__ import annotations

import os
import stat
from pathlib import Path


def read_private_config(path: Path, *, label: str = "runtime config") -> str:
    """Read an owner-only regular configuration file without creating it."""
    if not path.is_file():
        raise RuntimeError(f"{label} is not a regular file: {path}")
    with path.open(encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"{label} is not a regular file: {path}")
        if info.st_uid != os.getuid() or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise RuntimeError(f"{label} must be user-owned and mode 0600: {path}")
        return stream.read()


def industry_cache_path(data_dir: Path) -> Path:
    """The Tushare industry map stays beside the database; the container HOME is not writable."""
    return data_dir / ".cache" / "a_stock_lib" / "tushare_industry_map.json"
