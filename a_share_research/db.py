"""SQLite storage: runs, model calls, reports and candidate batches."""

import argparse
from collections.abc import Callable, Mapping
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from typing import cast
from zoneinfo import ZoneInfo

from a_share_research import facts, report

SHANGHAI = ZoneInfo("Asia/Shanghai")
DATA = Path(os.environ.get("DATA_DIR", "data"))  # production keeps data outside the code checkout

SCHEMA_VERSION = 44
REQUIRED_TABLES = frozenset({
    "runs", "calls", "reports", "facts",
    "batches", "scans", "scan_requests",
    "scan_events", "disclosure_checks", "scheduled_runs",
    "sessions", "remembered_devices", "device_sessions", "api_keys",
    "oauth_clients", "oauth_codes", "oauth_tokens", "account_books",
    "account_batches", "account_journal", "account_voids", "account_observations",
    "account_analysis_history", "policy_versions",
    "policy_activations", "policy_evaluations", "fast_admission", "portfolio_analysis_tasks", "capital_decision_tasks", "capital_recommendations",
    "capital_simulations",
})

BASELINE_SCHEMA_V32 = """
CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT UNIQUE,
    kind TEXT NOT NULL DEFAULT 'research',
    code TEXT NOT NULL,
    name TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    step TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    replay_of INTEGER,
    company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL,
    parent_report_id INTEGER GENERATED ALWAYS AS (json_extract(request, '$.parent_report_id')) VIRTUAL,
    is_feedback INTEGER GENERATED ALWAYS AS (json_extract(request, '$.feedback') IS NOT NULL) VIRTUAL,
    batch_id INTEGER GENERATED ALWAYS AS (CASE WHEN request_id GLOB 'batch-[1-9]*-*' AND substr(request_id, 7, instr(substr(request_id, 7), '-') - 1) NOT GLOB '*[^0-9]*' AND substr(request_id, 7 + instr(substr(request_id, 7), '-')) IN (substr(code, 1, 6), substr(code, 1, 6) || '.SH', substr(code, 1, 6) || '.SZ', substr(code, 1, 6) || '.BJ') THEN CAST(substr(request_id, 7, instr(substr(request_id, 7), '-') - 1) AS INTEGER) END) VIRTUAL,
    intent TEXT NOT NULL CHECK (intent IN ('user_question', 'continuation', 'event_review', 'batch_screen', 'discovery_screen', 'blind_second_check', 'capital_followup', 'feedback', 'price', 'diagnostic')),
    request TEXT,
    identity TEXT,
    material TEXT,
    CHECK (intent NOT IN ('blind_second_check', 'batch_screen', 'discovery_screen') OR json_extract(request, '$.holdings_context') IS NULL)
);
CREATE INDEX runs_by_status ON runs(status);
CREATE INDEX runs_by_replay_of ON runs(replay_of);
CREATE TRIGGER runs_replay_of_ai AFTER INSERT ON runs WHEN NEW.identity IS NOT NULL
BEGIN UPDATE runs SET replay_of = json_extract(NEW.identity, '$.replay_of') WHERE id = NEW.id; END;
CREATE TRIGGER runs_replay_of_au AFTER UPDATE OF identity ON runs
BEGIN UPDATE runs SET replay_of = json_extract(NEW.identity, '$.replay_of') WHERE id = NEW.id; END;
CREATE INDEX runs_by_company_id ON runs(company_key, id);
CREATE INDEX runs_by_parent_report ON runs(parent_report_id) WHERE parent_report_id IS NOT NULL;
CREATE INDEX runs_by_batch ON runs(batch_id) WHERE batch_id IS NOT NULL;

CREATE TABLE calls (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    step TEXT NOT NULL,
    usage TEXT,
    seconds REAL,
    error TEXT,
    created_at TEXT NOT NULL,
    identity TEXT,
    prompt_base INTEGER REFERENCES calls(id),
    prompt_block TEXT,
    response TEXT,
    prompt TEXT NOT NULL
);
CREATE INDEX calls_by_run ON calls(run_id);

CREATE TABLE prompt_blocks (
    sha256 TEXT PRIMARY KEY,
    text TEXT NOT NULL
);

CREATE TABLE reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),
    code TEXT NOT NULL,
    name TEXT,
    period TEXT NOT NULL,
    passed INTEGER NOT NULL,
    verdict TEXT,
    created_at TEXT NOT NULL,
    coverage TEXT,
    company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX reports_by_code ON reports(code, created_at);
CREATE INDEX reports_by_code_coverage ON reports(code, coverage);
CREATE TRIGGER reports_coverage_ai AFTER INSERT ON reports
BEGIN UPDATE reports SET coverage = (SELECT MAX(r.period, COALESCE((SELECT MAX(v.key) FROM json_each(r.body, '$.table') t, json_each(t.value, '$.values') v WHERE json_extract(t.value, '$.id') LIKE 'T.%'), '')) FROM reports r WHERE r.id = NEW.id) WHERE id = NEW.id; END;
CREATE TRIGGER reports_coverage_au AFTER UPDATE OF body, period ON reports
BEGIN UPDATE reports SET coverage = (SELECT MAX(r.period, COALESCE((SELECT MAX(v.key) FROM json_each(r.body, '$.table') t, json_each(t.value, '$.values') v WHERE json_extract(t.value, '$.id') LIKE 'T.%'), '')) FROM reports r WHERE r.id = NEW.id) WHERE id = NEW.id; END;
CREATE INDEX reports_by_company_id ON reports(company_key, id);

CREATE TABLE prices (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL UNIQUE REFERENCES runs(id),
    code TEXT NOT NULL,
    name TEXT,
    as_of TEXT NOT NULL,
    expires TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL
);
CREATE INDEX prices_by_code ON prices(code, id);
CREATE INDEX prices_by_company_id ON prices(company_key, id);

CREATE TABLE batches (
    id INTEGER PRIMARY KEY,
    request_id TEXT UNIQUE,
    status TEXT NOT NULL,
    step TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    as_of TEXT,
    rule TEXT NOT NULL,
    universe TEXT,
    groups TEXT NOT NULL DEFAULT '{}',
    h1_meta TEXT,
    frozen_at TEXT,
    entry TEXT,
    marks TEXT,
    coverage TEXT
);

CREATE TABLE scans (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
    requested_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    summary TEXT
);
CREATE UNIQUE INDEX scans_one_active ON scans ((1)) WHERE status IN ('queued','running');

CREATE TABLE scan_requests (
    requester TEXT NOT NULL,
    request_id TEXT NOT NULL,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(requester,request_id)
);
CREATE INDEX scan_requests_by_scan ON scan_requests(scan_id);

CREATE TABLE scan_events (
    id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    code TEXT NOT NULL,
    doc_key TEXT NOT NULL,
    title TEXT NOT NULL,
    announced TEXT NOT NULL,
    url TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('periodic','forecast','major_risk')),
    severity INTEGER NOT NULL,
    detected_at TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('queued_review','deferred','no_card','covered','skipped')),
    run_id INTEGER REFERENCES runs(id),
    company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL,
    UNIQUE(code, doc_key)
);
CREATE INDEX scan_events_scan ON scan_events(scan_id);
CREATE INDEX scan_events_by_company_id ON scan_events(company_key, id);

CREATE TABLE disclosure_checks (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL,
    company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL,
    report_id INTEGER NOT NULL,
    scan_id INTEGER,
    scan_event_id INTEGER,
    item_ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    metric TEXT NOT NULL,
    period TEXT NOT NULL,
    source TEXT NOT NULL,
    source_identity TEXT NOT NULL,
    announced TEXT NOT NULL,
    outcome TEXT NOT NULL,
    direction TEXT,
    reason TEXT,
    checked_at TEXT NOT NULL,
    observed TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    evidence TEXT,
    UNIQUE(report_id,item_ref,source_identity,version)
);
CREATE INDEX disclosure_checks_by_company_report ON disclosure_checks(company_key,report_id);
CREATE TRIGGER disclosure_checks_no_update BEFORE UPDATE ON disclosure_checks
BEGIN SELECT RAISE(ABORT, 'disclosure_checks is append-only'); END;
CREATE TRIGGER disclosure_checks_no_delete BEFORE DELETE ON disclosure_checks
BEGIN SELECT RAISE(ABORT, 'disclosure_checks is append-only'); END;

CREATE TABLE subscriptions (
    code TEXT PRIMARY KEY,
    origin TEXT NOT NULL DEFAULT 'external',
    added_at TEXT NOT NULL,
    last_close REAL,
    last_close_date TEXT,
    company_key TEXT GENERATED ALWAYS AS (CASE WHEN length(code) IN (6, 9) AND substr(code, 1, 6) NOT GLOB '*[^0-9]*' AND (length(code) = 6 OR substr(code, 7) IN ('.SH', '.SZ', '.BJ')) THEN substr(code, 1, 6) END) VIRTUAL NOT NULL
);

CREATE TABLE scheduled_runs (
    id INTEGER PRIMARY KEY,
    principal_key_id INTEGER NOT NULL REFERENCES api_keys(id),
    job TEXT NOT NULL,
    slot TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','ready','failed','acked','expired')),
    attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts >= 0),
    activation_id INTEGER REFERENCES policy_activations(id),
    evaluation_id INTEGER REFERENCES policy_evaluations(id),
    scan_id INTEGER REFERENCES scans(id),
    error_code TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    acked_at TEXT,
    state TEXT,
    result TEXT,
    text TEXT,
    error TEXT,
    UNIQUE(principal_key_id, job, slot)
);
CREATE INDEX scheduled_runs_acked ON scheduled_runs(principal_key_id, job, slot) WHERE status = 'acked';

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
CREATE INDEX sessions_by_expires ON sessions(expires_at);

CREATE TABLE remembered_devices (
    token_hash TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE device_sessions (
    session_hash TEXT PRIMARY KEY,
    device_hash TEXT NOT NULL
);
CREATE INDEX device_sessions_by_device ON device_sessions(device_hash);

CREATE TABLE api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT UNIQUE,
    created_at TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'research' CHECK(role IN ('research','assistant','owner')),
    kind TEXT NOT NULL DEFAULT 'pat' CHECK(kind IN ('pat','oauth')),
    client TEXT REFERENCES oauth_clients(client_id),
    revoked_at TEXT,
    CHECK(kind='pat' AND client IS NULL OR kind='oauth' AND role='assistant' AND token_hash IS NULL AND client IS NOT NULL)
);
CREATE TRIGGER api_keys_role_immutable BEFORE UPDATE OF role ON api_keys WHEN NEW.role != OLD.role
BEGIN SELECT RAISE(ABORT, 'rotate key to change role'); END;

CREATE TABLE oauth_clients (
    client_id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    redirect_uris TEXT NOT NULL
);

CREATE TABLE oauth_codes (
    code_hash TEXT NOT NULL PRIMARY KEY CHECK ( length(code_hash)=64 AND code_hash NOT GLOB '*[^0-9a-f]*'),
    grant_id INTEGER NOT NULL REFERENCES api_keys(id),
    client_id TEXT NOT NULL REFERENCES oauth_clients(client_id),
    expires_at REAL NOT NULL,
    used_at REAL,
    code_challenge TEXT NOT NULL,
    resource TEXT NOT NULL,
    redirect_uri TEXT NOT NULL
);

CREATE TABLE oauth_tokens (
    token_hash TEXT NOT NULL PRIMARY KEY CHECK ( length(token_hash)=64 AND token_hash NOT GLOB '*[^0-9a-f]*'),
    grant_id INTEGER NOT NULL REFERENCES api_keys(id),
    kind TEXT NOT NULL CHECK(kind IN ('access','refresh')),
    expires_at REAL NOT NULL,
    revoked_at TEXT,
    resource TEXT NOT NULL
);

CREATE TABLE account_books (
    account_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 0,
    account_scope TEXT NOT NULL DEFAULT 'real' CHECK (length(account_scope) > 0 AND account_scope = trim(account_scope)),
    is_bound INTEGER NOT NULL DEFAULT 0 CHECK (is_bound IN (0, 1)),
    opened_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    opening_evidence TEXT NOT NULL,
    tolerance TEXT NOT NULL,
    opening TEXT NOT NULL,
    projection TEXT NOT NULL
);
CREATE TRIGGER account_opening_immutable BEFORE UPDATE OF account_id,account_scope,opened_at,opening_evidence,tolerance,opening ON account_books
BEGIN SELECT RAISE(ABORT,'account opening is immutable'); END;
CREATE UNIQUE INDEX account_books_single_bound ON account_books((1)) WHERE is_bound = 1;

CREATE TABLE account_batches (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES account_books(account_id),
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    receipt TEXT NOT NULL,
    request TEXT NOT NULL
);
CREATE UNIQUE INDEX account_posted_request ON account_batches(account_id,request_hash) WHERE status='posted';
CREATE TRIGGER account_batches_no_update BEFORE UPDATE ON account_batches
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;
CREATE TRIGGER account_batches_no_delete BEFORE DELETE ON account_batches
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;

CREATE TABLE account_journal (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES account_books(account_id),
    batch_id INTEGER NOT NULL REFERENCES account_batches(id),
    business_id TEXT NOT NULL,
    company_key TEXT,
    occurred_at TEXT NOT NULL,
    event TEXT NOT NULL
);
CREATE INDEX account_journal_business ON account_journal(account_id,business_id);
CREATE INDEX account_journal_company ON account_journal(company_key,occurred_at);
CREATE TRIGGER account_journal_no_update BEFORE UPDATE ON account_journal
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;
CREATE TRIGGER account_journal_no_delete BEFORE DELETE ON account_journal
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;

CREATE TABLE account_voids (
    event_id INTEGER PRIMARY KEY REFERENCES account_journal(id),
    batch_id INTEGER NOT NULL REFERENCES account_batches(id),
    created_at TEXT NOT NULL
);
CREATE TRIGGER account_voids_no_update BEFORE UPDATE ON account_voids
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;
CREATE TRIGGER account_voids_no_delete BEFORE DELETE ON account_voids
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;

CREATE TABLE account_observations (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    evidence TEXT NOT NULL,
    observation TEXT NOT NULL,
    UNIQUE(account_id,request_hash)
);
CREATE TRIGGER account_observations_no_update BEFORE UPDATE ON account_observations
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;
CREATE TRIGGER account_observations_no_delete BEFORE DELETE ON account_observations
BEGIN SELECT RAISE(ABORT,'account journal is append-only'); END;

CREATE TABLE account_evidence_uploads (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    uploaded_at TEXT NOT NULL,
    key_id INTEGER NOT NULL REFERENCES api_keys(id),
    filename TEXT CHECK(filename IS NULL OR length(filename) BETWEEN 1 AND 200),
    label TEXT CHECK(label IS NULL OR length(label) BETWEEN 1 AND 80)
);
CREATE INDEX account_evidence_uploads_by_key ON account_evidence_uploads(key_id, id);
CREATE TRIGGER account_evidence_uploads_no_update BEFORE UPDATE ON account_evidence_uploads
BEGIN SELECT RAISE(ABORT,'evidence uploads are append-only'); END;
CREATE TRIGGER account_evidence_uploads_no_delete BEFORE DELETE ON account_evidence_uploads
BEGIN SELECT RAISE(ABORT,'evidence uploads are append-only'); END;

CREATE TABLE account_position_books (
    account_id TEXT PRIMARY KEY REFERENCES account_books(account_id),
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    evidence_hashes TEXT NOT NULL,
    basis TEXT NOT NULL,
    projection TEXT NOT NULL
);
CREATE TRIGGER account_position_opening_immutable BEFORE UPDATE OF account_id,created_at,evidence_hashes,basis ON account_position_books
BEGIN SELECT RAISE(ABORT,'position opening is immutable'); END;
CREATE TRIGGER account_position_no_delete BEFORE DELETE ON account_position_books
BEGIN SELECT RAISE(ABORT,'position opening is immutable'); END;

CREATE TABLE account_analysis_history (
    account_id TEXT NOT NULL REFERENCES account_books(account_id),
    cycle_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version >= 0),
    company_key TEXT,
    request_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    actor_key_id INTEGER,
    created_at TEXT NOT NULL,
    evidence_hashes TEXT NOT NULL,
    request TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    PRIMARY KEY(account_id,cycle_id,version),
    UNIQUE(account_id,cycle_id,request_hash)
);
CREATE INDEX account_analysis_company ON account_analysis_history(company_key,account_id,cycle_id,version);
CREATE TRIGGER account_analysis_no_delete BEFORE DELETE ON account_analysis_history
BEGIN SELECT RAISE(ABORT,'analysis history is append-only'); END;
CREATE TRIGGER account_analysis_no_update BEFORE UPDATE ON account_analysis_history
BEGIN SELECT RAISE(ABORT,'analysis history is append-only'); END;

CREATE TABLE policy_versions (
    identity TEXT PRIMARY KEY,
    policy TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    manifest TEXT NOT NULL
);
CREATE TRIGGER policy_versions_no_update BEFORE UPDATE ON policy_versions
BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END;
CREATE TRIGGER policy_versions_no_delete BEFORE DELETE ON policy_versions
BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END;

CREATE TABLE policy_activations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    policy TEXT NOT NULL,
    activated_at TEXT NOT NULL,
    activated_by TEXT NOT NULL,
    identity TEXT NOT NULL,
    request_id TEXT,
    expected_id INTEGER,
    reason TEXT
);
CREATE TRIGGER policy_activations_no_update BEFORE UPDATE ON policy_activations
BEGIN SELECT RAISE(ABORT, 'policy_activations is append-only'); END;
CREATE TRIGGER policy_activations_no_delete BEFORE DELETE ON policy_activations
BEGIN SELECT RAISE(ABORT, 'policy_activations is append-only'); END;
CREATE UNIQUE INDEX policy_activation_request ON policy_activations(activated_by,request_id) WHERE request_id IS NOT NULL;

CREATE TABLE policy_evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity TEXT NOT NULL REFERENCES policy_versions(identity),
    activation_id INTEGER REFERENCES policy_activations(id),
    created_at TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    input TEXT NOT NULL,
    result TEXT NOT NULL,
    capture_context TEXT,
    UNIQUE(created_by,request_id)
);
CREATE TRIGGER policy_evaluations_no_update BEFORE UPDATE ON policy_evaluations
BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END;
CREATE TRIGGER policy_evaluations_no_delete BEFORE DELETE ON policy_evaluations
BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END;

CREATE TABLE capital_decision_tasks (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    created_by INTEGER NOT NULL REFERENCES api_keys(id),
    created_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
    recommendation_id INTEGER REFERENCES capital_recommendations(id),
    error TEXT,
    calls TEXT NOT NULL
);

CREATE TABLE capital_recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    account_scope TEXT GENERATED ALWAYS AS (json_extract(snapshot, '$.account_scope')) VIRTUAL NOT NULL,
    identity TEXT GENERATED ALWAYS AS (json_extract(snapshot, '$.identity')) VIRTUAL NOT NULL REFERENCES policy_versions(identity),
    activation_id INTEGER GENERATED ALWAYS AS (json_extract(snapshot, '$.activation_id')) VIRTUAL NOT NULL REFERENCES policy_activations(id),
    snapshot TEXT NOT NULL,
    proposal TEXT NOT NULL,
    ruling TEXT NOT NULL
);
CREATE INDEX capital_recommendations_by_scope ON capital_recommendations(account_scope, id);
CREATE TRIGGER capital_recommendations_no_update BEFORE UPDATE ON capital_recommendations
BEGIN SELECT RAISE(ABORT, 'capital recommendations are append-only'); END;
CREATE TRIGGER capital_recommendations_no_delete BEFORE DELETE ON capital_recommendations
BEGIN SELECT RAISE(ABORT, 'capital recommendations are append-only'); END;
CREATE TRIGGER capital_recommendations_no_replace BEFORE INSERT ON capital_recommendations WHEN EXISTS (SELECT 1 FROM capital_recommendations WHERE id=NEW.id OR request_id=NEW.request_id)
BEGIN SELECT RAISE(ABORT, 'capital recommendations are append-only'); END;

CREATE TABLE capital_simulations (
    recommendation_id INTEGER PRIMARY KEY REFERENCES capital_recommendations(id),
    account_id TEXT REFERENCES account_books(account_id),
    last_date TEXT GENERATED ALWAYS AS (state ->> '$.result.mark.date') VIRTUAL,
    finished INTEGER GENERATED ALWAYS AS (state ->> '$.result.finished') VIRTUAL,
    result TEXT GENERATED ALWAYS AS (state -> '$.result') VIRTUAL,
    error TEXT,
    state TEXT
);
"""


