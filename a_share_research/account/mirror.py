"""Table/column manifest for account/analysis projections and database directory lookup."""
from __future__ import annotations

import sqlite3
from pathlib import Path

# Table -> projected columns; company_key is derived from the account/analysis state.
MANIFEST = {
    "holdings": ("id", "code", "name", "cost_price", "shares", "buy_date", "buy_score", "stop_loss_15",
                 "stop_loss_20", "notes", "updated_at", "exit_price", "exit_date", "framework", "initial_shares",
                 "main_entry_date", "main_entry_basis", "additions_since_main", "reference_cost",
                 "framework_confident"),
    "holding_events": ("id", "holding_id", "code", "event_type", "event_date", "shares", "price", "fees", "tax",
                       "cash_amount", "realized_pnl", "notes", "inferred", "created_at", "report_id"),
    "holding_alerts": ("id", "holding_id", "code", "level", "category", "reason_code", "reason", "status",
                       "evidence", "opened_at", "review_due", "resolved_at", "resolution_evidence", "updated_at"),
    "holding_l3_conditions": ("id", "holding_id", "condition_text", "origin_type", "status", "evidence", "as_of",
                              "next_review_date", "temporary_exit_rule", "created_at", "updated_at",
                              "thesis_version_id", "is_active", "retired_at", "retired_reason", "condition_scope",
                              "action_level", "materiality_basis", "evidence_cadence"),
    "holding_thesis_versions": ("id", "holding_id", "version", "l1", "l2", "rewrite_reason", "status",
                                "created_at"),
    "holding_tier_state": ("holding_id", "tier1_status", "tier2_status", "tier3_status", "exit_path",
                           "exit_target_pct", "exemption_framework", "exemption_declared_at", "peg_method",
                           "updated_at"),
}


def target_directory(conn: sqlite3.Connection) -> Path:
    return Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent
