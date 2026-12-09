"""SQLite storage: runs, model calls, reports and candidate batches."""

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
DATA = Path(os.environ.get("DATA_DIR", "data"))  # production keeps data outside the code checkout

RESEARCH_ORIGINAL = "u.kind = 'research' AND u.replay_of IS NULL AND NOT u.is_feedback"
FORMAL_REPORT = f"{RESEARCH_ORIGINAL} AND r.passed = 1 AND u.status = 'done'"


def holdings_aware(alias: str = "u") -> str:
    """A run accepted with holdings_context; older requests omit the key and are blind."""
    return f"COALESCE(json_extract({alias}.request, '$.holdings_context'), 0) = 1"


HOLDINGS_AWARE = holdings_aware()
INPUT_MODE = f"CASE WHEN {HOLDINGS_AWARE} THEN 'holdings_context' ELSE 'blind' END"
# Blind research never reads a holdings-aware run's report, feedback or methods.
RESEARCH_BLIND = f"{RESEARCH_ORIGINAL} AND NOT ({HOLDINGS_AWARE})"
BLIND_FORMAL_REPORT = f"{RESEARCH_BLIND} AND r.passed = 1 AND u.status = 'done'"


def isolated_blind_material_sql(column: str = "u.material") -> str:
    """SQLite JSON predicate proving a blind run's material carries no prior report, context or holdings."""
    return (
        f"(json_type({column},'$.data.extra.context')='array'"
        f" AND json_array_length({column},'$.data.extra.context')=0"
        f" AND json_extract({column},'$.data.extra.prior') IS NULL"
        f" AND NOT COALESCE(json_extract({column},'$.data.extra.holdings_context'),0)"
        f" AND json_extract({column},'$.data.extra.holdings_snapshot') IS NULL)"
    )