def _migrate_v33(conn: sqlite3.Connection) -> None:
    """Store the capital task key's scope, close day and ledger version as columns, backfilled from old keys."""
    key = re.compile(r"capital(-base)?:(.+):([0-9]{4}-[0-9]{2}-[0-9]{2})", re.DOTALL)
    version = re.compile(r"#v([1-9][0-9]*)$")

    def parse(row_id: int, request_id: str) -> tuple[str, str, int | None]:
        match = key.fullmatch(request_id)
        if match is None:
            raise RuntimeError(f"v33 迁移无法解析资金键 #{row_id}：{request_id!r}")
        base, scope, close_day = match.groups()
        if not base and (suffix := version.search(scope)) and suffix.start():
            return scope[:suffix.start()], close_day, int(suffix[1])
        return scope, close_day, None

    def add_columns(table: str, columns: dict[str, str]) -> None:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    day = "TEXT CHECK(close_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')"
    ledger = "INTEGER CHECK(ledger_version > 0)"
    add_columns("capital_decision_tasks",
                {"scope": "TEXT CHECK(length(scope) > 0 AND scope = trim(scope))", "close_day": day, "ledger_version": ledger})
    # Recommendations already derive account_scope from their snapshot.
    add_columns("capital_recommendations", {"close_day": day, "ledger_version": ledger})

    tasks = conn.execute("SELECT id, request_id FROM capital_decision_tasks WHERE close_day IS NULL").fetchall()
    conn.executemany("UPDATE capital_decision_tasks SET scope=?, close_day=?, ledger_version=? WHERE id=?",
                     [(*parse(*row), row[0]) for row in tasks])
    recommendations = conn.execute("SELECT id, request_id FROM capital_recommendations WHERE close_day IS NULL").fetchall()
    if recommendations:
        # The append-only trigger is lifted only for this one-time backfill and restored verbatim.
        conn.execute("DROP TRIGGER capital_recommendations_no_update")
        conn.executemany("UPDATE capital_recommendations SET close_day=?, ledger_version=? WHERE id=?",
                         [(*parse(*row)[1:], row[0]) for row in recommendations])
        conn.execute("CREATE TRIGGER capital_recommendations_no_update BEFORE UPDATE ON capital_recommendations\n"
                     "BEGIN SELECT RAISE(ABORT, 'capital recommendations are append-only'); END")

    conn.execute("CREATE INDEX IF NOT EXISTS capital_decision_tasks_by_scope_day"
                 " ON capital_decision_tasks(scope, close_day, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS capital_recommendations_by_scope_day"
                 " ON capital_recommendations(account_scope, close_day, id)")


