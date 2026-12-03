"""Read-only SQLite sessions for policy capture and connection-local projections."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager

from a_share_research.policy.v0 import paths


@contextmanager
def read_only_db_session(timeout: float = 30.0) -> Iterator[sqlite3.Connection]:
    """Open the configured database without creating or migrating it."""
    uri = paths.cache_db_path().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as connection:
        connection.execute(f"PRAGMA busy_timeout={max(1, round(timeout * 1000))}")
        account = os.environ.get("POLICY_V0_ACCOUNT_SHADOW")
        shadow_analysis = os.environ.get("POLICY_V0_ANALYSIS_SHADOW") == "1"
        if account:
            from a_share_research.policy.v0.account_store import install
            install(connection, account, seal=not shadow_analysis)
        if shadow_analysis:
            from a_share_research.account.analysis_projection import install
            install(connection, account_id=account)
        yield connection