def input_mode(request: dict | None) -> str:
    """Scoring and display label of a saved request; the key is omitted (blind) unless set."""
    return "holdings_context" if (request or {}).get("holdings_context") is True else "blind"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    request_id TEXT UNIQUE,
    kind TEXT NOT NULL DEFAULT 'research',  -- research / price / diagnostic (diagnostic never counts as formal research)
    code TEXT NOT NULL,
    name TEXT,
    status TEXT NOT NULL DEFAULT 'queued',  -- queued / running / done / failed
    step TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    identity TEXT,
    material TEXT,
    request TEXT
);
CREATE INDEX IF NOT EXISTS runs_by_status ON runs(status);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    step TEXT NOT NULL,
    prompt TEXT NOT NULL,
    response TEXT,
    usage TEXT,
    seconds REAL,
    error TEXT,
    created_at TEXT NOT NULL,
    identity TEXT
);
CREATE INDEX IF NOT EXISTS calls_by_run ON calls(run_id);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),
    code TEXT NOT NULL,
    name TEXT,
    period TEXT NOT NULL,
    passed INTEGER NOT NULL,  -- 1: reviewed report; 0: only verified facts are shown
    verdict TEXT,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    body_sha256 TEXT  -- sha256 of body as written; NULL for reports saved before it was recorded
);
CREATE INDEX IF NOT EXISTS reports_by_code ON reports(code, created_at);
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),
    code TEXT NOT NULL,
    name TEXT,
    as_of TEXT NOT NULL,
    expires TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS prices_by_code ON prices(code, id);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    request_id TEXT UNIQUE,
    status TEXT NOT NULL,  -- queued / screening / frozen / tracking / closed / failed
    step TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    as_of TEXT,  -- screened trading day, YYYYMMDD
    rule TEXT NOT NULL,  -- JSON: frozen rule parameters
    universe TEXT,  -- JSON: funnel, gaps and every screened company's factors
    q20 TEXT,  -- JSON: ranked candidates; historical batches may link runs and reports
    q5 TEXT,  -- JSON: mechanical top five codes
    selection TEXT,  -- historical model comparison draft and identity
    l5 TEXT,  -- historical frozen researcher picks
    frozen_at TEXT,
    entry TEXT,  -- JSON: entry day prices and benchmarks
    marks TEXT  -- JSON: latest valuation and horizon returns
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_by_expires ON sessions(expires_at);
-- Additive authentication tables: old images keep reading/writing the unchanged sessions table.
CREATE TABLE IF NOT EXISTS remembered_devices (
    token_hash TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS device_sessions (
    session_hash TEXT PRIMARY KEY,
    device_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS device_sessions_by_device ON device_sessions(device_hash);
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prompt_blocks (
    sha256 TEXT PRIMARY KEY,  -- of text; a long block (the research material) shared by several prompts
    text TEXT NOT NULL
);
"""


# A report's financial coverage: the later of its period and its newest T.* table period. Reports
# saved before period tracked the table recorded only the base document's period (e.g. a prior
# annual report while the table already held the half year). Expects the reports table aliased r.
COVERAGE = ("MAX(r.period, COALESCE((SELECT MAX(v.key) FROM json_each(r.body, '$.table') t,"
            " json_each(t.value, '$.values') v WHERE json_extract(t.value, '$.id') LIKE 'T.%'), ''))")


def _migrate_v1(conn: sqlite3.Connection) -> None:
    for table, names in (("runs", ("identity", "material", "request")),
                         ("calls", ("identity",)), ("reports", ("body_sha256",))):
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name in names:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")


def _migrate_v2(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE runs ADD COLUMN replay_of INTEGER")
    conn.execute("ALTER TABLE reports ADD COLUMN coverage TEXT")
    conn.execute("UPDATE runs SET replay_of = json_extract(identity, '$.replay_of')")
    conn.execute(f"UPDATE reports AS r SET coverage = {COVERAGE}")
    conn.execute("CREATE INDEX reports_by_code_coverage ON reports(code, coverage)")
    conn.execute("CREATE INDEX runs_by_replay_of ON runs(replay_of)")


def _migrate_v3(conn: sqlite3.Connection) -> None:
    for event, suffix in (("INSERT", "ai"), ("UPDATE OF identity", "au")):
        condition = " WHEN NEW.identity IS NOT NULL" if event == "INSERT" else ""
        conn.execute(f"CREATE TRIGGER runs_replay_of_{suffix} AFTER {event} ON runs{condition} BEGIN"
                     " UPDATE runs SET replay_of = json_extract(NEW.identity, '$.replay_of')"
                     " WHERE id = NEW.id; END")
    for event, suffix in (("INSERT", "ai"), ("UPDATE OF body, period", "au")):
        conn.execute(f"CREATE TRIGGER reports_coverage_{suffix} AFTER {event} ON reports BEGIN"
                     f" UPDATE reports SET coverage = (SELECT {COVERAGE} FROM reports r WHERE r.id = NEW.id)"
                     " WHERE id = NEW.id; END")
    conn.execute("UPDATE runs SET replay_of = json_extract(identity, '$.replay_of')")
    conn.execute(f"UPDATE reports AS r SET coverage = {COVERAGE}")


def _migrate_v4(conn: sqlite3.Connection) -> None:
    # A tool-loop round resends the whole conversation; such a call may store only what it appended
    # to the call named here (see compact_prompt). Older images never set it and still write full prompts.
    conn.execute("ALTER TABLE calls ADD COLUMN prompt_base INTEGER REFERENCES calls(id)")


def _migrate_v5(conn: sqlite3.Connection) -> None:
    # JSON {"sha256", "at", "escaped"}: the prompt_blocks text was cut out of prompt at character
    # offset at (JSON-escaped inside a tool-loop payload when escaped). Older images write full prompts.
    conn.execute("ALTER TABLE calls ADD COLUMN prompt_block TEXT")


def _migrate_v6(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS calls_by_run ON calls(run_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS runs_by_status ON runs(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS sessions_by_expires ON sessions(expires_at)")


def _migrate_v7(conn: sqlite3.Connection) -> None:
    for statement in (
        "CREATE TABLE IF NOT EXISTS subscriptions (code TEXT PRIMARY KEY, origin TEXT NOT NULL DEFAULT 'external',"
        " added_at TEXT NOT NULL, last_close REAL, last_close_date TEXT)",
        "CREATE TABLE IF NOT EXISTS scans (id INTEGER PRIMARY KEY, status TEXT NOT NULL"
        " CHECK(status IN ('queued','running','done','failed')), requested_at TEXT NOT NULL,"
        " started_at TEXT, finished_at TEXT, error TEXT, summary TEXT)",
        "CREATE UNIQUE INDEX IF NOT EXISTS scans_one_active ON scans ((1)) WHERE status IN ('queued','running')",
        "CREATE TABLE IF NOT EXISTS scan_events (id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL REFERENCES scans(id),"
        " code TEXT NOT NULL, doc_key TEXT NOT NULL, title TEXT NOT NULL, announced TEXT NOT NULL, url TEXT NOT NULL,"
        " kind TEXT NOT NULL CHECK(kind IN ('periodic','forecast','major_risk')), severity INTEGER NOT NULL,"
        " detected_at TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('queued_review','deferred','no_card','covered','skipped')),"
        " run_id INTEGER REFERENCES runs(id), UNIQUE(code, doc_key))",
        "CREATE INDEX IF NOT EXISTS scan_events_scan ON scan_events(scan_id)",
    ):
        conn.execute(statement)


def _migrate_v8(conn: sqlite3.Connection) -> None:
    # Nullable JSON snapshots: no rewrite of existing batches or their frozen rules.
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(batches)")}
    for column in ("s10", "sq3", "sl3", "coverage", "small_selection"):
        if column not in existing:
            conn.execute(f"ALTER TABLE batches ADD COLUMN {column} TEXT")


COMPANY_KEY = ("company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9)"
               " AND substr(code, 1, 6) NOT GLOB '*[^0-9]*'"
               " AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ'))"
               " THEN substr(code, 1, 6) END) VIRTUAL NOT NULL")
_BATCH_NUMBER = "substr(request_id, 7, instr(substr(request_id, 7), '-') - 1)"
# External request ids are only length-checked, so match the whole id: its batch number and company must both fit.
BATCH_ID = (f"batch_id INTEGER GENERATED ALWAYS AS (CASE WHEN request_id GLOB 'batch-[1-9]*-*'"
            f" AND {_BATCH_NUMBER} NOT GLOB '*[^0-9]*'"
            " AND substr(request_id, 7 + instr(substr(request_id, 7), '-')) IN ("
            "substr(code, 1, 6), substr(code, 1, 6) || '.SH', substr(code, 1, 6) || '.SZ', substr(code, 1, 6) || '.BJ')"
            f" THEN CAST({_BATCH_NUMBER} AS INTEGER) END) VIRTUAL")
# Payload columns stay last so metadata reads never walk their overflow pages.
REBUILT = (
    ("runs", "material", "id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT UNIQUE,"
     " kind TEXT NOT NULL DEFAULT 'research', code TEXT NOT NULL, name TEXT, status TEXT NOT NULL DEFAULT 'queued',"
     " step TEXT, error TEXT, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, replay_of INTEGER,"
     f" {COMPANY_KEY},"
     " parent_report_id INTEGER GENERATED ALWAYS AS (json_extract(request, '$.parent_report_id')) VIRTUAL,"
     " is_feedback INTEGER GENERATED ALWAYS AS (json_extract(request, '$.feedback') IS NOT NULL) VIRTUAL,"
     f" {BATCH_ID}, request TEXT, identity TEXT, material TEXT"),
    ("reports", "body", "id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),"
     " code TEXT NOT NULL, name TEXT, period TEXT NOT NULL, passed INTEGER NOT NULL, verdict TEXT,"
     f" created_at TEXT NOT NULL, body_sha256 TEXT, coverage TEXT, {COMPANY_KEY}, body TEXT NOT NULL"),
    ("calls", "prompt", "id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id), step TEXT NOT NULL,"
     " usage TEXT, seconds REAL, error TEXT, created_at TEXT NOT NULL, identity TEXT,"
     " prompt_base INTEGER REFERENCES calls(id), prompt_block TEXT, response TEXT, prompt TEXT NOT NULL"),
)


def _migrate_v9(conn: sqlite3.Connection) -> None:
    for table, payload, columns in REBUILT:
        existing = list(conn.execute(f"PRAGMA table_xinfo({table})"))
        if existing[-1]["name"] == payload:  # already rebuilt; a re-run must be a no-op
            continue
        names = ", ".join(row["name"] for row in existing)
        attached = [row["sql"] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('index', 'trigger') AND sql IS NOT NULL",
            (table,))]
        conn.execute(f"CREATE TABLE {table}_v9 ({columns})")
        conn.execute(f"INSERT INTO {table}_v9 ({names}) SELECT {names} FROM {table}")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {table}_v9 RENAME TO {table}")
        for sql in attached:
            conn.execute(sql)
    for table in ("prices", "scan_events", "subscriptions"):
        if "company_key" not in {row["name"] for row in conn.execute(f"PRAGMA table_xinfo({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {COMPANY_KEY}")
    for table in ("runs", "reports", "prices", "scan_events"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS {table}_by_company_id ON {table}(company_key, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS runs_by_parent_report ON runs(parent_report_id)"
                 " WHERE parent_report_id IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS runs_by_batch ON runs(batch_id) WHERE batch_id IS NOT NULL")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("foreign key violations after rebuild")


# Account codes also hold non-A-share history (old analyses), so this key is nullable here.
ACCOUNT_COMPANY_KEY = COMPANY_KEY.removesuffix(" NOT NULL")
# Account and analysis-state tables of the former a-stock-agent-skills runtime (policy v0), under their
# original names and column semantics. Before the 2026-11-12 cutover they held a mirror of the old
# account database (account/mirror.py). Large payload columns stay last.
ACCOUNT_TABLES = {
    "holdings": "id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, name TEXT, cost_price REAL, shares INTEGER,"
                " buy_date TEXT, buy_score INTEGER, stop_loss_15 REAL, stop_loss_20 REAL, notes TEXT, updated_at TEXT,"
                " exit_price REAL, exit_date TEXT, framework TEXT, initial_shares INTEGER, main_entry_date TEXT,"
                " main_entry_basis REAL, additions_since_main REAL NOT NULL DEFAULT 0, reference_cost REAL,"
                f" framework_confident INTEGER NOT NULL DEFAULT 0, {ACCOUNT_COMPANY_KEY}",
    "holding_events": "id INTEGER PRIMARY KEY AUTOINCREMENT, holding_id INTEGER NOT NULL, code TEXT NOT NULL,"
                      " event_type TEXT NOT NULL, event_date TEXT NOT NULL, shares INTEGER, price REAL,"
                      " fees REAL NOT NULL DEFAULT 0, tax REAL NOT NULL DEFAULT 0, cash_amount REAL, realized_pnl REAL,"
                      " notes TEXT, inferred INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, report_id INTEGER,"
                      f" {ACCOUNT_COMPANY_KEY},"
                      " CHECK (event_type IN ('buy', 'sell', 'dividend', 'adjustment'))",
    "holding_alerts": "id INTEGER PRIMARY KEY AUTOINCREMENT, holding_id INTEGER NOT NULL, code TEXT NOT NULL,"
                      " level TEXT NOT NULL, category TEXT NOT NULL, reason_code TEXT NOT NULL, reason TEXT NOT NULL,"
                      " status TEXT NOT NULL DEFAULT 'active', evidence TEXT, opened_at TEXT NOT NULL, review_due TEXT,"
                      f" resolved_at TEXT, resolution_evidence TEXT, updated_at TEXT NOT NULL, {ACCOUNT_COMPANY_KEY},"
                      " CHECK (level IN ('yellow', 'red')),"
                      " CHECK (category IN ('holding_deterioration', 'entry_valuation', 'unverified')),"
                      " CHECK (status IN ('active', 'pending', 'resolved'))",
    "holding_l3_conditions":
        "id INTEGER PRIMARY KEY AUTOINCREMENT, holding_id INTEGER NOT NULL, condition_text TEXT NOT NULL,"
        " origin_type TEXT NOT NULL DEFAULT 'original', status TEXT NOT NULL DEFAULT 'pending', evidence TEXT,"
        " as_of TEXT, next_review_date TEXT, temporary_exit_rule TEXT, created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, thesis_version_id INTEGER,"
        " is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)), retired_at TEXT, retired_reason TEXT,"
        " condition_scope TEXT NOT NULL DEFAULT 'legacy_unclassified' CHECK(condition_scope IN"
        " ('aggregate','core_driver','non_core','governance','legacy_unclassified')),"
        " action_level TEXT NOT NULL DEFAULT 'legacy_unclassified' CHECK(action_level IN"
        " ('review','reduce','exit','legacy_unclassified')), materiality_basis TEXT,"
        " evidence_cadence TEXT NOT NULL DEFAULT 'unspecified' CHECK(evidence_cadence IN"
        " ('quarterly','semiannual','annual','event','unspecified')),"
        " CHECK (origin_type IN ('original', 'recovered', 'new_monitoring')),"
        " CHECK (status IN ('pending', 'not_triggered', 'watch', 'triggered'))",
    "holding_thesis_versions": "id INTEGER PRIMARY KEY AUTOINCREMENT, holding_id INTEGER NOT NULL,"
                               " version INTEGER NOT NULL, l1 TEXT NOT NULL, l2 TEXT NOT NULL,"
                               " rewrite_reason TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,"
                               " UNIQUE (holding_id, version), CHECK (status IN ('active', 'superseded'))",
    "holding_tier_state": "holding_id INTEGER PRIMARY KEY, tier1_status TEXT NOT NULL DEFAULT 'pending',"
                          " tier2_status TEXT NOT NULL DEFAULT 'pending', tier3_status TEXT NOT NULL DEFAULT 'pending',"
                          " exit_path TEXT, exit_target_pct REAL, exemption_framework TEXT,"
                          " exemption_declared_at TEXT, peg_method TEXT, updated_at TEXT NOT NULL,"
                          " CHECK (tier1_status IN ('pending', 'completed', 'exempted')),"
                          " CHECK (tier2_status IN ('pending', 'completed')),"
                          " CHECK (tier3_status IN ('pending', 'completed'))",
    "retro_notes": "id INTEGER PRIMARY KEY AUTOINCREMENT, holding_id INTEGER NOT NULL, code TEXT NOT NULL, name TEXT,"
                   " framework TEXT, buy_date TEXT, exit_date TEXT, buy_score INTEGER, actual_return_pct REAL,"
                   f" holding_days INTEGER, error_tags TEXT, created_at TEXT NOT NULL, {ACCOUNT_COMPANY_KEY},"
                   " thesis_notes TEXT, retro_text TEXT, framework_gap TEXT",
    "analysis_results": "code TEXT, date TEXT, created_at TEXT, name TEXT, score INTEGER,"
                        " return_pct REAL, holding_days INT, framework TEXT, quote_price REAL, quote_as_of TEXT,"
                        f" quote_source TEXT, scoring_status TEXT DEFAULT 'complete', {ACCOUNT_COMPANY_KEY},"
                        " flags TEXT, score_breakdown TEXT, decision_json TEXT, result TEXT, PRIMARY KEY (code, date)",
    "stock_fundamentals": "code TEXT PRIMARY KEY, name TEXT, industry TEXT, updated_at TEXT,"
                          f" ttl_hours INTEGER DEFAULT 24, {ACCOUNT_COMPANY_KEY}, data JSON",
    "quote_snapshots": "id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, price REAL NOT NULL,"
                       " quote_date TEXT NOT NULL, quote_time TEXT NOT NULL, fetched_at TEXT NOT NULL,"
                       " source TEXT NOT NULL, verification_sources TEXT NOT NULL, degraded INTEGER NOT NULL DEFAULT 0,"
                       f" valid INTEGER NOT NULL DEFAULT 1, {ACCOUNT_COMPANY_KEY}",
    "qualitative_only_securities": "code TEXT PRIMARY KEY, name TEXT NOT NULL, industry TEXT NOT NULL,"
                                   f" updated_at TEXT NOT NULL, {ACCOUNT_COMPANY_KEY}",
    "market_indicator_snapshots": "indicator_key TEXT PRIMARY KEY, value REAL NOT NULL, as_of TEXT NOT NULL,"
                                  " fetched_at TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ok'",
}
ACCOUNT_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_active_reason ON holding_alerts(holding_id, reason_code)"
    " WHERE status != 'resolved'",
    "CREATE INDEX IF NOT EXISTS idx_alert_code_status ON holding_alerts(code, status)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_results_code_created ON analysis_results(code, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_results_date ON analysis_results(date)",
    "CREATE INDEX IF NOT EXISTS idx_holding_events_holding_date ON holding_events(holding_id, event_date, id)",
    "CREATE INDEX IF NOT EXISTS idx_holdings_code ON holdings(code)",
    "CREATE INDEX IF NOT EXISTS idx_holdings_exit ON holdings(exit_date)",
    "CREATE INDEX IF NOT EXISTS idx_l3_holding_status ON holding_l3_conditions(holding_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_quote_snapshots_code_id ON quote_snapshots(code, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_quote_snapshots_code_time ON quote_snapshots(code, fetched_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_retro_framework ON retro_notes(framework)",
    "CREATE INDEX IF NOT EXISTS idx_retro_holding ON retro_notes(holding_id)",
    "CREATE INDEX IF NOT EXISTS idx_thesis_holding_version ON holding_thesis_versions(holding_id, version)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_thesis_one_active_per_holding ON holding_thesis_versions(holding_id)"
    " WHERE status='active'",
    "CREATE INDEX IF NOT EXISTS holding_events_by_company_date ON holding_events(company_key, event_date)",
)


def _migrate_v10(conn: sqlite3.Connection) -> None:
    for table, columns in ACCOUNT_TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns})")
    for statement in ACCOUNT_INDEXES:
        conn.execute(statement)
    # One row: where account state comes from. 'mirror' until the cutover, then 'ledger' for good.
    conn.execute("CREATE TABLE IF NOT EXISTS account_source (id INTEGER PRIMARY KEY CHECK (id = 1),"
                 " mode TEXT NOT NULL CHECK (mode IN ('mirror', 'ledger')), source_sha256 TEXT NOT NULL,"
                 " updated_at TEXT NOT NULL, watermark TEXT NOT NULL)")
    # Append-only pointer to the investment policy in force; the newest row wins.
    conn.execute("CREATE TABLE IF NOT EXISTS policy_activations (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                 " policy TEXT NOT NULL, activated_at TEXT NOT NULL, activated_by TEXT NOT NULL, identity TEXT NOT NULL)")
    for event in ("UPDATE", "DELETE"):
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS policy_activations_no_{event.lower()} BEFORE {event}"
                     " ON policy_activations BEGIN SELECT RAISE(ABORT, 'policy_activations is append-only'); END")


def _migrate_v11(conn: sqlite3.Connection) -> None:
    from a_share_research.api_keys import migrate_roles
    migrate_roles(conn)


# v12/v13/v22 belong to the external research line retired on 2026-11-18. Its tables stay so existing
# databases keep their schema version and rollback images can still read them; nothing writes them now.
def _migrate_v12(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS external_research (
        id INTEGER PRIMARY KEY, owner_key_id INTEGER NOT NULL, request_id TEXT NOT NULL,
        company_key TEXT NOT NULL, source_run_id INTEGER NOT NULL REFERENCES runs(id),
        account_aware INTEGER NOT NULL CHECK(account_aware IN (0,1)),
        status TEXT NOT NULL CHECK(status IN ('collecting','submitted')),
        version INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
        material_sha256 TEXT NOT NULL, material TEXT NOT NULL,
        UNIQUE(owner_key_id, request_id))""")
    conn.execute("CREATE INDEX IF NOT EXISTS external_research_by_company ON external_research(company_key, id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS external_submissions (
        id INTEGER PRIMARY KEY, external_id INTEGER NOT NULL REFERENCES external_research(id),
        version INTEGER NOT NULL, created_at TEXT NOT NULL,
        accepted INTEGER NOT NULL CHECK(accepted IN (0,1)),
        draft_sha256 TEXT NOT NULL, material_sha256 TEXT NOT NULL,
        draft TEXT NOT NULL, problems TEXT NOT NULL,
        UNIQUE(external_id, version), UNIQUE(external_id, draft_sha256))""")
    for event in ('UPDATE', 'DELETE'):
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS external_submissions_no_{event.lower()} BEFORE {event}"
                     " ON external_submissions BEGIN SELECT RAISE(ABORT, 'submission is immutable'); END")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS external_material_immutable
        BEFORE UPDATE OF owner_key_id, request_id, company_key, source_run_id, account_aware, material_sha256, material
        ON external_research BEGIN SELECT RAISE(ABORT, 'submission identity is immutable'); END""")