def _migrate_v34(conn: sqlite3.Connection) -> None:
    """Drop retired prices and subscriptions tables; historical price runs remain in runs."""
    conn.execute("DROP TABLE IF EXISTS prices")
    conn.execute("DROP TABLE IF EXISTS subscriptions")


def _migrate_v35(conn: sqlite3.Connection) -> None:
    """Drop legacy prompt storage and replay triggers; rebuild calls with metadata columns only."""
    conn.execute("DROP TABLE IF EXISTS prompt_blocks")
    conn.execute("DROP TRIGGER IF EXISTS runs_replay_of_ai")
    conn.execute("DROP TRIGGER IF EXISTS runs_replay_of_au")
    if not any(row[1] == "prompt_base" for row in conn.execute("PRAGMA table_info(calls)")):
        return  # Already rebuilt; migrations stay re-entrant.
    # prompt_base is a self-referencing foreign key, so the columns cannot be dropped in place.
    conn.execute("""
        CREATE TABLE calls_new (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            step TEXT NOT NULL,
            usage TEXT,
            seconds REAL,
            error TEXT,
            created_at TEXT NOT NULL,
            identity TEXT
        )
    """)
    conn.execute("INSERT INTO calls_new (id, run_id, step, usage, seconds, error, created_at, identity)"
                 " SELECT id, run_id, step, usage, seconds, error, created_at, identity FROM calls")
    conn.execute("DROP TABLE calls")
    conn.execute("ALTER TABLE calls_new RENAME TO calls")
    conn.execute("CREATE INDEX calls_by_run ON calls(run_id)")
    if violations := conn.execute("PRAGMA foreign_key_check(calls)").fetchall():
        raise RuntimeError(f"v35 迁移 calls 外键校验失败：{len(violations)} 条异常")


