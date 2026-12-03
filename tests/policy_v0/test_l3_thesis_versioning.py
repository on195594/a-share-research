from __future__ import annotations

import sqlite3

import pytest

from a_share_research.policy.v0 import db
from policy_v0.helpers import seed_position


def test_partial_unique_index_allows_only_one_active_thesis(isolated_cache_database) -> None:
    seed_position("000963", 30, 800)
    with db.db_session() as conn:
        holding_id = conn.execute("SELECT id FROM holdings").fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM holding_thesis_versions").fetchone() == (0,)
        values = (holding_id, 1, "L1", "L2", "reason", "active", "now")
        conn.execute(
            """INSERT INTO holding_thesis_versions
               (holding_id, version, l1, l2, rewrite_reason, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            values,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO holding_thesis_versions
                   (holding_id, version, l1, l2, rewrite_reason, status, created_at)
                   VALUES (?, 2, ?, ?, ?, 'active', ?)""",
                (holding_id, "L1b", "L2b", "reason", "now"),
            )


def test_l3_cadence_database_constraint(isolated_cache_database) -> None:
    holding_id = seed_position("000963", 10, 800)
    with db.db_session() as conn:
        condition_id = conn.execute(
            """INSERT INTO holding_l3_conditions
               (holding_id, condition_text, created_at, updated_at)
               VALUES (?, '旧条件', 'now', 'now')""", (holding_id,),
        ).lastrowid
        assert conn.execute(
            "SELECT evidence_cadence FROM holding_l3_conditions"
        ).fetchone() == ("unspecified",)
        for invalid in (None, "monthly"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE holding_l3_conditions SET evidence_cadence=? WHERE id=?",
                    (invalid, condition_id),
                )


