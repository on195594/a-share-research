from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from a_share_research import db as app_db


@pytest.fixture
def isolated_cache_database(tmp_path):
    path = tmp_path / "cache.db"
    app_db.migrate_database(path).close()
    return path


@pytest.fixture
def policy_conn(isolated_cache_database):
    with closing(sqlite3.connect(isolated_cache_database)) as conn:
        yield conn