def _migrate_v36(conn: sqlite3.Connection) -> None:
    """Keep append-only decisions and parent IDs, not duplicate digests of their JSON."""
    if not any(row[1] == "content_hash" for row in conn.execute("PRAGMA table_info(capital_recommendations)")):
        return
    conn.execute("ALTER TABLE capital_recommendations DROP COLUMN content_hash")
    conn.execute("DROP TRIGGER policy_evaluations_no_update")
    conn.execute("""
        UPDATE policy_evaluations SET input = json_remove(input,
            '$.monitor_evaluation.input_hash', '$.monitor_evaluation.result_hash')
        WHERE json_type(input, '$.monitor_evaluation.input_hash') IS NOT NULL
           OR json_type(input, '$.monitor_evaluation.result_hash') IS NOT NULL
    """)
    conn.execute("CREATE TRIGGER policy_evaluations_no_update BEFORE UPDATE ON policy_evaluations\n"
                 "BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END")
    # A derived receipt now references the parent row directly. REPLACE must not be able to swap it.
    conn.execute("""
        CREATE TRIGGER policy_evaluations_no_replace BEFORE INSERT ON policy_evaluations
        WHEN EXISTS (SELECT 1 FROM policy_evaluations
                     WHERE id=NEW.id OR (created_by=NEW.created_by AND request_id=NEW.request_id))
        BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END
    """)