def _migrate_v13(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS external_reviews (
        submission_id INTEGER PRIMARY KEY REFERENCES external_submissions(id),
        run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),
        status TEXT NOT NULL CHECK(status IN ('submitted','reviewing','done','failed')),
        attempt INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        report_id INTEGER REFERENCES reports(id), error TEXT)""")
    conn.execute('CREATE INDEX IF NOT EXISTS external_reviews_by_status ON external_reviews(status, run_id)')
    conn.execute("""CREATE TRIGGER IF NOT EXISTS external_review_identity_immutable
        BEFORE UPDATE OF submission_id, run_id ON external_reviews
        BEGIN SELECT RAISE(ABORT, 'review identity is immutable'); END""")


def _migrate_v14(conn: sqlite3.Connection) -> None:
    from a_share_research.account.ledger import migrate
    migrate(conn)


def _migrate_v15(conn: sqlite3.Connection) -> None:
    from a_share_research.account.analysis import migrate
    migrate(conn)


def _migrate_v16(conn: sqlite3.Connection) -> None:
    from a_share_research.account.position_store import migrate
    migrate(conn)


def _migrate_v17(conn: sqlite3.Connection) -> None:
    from a_share_research.account.projection_ids import migrate
    migrate(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS policy_v0_profiles (identity TEXT PRIMARY KEY, created_at TEXT NOT NULL, parameters TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS policy_v0_account_openings (account_id TEXT PRIMARY KEY REFERENCES account_position_books(account_id), profile_identity TEXT NOT NULL REFERENCES policy_v0_profiles(identity), created_at TEXT NOT NULL, evidence_hashes TEXT NOT NULL, source_hash TEXT NOT NULL, snapshot TEXT NOT NULL)")
    for table in ('policy_v0_profiles','policy_v0_account_openings'):
        for operation in ('UPDATE','DELETE'):
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()} BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'policy opening is immutable'); END")


def _migrate_v18(conn: sqlite3.Connection) -> None:
    from a_share_research.account.analysis import migrate_scope as migrate
    migrate(conn)


def _migrate_v19(conn: sqlite3.Connection) -> None:
    conn.execute('CREATE TABLE IF NOT EXISTS policy_versions ('
        'identity TEXT PRIMARY KEY, policy TEXT NOT NULL, created_at TEXT NOT NULL, created_by INTEGER NOT NULL,'
        ' manifest TEXT NOT NULL)')
    columns = {r[1] for r in conn.execute('PRAGMA table_info(policy_activations)')}
    for name, kind in (('request_id','TEXT'),('expected_id','INTEGER'),('reason','TEXT')):
        if name not in columns:
            conn.execute(f'ALTER TABLE policy_activations ADD COLUMN {name} {kind}')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS policy_activation_request '
                 'ON policy_activations(activated_by,request_id) WHERE request_id IS NOT NULL')
    conn.execute('CREATE TABLE IF NOT EXISTS policy_evaluations ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, identity TEXT NOT NULL REFERENCES policy_versions(identity),'
        ' activation_id INTEGER REFERENCES policy_activations(id), created_at TEXT NOT NULL, created_by INTEGER NOT NULL,'
        ' request_id TEXT NOT NULL, input_hash TEXT NOT NULL, result_hash TEXT NOT NULL,'
        ' input TEXT NOT NULL, result TEXT NOT NULL, UNIQUE(created_by,request_id))')
    for table in ('policy_versions','policy_evaluations'):
        for event in ('UPDATE','DELETE'):
            conn.execute(f'CREATE TRIGGER IF NOT EXISTS {table}_no_{event.lower()} BEFORE {event}'
                         f" ON {table} BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END")



def _migrate_v20(conn: sqlite3.Connection) -> None:
    columns = {r[1] for r in conn.execute('PRAGMA table_info(policy_evaluations)')}
    for column in ('capture_context','capture_context_hash'):
        if column not in columns:
            conn.execute(f'ALTER TABLE policy_evaluations ADD COLUMN {column} TEXT')


def _migrate_v21(conn: sqlite3.Connection) -> None:
    conn.execute('CREATE TABLE IF NOT EXISTS scan_requests ('
                 'requester TEXT NOT NULL, request_id TEXT NOT NULL,'
                 ' scan_id INTEGER NOT NULL REFERENCES scans(id), created_at TEXT NOT NULL,'
                 ' PRIMARY KEY(requester,request_id))')
    conn.execute('CREATE INDEX IF NOT EXISTS scan_requests_by_scan ON scan_requests(scan_id)')


def _migrate_v22(conn: sqlite3.Connection) -> None:
    """Rebuild with enforcement off, preserving old identities."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='external_materials'").fetchone():
        expected = {'external_materials': {'external_id','revision','parent_revision','operation_id','material'},
                    'external_operations': {'parameters_sha256','parameters','base_revision','deadline'},
                    'external_research': {'material_revision'}, 'external_submissions': {'material_revision'}}
        if all(columns <= {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
               for table, columns in expected.items()):
            return
        raise ValueError('incomplete external acquisition schema')
    conn.execute('DROP TRIGGER IF EXISTS external_material_immutable')
    for event in ('update', 'delete'):
        conn.execute(f'DROP TRIGGER IF EXISTS external_submissions_no_{event}')
    conn.execute("""CREATE TABLE external_research_new (
        id INTEGER PRIMARY KEY, owner_key_id INTEGER NOT NULL, request_id TEXT NOT NULL,
        company_key TEXT NOT NULL, source_run_id INTEGER REFERENCES runs(id),
        account_aware INTEGER NOT NULL CHECK(account_aware IN (0,1)),
        status TEXT NOT NULL CHECK(status IN ('collecting','submitted')),
        version INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
        material_revision INTEGER NOT NULL DEFAULT 0 CHECK(material_revision>=0),
        material_sha256 TEXT NOT NULL, material TEXT NOT NULL,
        UNIQUE(owner_key_id,request_id))""")
    columns = 'id,owner_key_id,request_id,company_key,source_run_id,account_aware,status,version,created_at,material_sha256,material'
    conn.execute(f'INSERT INTO external_research_new({columns}) SELECT {columns} FROM external_research')
    conn.execute('DROP TABLE external_research')
    conn.execute('ALTER TABLE external_research_new RENAME TO external_research')
    conn.execute('CREATE INDEX external_research_by_company ON external_research(company_key,id)')
    conn.execute("""CREATE TABLE external_operations (
        id INTEGER PRIMARY KEY, owner_key_id INTEGER NOT NULL, request_id TEXT NOT NULL,
        company_key TEXT NOT NULL, account_aware INTEGER NOT NULL CHECK(account_aware IN (0,1)),
        action TEXT NOT NULL CHECK(action IN ('open','acquire')),
        external_id INTEGER REFERENCES external_research(id), base_revision INTEGER,
        status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
        created_at TEXT NOT NULL, started_at TEXT, deadline TEXT, finished_at TEXT,
        material_revision INTEGER, parameters_sha256 TEXT NOT NULL,
        parameters TEXT NOT NULL, result TEXT, error TEXT,
        UNIQUE(owner_key_id,request_id))""")
    conn.execute('CREATE INDEX external_operations_by_status ON external_operations(status,id)')
    conn.execute("CREATE UNIQUE INDEX external_operations_serial ON external_operations(external_id)"
                 " WHERE status IN ('queued','running') AND external_id IS NOT NULL")
    conn.execute("""CREATE TABLE external_materials (
        external_id INTEGER NOT NULL REFERENCES external_research(id), revision INTEGER NOT NULL CHECK(revision>=0),
        parent_revision INTEGER, operation_id INTEGER UNIQUE REFERENCES external_operations(id),
        created_at TEXT NOT NULL, material_sha256 TEXT NOT NULL, material TEXT NOT NULL,
        PRIMARY KEY(external_id,revision),
        FOREIGN KEY(external_id,parent_revision) REFERENCES external_materials(external_id,revision))""")
    conn.execute('INSERT INTO external_materials(external_id,revision,created_at,material_sha256,material)'
                 ' SELECT id,0,created_at,material_sha256,material FROM external_research')
    conn.execute("""CREATE TABLE external_submissions_new (
        id INTEGER PRIMARY KEY, external_id INTEGER NOT NULL REFERENCES external_research(id),
        version INTEGER NOT NULL, created_at TEXT NOT NULL,
        accepted INTEGER NOT NULL CHECK(accepted IN (0,1)), material_revision INTEGER NOT NULL DEFAULT 0,
        draft_sha256 TEXT NOT NULL, material_sha256 TEXT NOT NULL, draft TEXT NOT NULL, problems TEXT NOT NULL,
        UNIQUE(external_id,version), UNIQUE(external_id,draft_sha256,material_sha256),
        FOREIGN KEY(external_id,material_revision) REFERENCES external_materials(external_id,revision))""")
    columns = 'id,external_id,version,created_at,accepted,draft_sha256,material_sha256,draft,problems'
    conn.execute(f'INSERT INTO external_submissions_new({columns}) SELECT {columns} FROM external_submissions')
    conn.execute('DROP TABLE external_submissions')
    conn.execute('ALTER TABLE external_submissions_new RENAME TO external_submissions')
    for table in ('external_submissions', 'external_materials'):
        for event in ('UPDATE', 'DELETE'):
            conn.execute(f'CREATE TRIGGER {table}_no_{event.lower()} BEFORE {event} ON {table}'
                         " BEGIN SELECT RAISE(ABORT, 'submission material is immutable'); END")
    conn.execute("""CREATE TRIGGER external_material_immutable
        BEFORE UPDATE OF owner_key_id,request_id,company_key,source_run_id,account_aware,material_sha256,material
        ON external_research BEGIN SELECT RAISE(ABORT, 'submission identity is immutable'); END""")
    conn.execute("""CREATE TRIGGER external_operation_identity_immutable
        BEFORE UPDATE OF owner_key_id,request_id,company_key,account_aware,action,base_revision,parameters_sha256,parameters
        ON external_operations BEGIN SELECT RAISE(ABORT, 'operation identity is immutable'); END""")
    conn.execute("""CREATE TRIGGER external_operation_terminal BEFORE UPDATE ON external_operations
        WHEN OLD.status IN ('done','failed') BEGIN SELECT RAISE(ABORT, 'operation is terminal'); END""")
    conn.execute("""CREATE TRIGGER external_operation_no_delete BEFORE DELETE ON external_operations
        BEGIN SELECT RAISE(ABORT, 'operation is durable'); END""")


def _migrate_v23(conn: sqlite3.Connection) -> None:
    conn.execute('CREATE TABLE IF NOT EXISTS disclosure_checks ('
                 f'id INTEGER PRIMARY KEY, code TEXT NOT NULL, {COMPANY_KEY},'
                 ' report_id INTEGER NOT NULL, scan_id INTEGER, scan_event_id INTEGER,'
                 ' item_ref TEXT NOT NULL, kind TEXT NOT NULL, metric TEXT NOT NULL, period TEXT NOT NULL,'
                 ' source TEXT NOT NULL, source_identity TEXT NOT NULL, announced TEXT NOT NULL,'
                 ' outcome TEXT NOT NULL, direction TEXT, reason TEXT, checked_at TEXT NOT NULL,'
                 ' observed TEXT NOT NULL, UNIQUE(report_id, item_ref, source_identity))')
    conn.execute('CREATE INDEX IF NOT EXISTS disclosure_checks_by_company_report'
                 ' ON disclosure_checks(company_key, report_id)')
    for event in ('UPDATE', 'DELETE'):
        conn.execute(f'CREATE TRIGGER IF NOT EXISTS disclosure_checks_no_{event.lower()} BEFORE {event}'
                     " ON disclosure_checks BEGIN SELECT RAISE(ABORT, 'disclosure_checks is append-only'); END")


def _migrate_v24(conn: sqlite3.Connection) -> None:
    if 'evidence' in {r['name'] for r in conn.execute('PRAGMA table_xinfo(disclosure_checks)')}:
        return
    # Same source identity can gain values or change availability. Keep every
    # observation revision, while preserving v23 IDs and notification references.
    conn.execute('CREATE TABLE disclosure_checks_v24 ('
                 f'id INTEGER PRIMARY KEY, code TEXT NOT NULL, {COMPANY_KEY},'
                 ' report_id INTEGER NOT NULL, scan_id INTEGER, scan_event_id INTEGER,'
                 ' item_ref TEXT NOT NULL, kind TEXT NOT NULL, metric TEXT NOT NULL, period TEXT NOT NULL,'
                 ' source TEXT NOT NULL, source_identity TEXT NOT NULL, announced TEXT NOT NULL,'
                 ' outcome TEXT NOT NULL, direction TEXT, reason TEXT, checked_at TEXT NOT NULL,'
                 ' observed TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0), evidence TEXT,'
                 ' UNIQUE(report_id,item_ref,source_identity,version))')
    columns = ('id,code,report_id,scan_id,scan_event_id,item_ref,kind,metric,period,source,source_identity,'
               'announced,outcome,direction,reason,checked_at,observed')
    conn.execute(f'INSERT INTO disclosure_checks_v24 ({columns},version) SELECT {columns},1 FROM disclosure_checks')
    conn.execute('DROP TABLE disclosure_checks')
    conn.execute('ALTER TABLE disclosure_checks_v24 RENAME TO disclosure_checks')
    conn.execute('CREATE INDEX disclosure_checks_by_company_report ON disclosure_checks(company_key,report_id)')
    for event in ('UPDATE', 'DELETE'):
        conn.execute(f'CREATE TRIGGER disclosure_checks_no_{event.lower()} BEFORE {event}'
                     " ON disclosure_checks BEGIN SELECT RAISE(ABORT, 'disclosure_checks is append-only'); END")


V25_TABLES = ('oauth_clients', 'oauth_codes', 'oauth_tokens', 'account_evidence_uploads')


def _migrate_v25(conn: sqlite3.Connection) -> None:
    from a_share_research import api_keys, oauth_store
    from a_share_research.account import evidence

    oauth_store.create_tables(conn)
    api_keys.migrate_grants(conn)
    # The interval-reference store is retired; the empty table stays for v25 and rollback images.
    conn.execute('''CREATE TABLE IF NOT EXISTS account_nav_refs (
        artifact_sha256 TEXT PRIMARY KEY NOT NULL,
        account_id TEXT NOT NULL REFERENCES account_books(account_id),
        start_date TEXT NOT NULL, end_date TEXT NOT NULL, benchmark_code TEXT NOT NULL,
        created_at TEXT NOT NULL, key_id INTEGER NOT NULL REFERENCES api_keys(id),
        evidence_hashes TEXT NOT NULL)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS account_nav_intervals
        ON account_nav_refs(account_id, end_date, start_date)''')
    for operation in ('UPDATE', 'DELETE'):
        conn.execute(f'''CREATE TRIGGER IF NOT EXISTS account_nav_refs_no_{operation.lower()}
            BEFORE {operation} ON account_nav_refs
            BEGIN SELECT RAISE(ABORT,'NAV references are append-only'); END''')
    evidence.create_upload_table(conn)
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('v25 迁移后存在无效外键，迁移已停止')


def _migrate_v26(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS scheduled_runs (
        id INTEGER PRIMARY KEY, principal_key_id INTEGER NOT NULL REFERENCES api_keys(id),
        job TEXT NOT NULL, slot TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('running','ready','failed','acked','expired')),
        attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts >= 0),
        activation_id INTEGER REFERENCES policy_activations(id),
        evaluation_id INTEGER REFERENCES policy_evaluations(id), scan_id INTEGER REFERENCES scans(id),
        error_code TEXT, created_at TEXT NOT NULL, finished_at TEXT, acked_at TEXT,
        state TEXT, result TEXT, text TEXT, error TEXT,
        UNIQUE(principal_key_id, job, slot))""")
    conn.execute("""CREATE INDEX IF NOT EXISTS scheduled_runs_acked
                    ON scheduled_runs(principal_key_id, job, slot) WHERE status = 'acked'""")


def _migrate_v27(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS capital_recommendations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL, created_by INTEGER NOT NULL, content_hash TEXT NOT NULL,
        account_scope TEXT GENERATED ALWAYS AS (json_extract(snapshot, '$.account_scope')) VIRTUAL NOT NULL,
        identity TEXT GENERATED ALWAYS AS (json_extract(snapshot, '$.identity')) VIRTUAL NOT NULL
            REFERENCES policy_versions(identity),
        activation_id INTEGER GENERATED ALWAYS AS (json_extract(snapshot, '$.activation_id')) VIRTUAL NOT NULL
            REFERENCES policy_activations(id),
        snapshot TEXT NOT NULL, proposal TEXT NOT NULL, ruling TEXT NOT NULL)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS capital_recommendations_by_scope
                    ON capital_recommendations(account_scope, id)""")
    for event in ('UPDATE', 'DELETE'):
        conn.execute(f'CREATE TRIGGER IF NOT EXISTS capital_recommendations_no_{event.lower()} BEFORE {event}'
                     " ON capital_recommendations BEGIN SELECT RAISE(ABORT, 'capital recommendations are append-only'); END")
    # SQLite REPLACE can remove a conflicting row without firing its DELETE trigger.
    conn.execute("""CREATE TRIGGER IF NOT EXISTS capital_recommendations_no_replace BEFORE INSERT ON capital_recommendations
        WHEN EXISTS (SELECT 1 FROM capital_recommendations WHERE id=NEW.id OR request_id=NEW.request_id)
        BEGIN SELECT RAISE(ABORT, 'capital recommendations are append-only'); END""")


