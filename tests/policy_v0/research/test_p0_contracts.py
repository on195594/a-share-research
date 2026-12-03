"""Legacy schema retained in the application database."""

from a_share_research.policy.v0 import db


def test_schema_migration_adds_quote_tables_and_analysis_columns(isolated_cache_database) -> None:
    with db.read_only_db_session() as conn:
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