def _migrate_v37(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS fast_admission (
        kind TEXT PRIMARY KEY NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))""")
    conn.execute("INSERT OR IGNORE INTO fast_admission VALUES ('capital',1)")
    conn.execute("""CREATE VIEW IF NOT EXISTS fast_task_activity AS
        SELECT 'capital' AS kind,id,status FROM capital_decision_tasks WHERE status IN ('queued','running')""")


def _migrate_v38(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS portfolio_analysis_tasks (
        id INTEGER PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES account_books(account_id),
        ledger_version INTEGER NOT NULL,
        created_by INTEGER NOT NULL REFERENCES api_keys(id),
        request_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
        calls TEXT NOT NULL DEFAULT '[]' CHECK(json_type(calls)='array'),
        facts TEXT, body TEXT, error TEXT, completed_at TEXT,
        UNIQUE(created_by,request_id),
        CHECK((status='done') = (facts IS NOT NULL AND body IS NOT NULL AND completed_at IS NOT NULL))
    )""")
    conn.execute("INSERT OR IGNORE INTO fast_admission VALUES ('portfolio',1)")
    view, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='fast_task_activity'").fetchone()
    if 'portfolio_analysis_tasks' in view:
        return  # Recreating the view would move it behind later schema objects.
    conn.execute("DROP VIEW fast_task_activity")
    conn.execute("""CREATE VIEW fast_task_activity AS
        SELECT 'capital' AS kind,id,status FROM capital_decision_tasks WHERE status IN ('queued','running')
        UNION ALL
        SELECT 'portfolio',id,status FROM portfolio_analysis_tasks WHERE status IN ('queued','running')""")


