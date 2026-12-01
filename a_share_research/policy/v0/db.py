"""SQLite connection ownership and read-only request scope."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from a_share_research import db as app_db
from a_share_research.policy.v0 import paths

_READ_ONLY_REQUEST = False


def is_read_only() -> bool:
    return (_READ_ONLY_REQUEST or os.environ.get("POLICY_V0_ANALYSIS_SHADOW") == "1"
            or bool(os.environ.get("POLICY_V0_ACCOUNT_SHADOW")))


@contextmanager
def read_only_scope(enabled: bool = True) -> Iterator[None]:
    global _READ_ONLY_REQUEST
    previous = _READ_ONLY_REQUEST
    _READ_ONLY_REQUEST = enabled
    try:
        yield
    finally:
        _READ_ONLY_REQUEST = previous


def _read_only_connection(timeout: float) -> sqlite3.Connection:
    database_path = paths.cache_db_path().resolve()
    connection = sqlite3.connect(
        database_path.as_uri() + "?mode=ro",
        uri=True,
        timeout=timeout,
    )
    connection.execute(f"PRAGMA busy_timeout={max(1, round(timeout * 1000))}")
    account = os.environ.get("POLICY_V0_ACCOUNT_SHADOW")
    try:
        shadow_analysis = os.environ.get("POLICY_V0_ANALYSIS_SHADOW") == "1"
        if account:
            from a_share_research.policy.v0.account_store import install
            install(connection, account, seal=not shadow_analysis)
        if shadow_analysis:
            from a_share_research.account.analysis_projection import install
            install(connection, account_id=account)
    except BaseException:
        connection.close()
        raise
    return connection


def _ensure_schema(database_path: Path) -> None:
    """Validate the application database and refuse an old a-stock-agent account database."""
    database_path = database_path.resolve()
    parent = database_path.parent
    if parent.exists() and parent.stat().st_mode & 0o077:
        raise sqlite3.OperationalError(f"database parent must be private (0700): {parent}")
    if database_path.is_file() and database_path.stat().st_size:
        probe = sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)
        try:
            legacy = probe.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
        finally:
            probe.close()
        if legacy:
            raise sqlite3.OperationalError(
                f"{database_path} is an old a-stock-agent account database; "
                "policy v0 here only opens the application database"
            )
    app_db.open(database_path).close()


def get_db(timeout: float = 30.0) -> sqlite3.Connection:
    if is_read_only():
        return _read_only_connection(timeout)
    database_path = paths.cache_db_path().resolve()
    _ensure_schema(database_path)
    connection = sqlite3.connect(database_path.as_uri() + "?mode=rw", uri=True, timeout=timeout)
    connection.execute(f"PRAGMA busy_timeout={max(1, round(timeout * 1000))}")
    return connection


@contextmanager
def db_session(timeout: float = 30.0) -> Iterator[sqlite3.Connection]:
    connection = get_db(timeout)
    try:
        yield connection
    finally:
        connection.close()


@contextmanager
def read_only_db_session(timeout: float = 30.0) -> Iterator[sqlite3.Connection]:
    """Open the configured database without creating or migrating it."""
    connection = _read_only_connection(timeout)
    try:
        yield connection
    finally:
        connection.close()
