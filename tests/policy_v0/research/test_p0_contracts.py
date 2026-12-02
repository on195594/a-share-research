"""Legacy v0 schema, timestamp and watchlist-candidate regressions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from a_share_research.policy.v0 import db, domain

NOW = datetime(2026, 7, 14, 2, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(domain, "utc_now", lambda: NOW)


def test_schema_migration_adds_quote_tables_and_analysis_columns() -> None:
    with db.db_session() as conn:
        analysis_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(analysis_results)")
        }
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    assert {
        "quote_price",
        "quote_as_of",
        "quote_source",
        "scoring_status",
    } <= analysis_columns
    assert {
        "quote_snapshots",
        "market_indicator_snapshots",
        "qualitative_only_securities",
    } <= tables


def test_legacy_naive_timestamp_is_interpreted_as_asia_shanghai(monkeypatch) -> None:
    monkeypatch.setattr(
        domain, "utc_now", lambda: datetime(2026, 7, 14, 2, 0, tzinfo=timezone.utc)
    )

    assert domain.is_expired("2026-07-14T09:00:00", 2) is False
    assert domain.is_expired("2026-07-14T08:00:00", 2) is False  # exactly TTL old is still fresh
    assert domain.is_expired("2026-07-14T07:59:59", 2) is True