def _migrate_v39(conn: sqlite3.Connection) -> None:
    # Upload metadata only served the retired recent-upload listing; the files and their references stay.
    conn.execute("DROP TABLE IF EXISTS account_evidence_uploads")


def _migrate_v40(conn: sqlite3.Connection) -> None:
    # Stop checks now freeze a receipt only when they alert; drop the quiet ones already stored.
    quiet = ("SELECT id FROM policy_evaluations WHERE capture_context ->> '$.request.action' = 'policy.stop_alert'"
             " AND result ->> '$.status' <> 'alerts'")
    if not conn.execute(quiet).fetchone():
        return
    conn.execute(f"UPDATE scheduled_runs SET evaluation_id=NULL WHERE evaluation_id IN ({quiet})")
    conn.execute("DROP TRIGGER policy_evaluations_no_delete")
    conn.execute(f"DELETE FROM policy_evaluations WHERE id IN ({quiet})")
    conn.execute("CREATE TRIGGER policy_evaluations_no_delete BEFORE DELETE ON policy_evaluations\n"
                 "BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END")


def _migrate_v41(conn: sqlite3.Connection) -> None:
    # The cost book always moved in step with the account book; keep both projections on one row and version.
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='account_position_books'").fetchone():
        return
    for column in ("cost_opened_at", "cost_evidence", "cost_basis", "cost_projection"):
        conn.execute(f"ALTER TABLE account_books ADD COLUMN {column} TEXT")
    if conn.execute("SELECT 1 FROM account_books b JOIN account_position_books p USING(account_id)"
                    " WHERE b.version != p.version").fetchone():
        raise RuntimeError("成本账本与账户版本不一致，不能合并")
    conn.execute("""UPDATE account_books SET cost_opened_at=p.created_at, cost_evidence=p.evidence_hashes,
                        cost_basis=p.basis, cost_projection=p.projection
                    FROM account_position_books p WHERE p.account_id=account_books.account_id""")
    conn.execute("DROP TABLE account_position_books")
    conn.execute("""CREATE TRIGGER account_cost_opening_immutable
        BEFORE UPDATE OF cost_opened_at,cost_evidence,cost_basis ON account_books WHEN OLD.cost_basis IS NOT NULL
        BEGIN SELECT RAISE(ABORT,'position opening is immutable'); END""")
    conn.execute("""CREATE TRIGGER account_cost_opening_no_delete
        BEFORE DELETE ON account_books WHEN OLD.cost_basis IS NOT NULL
        BEGIN SELECT RAISE(ABORT,'position opening is immutable'); END""")


def _migrate_v42(conn: sqlite3.Connection) -> None:
    # Receipts compare their frozen source with live watermarks. Since v41 the single account version covers
    # costs too, and every stored cost version equals its account version, so dropping it loses nothing.
    retired = "json_type(capture_context, '$.source.position_version') IS NOT NULL"
    if conn.execute(f"SELECT 1 FROM policy_evaluations WHERE {retired}"
                    " AND capture_context ->> '$.source.position_version' IS NOT capture_context ->> '$.source.account_version'"
                    ).fetchone():
        raise RuntimeError("评估回执的成本版本与账户版本不一致")
    if not conn.execute(f"SELECT 1 FROM policy_evaluations WHERE {retired}").fetchone():
        return
    conn.execute("DROP TRIGGER policy_evaluations_no_update")
    conn.execute(f"UPDATE policy_evaluations SET capture_context=json_remove(capture_context, '$.source.position_version')"
                 f" WHERE {retired}")
    conn.execute("CREATE TRIGGER policy_evaluations_no_update BEFORE UPDATE ON policy_evaluations\n"
                 "BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END")


def _migrate_v43(conn: sqlite3.Connection) -> None:
    # Scan deliveries copied the whole scan summary already kept in scans; keep only the reference.
    copied = "job='advisor_scan' AND json_type(result, '$.scan') IS NOT NULL"
    if conn.execute(f"SELECT 1 FROM scheduled_runs WHERE {copied} AND result ->> '$.scan.id' IS NOT scan_id").fetchone():
        raise RuntimeError("扫描推送记录与扫描编号不一致")
    conn.execute(f"UPDATE scheduled_runs SET result=json_remove(result, '$.scan') WHERE {copied}")
    # Rows of retired jobs are no longer served or replayed.
    conn.execute("DELETE FROM scheduled_runs WHERE job IN ('benchmark','judgment_scoring','monthly_status','monthly_submit')")