def _migrate_v28(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS capital_decision_tasks (
        id INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
        created_by INTEGER NOT NULL REFERENCES api_keys(id), created_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
        recommendation_id INTEGER REFERENCES capital_recommendations(id), error TEXT,
        calls TEXT NOT NULL)""")


def _migrate_v29(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS capital_simulations (
        recommendation_id INTEGER PRIMARY KEY REFERENCES capital_recommendations(id),
        account_id TEXT REFERENCES account_books(account_id),
        last_date TEXT GENERATED ALWAYS AS (state ->> '$.result.mark.date') VIRTUAL,
        finished INTEGER GENERATED ALWAYS AS (state ->> '$.result.finished') VIRTUAL,
        result TEXT GENERATED ALWAYS AS (state -> '$.result') VIRTUAL,
        error TEXT, state TEXT)""")


def _migrate_v30(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS progress_calls")
    conn.execute("DROP TABLE IF EXISTS research_progress")
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"v30 迁移外键校验失败：{violations[:5]}")


def _migrate_v31(conn: sqlite3.Connection) -> None:
    for table in ("external_reviews", "external_submissions", "external_materials",
                  "external_operations", "external_research", "account_nav_refs"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    dropped = (
        ("reports", ("body_sha256",)),
        ("policy_evaluations", ("input_hash", "result_hash", "capture_context_hash")),
        ("account_analysis_history", ("snapshot_hash",)),
        ("policy_v0_account_openings", ("source_hash",)),
        ("account_source", ("source_sha256",)),
    )
    for table, columns in dropped:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column in existing:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"v31 迁移外键校验失败：{violations[:5]}")


