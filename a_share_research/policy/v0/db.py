"""Read-only SQLite sessions for policy capture and connection-local projections."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def read_only_db_session(database: Path, *, account_id: str | None = None, analysis: bool = False,
                         timeout: float = 30.0) -> Iterator[sqlite3.Connection]:
    """Open an existing database read-only; projections live in this connection's TEMP schema only.

    With account_id the legacy-shaped holdings/events come from the account journal; with
    analysis the shadow analysis tables are layered on top. The read transaction stays open,
    so every query through the yielded connection sees the snapshot the projection was built from.
    """
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as connection:
        connection.execute(f"PRAGMA busy_timeout={max(1, round(timeout * 1000))}")
        connection.execute("BEGIN DEFERRED")
        if account_id:
            from a_share_research.policy.v0.account_store import install
            install(connection, account_id, seal=not analysis)
        if analysis:
            from a_share_research.account.analysis_projection import install
            install(connection, account_id=account_id)
        yield connection