def _migrate_v44(conn: sqlite3.Connection) -> None:
    # Reports and finished runs each copied the same tables, series and disclosure pages. Keep one row per
    # distinct value and a reference in its place. SQL can no longer read the table, so save_report computes coverage.
    conn.execute("CREATE TABLE IF NOT EXISTS facts (sha256 TEXT PRIMARY KEY, data BLOB NOT NULL)")
    conn.execute("CREATE TRIGGER IF NOT EXISTS facts_no_update BEFORE UPDATE ON facts\n"
                 "BEGIN SELECT RAISE(ABORT, 'facts are immutable'); END")
    conn.execute("DROP TRIGGER IF EXISTS reports_coverage_ai")
    conn.execute("DROP TRIGGER IF EXISTS reports_coverage_au")
    reports = conn.execute("SELECT id FROM reports ORDER BY id").fetchall()
    for (report_id,) in reports:
        text = conn.execute("SELECT body FROM reports WHERE id = ?", (report_id,)).fetchone()[0]
        body = facts.unpack_report(conn, json.loads(text))
        packed = facts.pack_report(conn, body)
        if json.dumps(facts.unpack_report(conn, packed)) != json.dumps(body):
            raise RuntimeError(f"报告 {report_id} 分离事实后无法还原")
        conn.execute("UPDATE reports SET body = ? WHERE id = ?", (json.dumps(packed, ensure_ascii=False), report_id))
    runs = conn.execute("SELECT id FROM runs WHERE status IN ('done', 'failed')"
                        " AND json_type(material, '$.data') = 'object' ORDER BY id").fetchall()
    for (run_id,) in runs:
        text = conn.execute("SELECT material FROM runs WHERE id = ?", (run_id,)).fetchone()[0]
        snapshot = facts.load_material(conn, text)
        packed = json.dumps(facts.pack_material(conn, snapshot), ensure_ascii=False)
        if json.dumps(facts.load_material(conn, packed)) != json.dumps(snapshot):
            raise RuntimeError(f"任务 {run_id} 分离事实后无法还原")
        conn.execute("UPDATE runs SET material = ? WHERE id = ?", (packed, run_id))


POST_BASELINE_MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    _migrate_v33, _migrate_v34, _migrate_v35, _migrate_v36, _migrate_v37, _migrate_v38, _migrate_v39,
    _migrate_v40, _migrate_v41, _migrate_v42, _migrate_v43, _migrate_v44,
)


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


def journal_mode(conn: sqlite3.Connection) -> str:
    return conn.execute("PRAGMA journal_mode").fetchone()[0].lower()


@contextmanager
def _connection_setup(database, *, uri=False, timeout=30):
    conn = sqlite3.connect(database, uri=uri, timeout=timeout, isolation_level=None, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA temp_store=MEMORY")
        yield conn
        conn.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        conn.close()
        raise


def open(path: Path | None = None, *, read_only: bool = False, timeout: float = 30) -> sqlite3.Connection:
    """Open an existing database at the schema version used by this code."""
    path = (path or DATA / "app.db").resolve()
    if not path.is_file():
        raise RuntimeError(f"数据库不存在：{path}；请先执行显式迁移 python -m a_share_research.db migrate")
    mode = "ro" if read_only else "rw"
    with _connection_setup(f"{path.as_uri()}?mode={mode}", uri=True, timeout=timeout) as conn:
        version = _schema_version(conn)
        if version != SCHEMA_VERSION:
            raise RuntimeError(f"数据库 schema 版本为 {version}，需要 {SCHEMA_VERSION}；请先执行显式迁移 python -m a_share_research.db migrate")
        journal = journal_mode(conn)
        if journal != "wal":
            raise RuntimeError(f"数据库日志模式为 {journal}，需要 wal；请先执行显式迁移 python -m a_share_research.db migrate")
    return conn


def _schema_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if 0 < version < 32:
        raise RuntimeError(f"数据库 schema 版本为 {version}，低于受支持的 v32 基线")
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"数据库 schema 版本为 {version}，高于当前支持版本 {SCHEMA_VERSION}；拒绝降级或覆写")
    return version


def check_migratable(conn: sqlite3.Connection) -> int:
    """Check a database before release migration: any initialized version from the v32 baseline up to SCHEMA_VERSION."""
    version = _schema_version(conn)
    if version == 0:
        raise RuntimeError("数据库 schema 版本为 0，尚未初始化")
    return version


def check_ready(conn: sqlite3.Connection) -> int:
    """Check the version, exact application table inventory and readable schema columns."""
    version = _schema_version(conn)
    if version != SCHEMA_VERSION:
        raise RuntimeError(f"数据库 schema 版本为 {version}，需要 {SCHEMA_VERSION}")
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'")}
    if tables != REQUIRED_TABLES:
        raise RuntimeError(f"数据库基线表不匹配：缺少 {sorted(REQUIRED_TABLES - tables)}，多出 {sorted(tables - REQUIRED_TABLES)}")
    for query in ("SELECT intent FROM runs",
                  "SELECT id,run_id,step,usage,seconds,error,created_at,identity FROM calls",
                  "SELECT sha256,data FROM facts",
                  "SELECT groups,h1_meta FROM batches",
                  "SELECT is_bound,account_scope,cost_basis,cost_projection FROM account_books",
                  "SELECT account_id,cycle_id,version,snapshot FROM account_analysis_history",
                  "SELECT capture_context FROM policy_evaluations",
                  "SELECT role,kind,client,revoked_at,token_hash FROM api_keys",
                  "SELECT scope,close_day,ledger_version FROM capital_decision_tasks",
                  "SELECT kind,id,status FROM fast_task_activity",
                  "SELECT close_day,ledger_version FROM capital_recommendations"):
        conn.execute(query + " LIMIT 1").fetchone()
    return version