MIGRATIONS = (_migrate_v1, _migrate_v2, _migrate_v3, _migrate_v4, _migrate_v5, _migrate_v6, _migrate_v7, _migrate_v8,
              _migrate_v9, _migrate_v10, _migrate_v11, _migrate_v12, _migrate_v13, _migrate_v14, _migrate_v15, _migrate_v16, _migrate_v17, _migrate_v18, _migrate_v19, _migrate_v20, _migrate_v21, _migrate_v22, _migrate_v23, _migrate_v24, _migrate_v25, _migrate_v26, _migrate_v27, _migrate_v28, _migrate_v29, _migrate_v30, _migrate_v31)


def now() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def _enable_wal(conn: sqlite3.Connection, timeout: float) -> None:
    # Two concurrent migrations can both take a read lock. SQLite returns BUSY immediately
    # on the lock upgrade, without invoking the connection's busy timeout.
    deadline = monotonic() + timeout
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(0.05)


def open(path: Path | None = None, *, read_only: bool = False) -> sqlite3.Connection:
    """Open an existing database at the schema version used by this code."""
    path = (path or DATA / "app.db").resolve()
    if not path.is_file():
        raise RuntimeError(f"数据库不存在：{path}；请先执行显式迁移 python -m a_share_research.db migrate")
    mode = "ro" if read_only else "rw"
    conn = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=30, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA temp_store=MEMORY")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != len(MIGRATIONS):
            raise RuntimeError(f"数据库 schema 版本为 {version}，需要 {len(MIGRATIONS)}；请先执行显式迁移 python -m a_share_research.db migrate")
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if journal_mode.lower() != "wal":
            raise RuntimeError(f"数据库日志模式为 {journal_mode}，需要 wal；请先执行显式迁移 python -m a_share_research.db migrate")
        conn.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        conn.close()
        raise
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Initialize the schema on an autocommit connection with foreign keys off for table rebuilds."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= len(MIGRATIONS):
        return
    conn.executescript(SCHEMA)
    for target, upgrade in enumerate(MIGRATIONS, start=1):
        if version < target:
            # Another process may finish the migration while we wait for the write lock.
            with transaction(conn):
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version < target:
                    upgrade(conn)
                    conn.execute(f"PRAGMA user_version = {target}")
                    version = target


