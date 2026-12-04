from __future__ import annotations

import sqlite3

import pytest

from a_share_research.policy.v0 import db


def test_read_only_database_path_is_literal(tmp_path) -> None:
    database = tmp_path / "cache.db#fragment?query%23"
    decoy = tmp_path / "cache.db"
    for path, value in ((database, "selected"), (decoy, "decoy")):
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE identity (value TEXT)")
        connection.execute("INSERT INTO identity VALUES (?)", (value,))
        connection.commit()
        connection.close()
    before = set(tmp_path.iterdir())
    with db.read_only_db_session(database) as connection:
        assert connection.execute("SELECT value FROM identity").fetchone() == (
            "selected",
        )
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE forbidden (value TEXT)")
    assert set(tmp_path.iterdir()) == before
    database.unlink()
    with pytest.raises(sqlite3.OperationalError):
        with db.read_only_db_session(database):
            pytest.fail("missing database must not be created or replaced by the decoy")
    assert set(tmp_path.iterdir()) == before - {database}