def migrate(conn: sqlite3.Connection) -> None:
    """Install the baseline and any subsequent revisions atomically under one writer lock."""
    with transaction(conn):
        start_version = version = _schema_version(conn)
        if version == 0:
            # executescript commits an existing transaction. Split only at complete SQL
            # statements so trigger bodies stay intact and concurrent creators serialize.
            statement = ""
            for line in BASELINE_SCHEMA_V32.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            version = 32
            conn.execute("PRAGMA user_version = 32")
        for target, upgrade in enumerate(POST_BASELINE_MIGRATIONS, start=33):
            if version < target:
                upgrade(conn)
                conn.execute(f"PRAGMA user_version = {target}")
        check_ready(conn)
    if 0 < start_version < 44:
        # Reclaim the duplicated evidence once; VACUUM cannot run inside the migration transaction.
        conn.execute("VACUUM")


def migrate_database(path: Path | None = None) -> sqlite3.Connection:
    """Initialize or upgrade the database and return an application connection."""
    path = path or DATA / "app.db"
    in_memory = path == Path(":memory:")
    if not in_memory:
        path = path.resolve()
        if path.is_file():
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)) as probe:
                _schema_version(probe)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _connection_setup(path) as conn:
        if not in_memory:
            _enable_wal(conn, 30)
        migrate(conn)
        # Nearly every run is done. Without statistics the planner picks the status index and
        # walks all finished runs once per company, so refresh them at each release.
        conn.execute("ANALYZE")
        if not in_memory:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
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
               *, intent: str = "user_question", payload: dict | None = None, name: str | None = None,
               status: str = "queued", created_at: str | None = None) -> int:
    """Insert a queued run; a repeated request_id returns the existing run.

    `request` lands in the same insert, so a run is never visible without the input mode it carries."""
    row = conn.execute(
        "INSERT INTO runs (request_id, kind, code, name, status, created_at, intent, request)"
        " VALUES (?, 'research', ?, ?, ?, ?, ?, ?) ON CONFLICT(request_id) DO NOTHING RETURNING id",
        (request_id, code, name, status, created_at or now(), intent,
         json.dumps(payload if payload is not None else {}, ensure_ascii=False, sort_keys=True)),
    ).fetchone()
    if row is None:
        row = conn.execute("SELECT id FROM runs WHERE request_id=?", (request_id,)).fetchone()
    return row[0]


def update_run(conn: sqlite3.Connection, run_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE runs SET {sets} WHERE id = ?", (*fields.values(), run_id))


AUTO_RESUME_ERROR = "服务重启后自动恢复"


def recover_runs(conn: sqlite3.Connection, kind: str) -> None:
    """Requeue an interrupted request once, within the lane's recovery transaction."""
    rows = conn.execute("SELECT id, error FROM runs WHERE status='running' "
                        "AND request_id IS NOT NULL AND kind=?", (kind,)).fetchall()
    for run_id, error in rows:
        if error == AUTO_RESUME_ERROR:
            update_run(conn, run_id, status="failed", step=None, finished_at=now(),
                       error="研究中断（已自动恢复仍未完成，请重新开始）")
        else:
            update_run(conn, run_id, status="queued", step="resumed", finished_at=None, error=AUTO_RESUME_ERROR)


def claim_run(conn: sqlite3.Connection, kind: str = "research") -> sqlite3.Row | None:
    if kind != "research":
        return None
    return conn.execute("""
        UPDATE runs SET status='running', started_at=COALESCE(started_at, ?)
        WHERE id = (
            SELECT id FROM runs WHERE status='queued' AND request_id IS NOT NULL AND kind=?
            ORDER BY id LIMIT 1
        ) AND status='queued'
        RETURNING id, kind
    """, (now(), kind)).fetchone()


def log_call(conn, run_id: int, step: str, *, usage=None, seconds=None, error=None, identity=None) -> int:
    """Record one model call's usage and audit metadata; full transcripts live under DATA_DIR/sessions/."""
    cur = conn.execute(
        "INSERT INTO calls (run_id, step, usage, seconds, error, created_at, identity)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, step, json.dumps(usage) if usage is not None else None, seconds, error, now(),
         json.dumps(identity) if identity is not None else None),
    )
    return cur.lastrowid


def save_material(conn, run_id: int, snapshot: dict) -> None:
    """Persist the latest material snapshot on the run row; pack it first once the run is finished."""
    conn.execute("UPDATE runs SET material = ? WHERE id = ?",
                 (json.dumps(snapshot, ensure_ascii=False), run_id))


def save_report(conn, run_id: int, code: str, name: str, period: str, passed: bool,
                verdict: str | None, body: Mapping[str, object]) -> None:
    report.validate(body)
    text = json.dumps(facts.pack_report(conn, dict(body)), ensure_ascii=False, allow_nan=False)
    table = cast("list[report.TableRow]", body.get("table", []))
    conn.execute(
        "INSERT INTO reports (run_id, code, name, period, passed, verdict, coverage, body, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, code, name, period, int(passed), verdict, report.coverage(period, table), text, now()),
    )


def update_batch(conn: sqlite3.Connection, batch_id: int, **fields) -> None:
    mutable = {"status", "step", "error", "updated_at", "as_of", "rule", "universe", "groups",
               "h1_meta", "frozen_at", "entry", "marks", "coverage"}
    if unknown := fields.keys() - mutable:
        raise ValueError(f"schema v{SCHEMA_VERSION} 不支持更新批次字段 {sorted(unknown)}")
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
            version = check_ready(conn)
    except RuntimeError as exc:
        migration.error(str(exc))
    print(json.dumps({"database": str(path), "schema_version": version}, ensure_ascii=False))


if __name__ == "__main__":
    main()