def migrate_database(path: Path | None = None) -> sqlite3.Connection:
    """Initialize or upgrade the database and return an application connection."""
    path = path or DATA / "app.db"
    in_memory = path == Path(":memory:")
    if not in_memory:
        path = path.resolve()
        if path.is_file():
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)) as probe:
                version = probe.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise RuntimeError(f"数据库 schema 版本为 {version}，高于当前支持版本 {len(MIGRATIONS)}；拒绝降级或覆写")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    timeout = 30
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA temp_store=MEMORY")
        if not in_memory:
            _enable_wal(conn, timeout)
        migrate(conn)
        if not in_memory:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()  # table rebuilds can leave a large WAL
        conn.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection, *, immediate: bool = True):
    """Commit every statement inside together, or none (connections are in autocommit mode)."""
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN DEFERRED")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def create_run(conn: sqlite3.Connection, code: str, request_id: str | None = None,
               kind: str = "research", name: str | None = None, status: str = "queued",
               request: dict | None = None) -> int:
    """Insert a queued run; a repeated request_id returns the existing run.

    `request` lands in the same insert, so a run is never visible without the input mode it carries."""
    if request_id:
        row = conn.execute("SELECT id FROM runs WHERE request_id = ?", (request_id,)).fetchone()
        if row:
            return row["id"]
    cur = conn.execute(
        "INSERT INTO runs (request_id, kind, code, name, status, created_at, request) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (request_id, kind, code, name, status, now(),
         json.dumps(request, ensure_ascii=False, sort_keys=True) if request else None),
    )
    return cur.lastrowid


