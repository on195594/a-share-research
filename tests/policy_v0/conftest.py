from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from a_share_research import db as app_db


@pytest.fixture(autouse=True)
def isolated_policy_paths(tmp_path):
    """The policy database path that tests pass explicitly to read-only sessions."""
    return tmp_path / "cache.db"


@pytest.fixture
def isolated_cache_database(isolated_policy_paths):
    app_db.migrate_database(isolated_policy_paths).close()
    return isolated_policy_paths


@pytest.fixture
def policy_conn(isolated_cache_database):
    with closing(sqlite3.connect(isolated_cache_database)) as conn:
        yield conn