def update_run(conn: sqlite3.Connection, run_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE runs SET {sets} WHERE id = ?", (*fields.values(), run_id))


def log_call(conn, run_id: int, step: str, prompt: str, *, response=None, usage=None,
             seconds=None, error=None, identity=None, base: tuple[int, str] | None = None,
             block: str | None = None) -> int:
    """Record a call; with base=(call id, its full prompt) a tool-loop round stores only its appended messages,
    and a block (the research material) found in what remains is stored once in prompt_blocks."""
    stored, base_id = prompt, None
    if base is not None and (delta := compact_prompt(base[1], prompt)) is not None:
        stored, base_id = delta, base[0]
    stored, block_ref = _cut_block(conn, stored, block)
    cur = conn.execute(
        "INSERT INTO calls (run_id, step, prompt, response, usage, seconds, error, created_at, identity,"
        " prompt_base, prompt_block) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, step, stored, response, json.dumps(usage) if usage is not None else None, seconds, error, now(),
         json.dumps(identity) if identity is not None else None, base_id, block_ref),
    )
    return cur.lastrowid


def _escaped(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _cut_block(conn: sqlite3.Connection, stored: str, block: str | None) -> tuple[str, str | None]:
    if not block:
        return stored, None
    for escaped, form in ((False, block), (True, _escaped(block))):
        if (at := stored.find(form)) >= 0:
            sha = hashlib.sha256(block.encode()).hexdigest()
            conn.execute("INSERT OR IGNORE INTO prompt_blocks (sha256, text) VALUES (?, ?)", (sha, block))
            return stored[:at] + stored[at + len(form):], json.dumps({"sha256": sha, "at": at, "escaped": escaped})
    return stored, None


def expand_prompt(base: str, delta: str) -> str:
    old, extra = json.loads(base), json.loads(delta)
    return json.dumps({"messages": old["messages"] + extra["append"], "tools": extra["tools"]}, ensure_ascii=False)


def compact_prompt(base: str, prompt: str) -> str | None:
    """What a tool-loop payload appends to the previous round's, or None unless expanding it gives prompt exactly."""
    try:
        old, new = json.loads(base), json.loads(prompt)
    except ValueError:
        return None
    if not (isinstance(old, dict) and isinstance(new, dict) and old.keys() == new.keys() == {"messages", "tools"}):
        return None
    # A changed earlier message or a different serialization fails the exact round trip.
    delta = json.dumps({"append": new["messages"][len(old["messages"]):], "tools": new["tools"]}, ensure_ascii=False)
    return delta if expand_prompt(base, delta) == prompt else None


def call_prompt(conn: sqlite3.Connection, call_id: int) -> str:
    """The exact prompt a call sent, rebuilt along its chain of appended rounds and shared blocks.

    Works on databases from before v4/v5 too (the integrity check reads pre-release backups)."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
    select = ", ".join(c if c in columns else f"NULL AS {c}" for c in ("prompt", "prompt_base", "prompt_block"))
    chain = []
    while call_id is not None:
        row = conn.execute(f"SELECT {select} FROM calls WHERE id = ?", (call_id,)).fetchone()
        if row is None:
            raise ValueError(f"调用 {call_id} 不存在")
        text, call_id, ref = row
        if ref is not None:
            ref = json.loads(ref)
            block = conn.execute("SELECT text FROM prompt_blocks WHERE sha256 = ?", (ref["sha256"],)).fetchone()
            if block is None:
                raise ValueError(f"共享块 {ref['sha256']} 不存在")
            form = _escaped(block[0]) if ref["escaped"] else block[0]
            text = text[:ref["at"]] + form + text[ref["at"]:]
        chain.append(text)
    prompt = chain.pop()
    while chain:
        prompt = expand_prompt(prompt, chain.pop())
    return prompt


def save_material(conn, run_id: int, snapshot: dict) -> str:
    """Persist snapshots when their SHA changes; skip serialization and writes on a match."""
    sha = snapshot["sha256"]
    # Avoid serializing and binding the full snapshot on unchanged tool rounds.
    row = conn.execute("SELECT json_extract(identity, '$.material_sha256') FROM runs WHERE id = ?",
                       (run_id,)).fetchone()
    if row is None or row[0] == sha:
        return sha
    text = json.dumps(snapshot, ensure_ascii=False)
    conn.execute(
        "UPDATE runs SET material = ?, identity = json_set(coalesce(identity, '{}'), '$.material_sha256', ?)"
        " WHERE id = ? AND coalesce(json_extract(identity, '$.material_sha256'), '') != ?",
        (text, sha, run_id, sha),
    )
    return sha


def save_report(conn, run_id: int, code: str, name: str, period: str, passed: bool,
                verdict: str | None, body: dict) -> None:
    text = json.dumps(body, ensure_ascii=False)
    conn.execute(
        "INSERT INTO reports (run_id, code, name, period, passed, verdict, body, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, code, name, period, int(passed), verdict, text, now()),
    )


def update_batch(conn: sqlite3.Connection, batch_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE batches SET {sets} WHERE id = ?", (*fields.values(), batch_id))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="管理应用数据库")
    commands = parser.add_subparsers(dest="command", required=True)
    migration = commands.add_parser("migrate", help="显式创建或升级数据库")
    migration.add_argument("--database", type=Path, default=DATA / "app.db")
    path = parser.parse_args(argv).database
    try:
        with closing(migrate_database(path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
    except RuntimeError as exc:
        migration.error(str(exc))
    if version != len(MIGRATIONS):
        migration.error(f"数据库 schema 版本为 {version}，当前代码支持到 {len(MIGRATIONS)}")
    print(json.dumps({"database": str(path), "schema_version": len(MIGRATIONS)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
