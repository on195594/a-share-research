"""SQLite storage: runs, model calls, reports and candidate batches."""

import argparse
from collections.abc import Callable, Mapping
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from typing import cast

from a_share_research import facts, report
from a_share_research.core.market_data import SHANGHAI

DATA = Path(os.environ.get("DATA_DIR", "data"))  # production keeps data outside the code checkout

BASELINE_VERSION = 44
SCHEMA_VERSION = 55
REQUIRED_TABLES = frozenset({
    "runs", "calls", "reports", "facts",
    "batches", "scans", "scan_requests",
    "scan_events", "disclosure_checks", "scheduled_runs",
    "sessions", "remembered_devices", "device_sessions", "api_keys",
    "oauth_clients", "oauth_codes", "oauth_tokens", "account_books",
    "account_batches", "account_journal", "account_voids", "account_observations",
    "account_analysis_history", "account_cycle_reviews", "policy_versions",
    "policy_activations", "policy_evaluations", "fast_admission", "portfolio_analysis_tasks", "capital_decision_tasks", "capital_recommendations",
    "capital_corrections", "capital_responses", "capital_simulations", "capital_order_checks", "review_deliveries", "discovery_candidates", "discovery_days",
})

BASELINE_SCHEMA = """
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
    identity TEXT
);
CREATE INDEX calls_by_run ON calls(run_id);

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
CREATE INDEX reports_by_company_id ON reports(company_key, id);

-- Reports and finished runs reference each distinct table, series and disclosure page here.
CREATE TABLE facts (
    sha256 TEXT PRIMARY KEY,
    data BLOB NOT NULL
);
CREATE TRIGGER facts_no_update BEFORE UPDATE ON facts
BEGIN SELECT RAISE(ABORT, 'facts are immutable'); END;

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
    projection TEXT NOT NULL,
    cost_opened_at TEXT,
    cost_evidence TEXT,
    cost_basis TEXT,
    cost_projection TEXT
);
CREATE TRIGGER account_opening_immutable BEFORE UPDATE OF account_id,account_scope,opened_at,opening_evidence,tolerance,opening ON account_books
BEGIN SELECT RAISE(ABORT,'account opening is immutable'); END;
CREATE TRIGGER account_cost_opening_immutable BEFORE UPDATE OF cost_opened_at,cost_evidence,cost_basis ON account_books WHEN OLD.cost_basis IS NOT NULL
BEGIN SELECT RAISE(ABORT,'position opening is immutable'); END;
CREATE TRIGGER account_cost_opening_no_delete BEFORE DELETE ON account_books WHEN OLD.cost_basis IS NOT NULL
BEGIN SELECT RAISE(ABORT,'position opening is immutable'); END;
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
CREATE TRIGGER policy_evaluations_no_replace BEFORE INSERT ON policy_evaluations WHEN EXISTS (SELECT 1 FROM policy_evaluations WHERE id=NEW.id OR (created_by=NEW.created_by AND request_id=NEW.request_id))
BEGIN SELECT RAISE(ABORT, 'policy records are append-only'); END;

CREATE TABLE capital_decision_tasks (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    created_by INTEGER NOT NULL REFERENCES api_keys(id),
    created_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
    recommendation_id INTEGER REFERENCES capital_recommendations(id),
    error TEXT,
    calls TEXT NOT NULL,
    scope TEXT CHECK(length(scope) > 0 AND scope = trim(scope)),
    close_day TEXT CHECK(close_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    ledger_version INTEGER CHECK(ledger_version > 0)
);
CREATE INDEX capital_decision_tasks_by_scope_day ON capital_decision_tasks(scope, close_day, id);

CREATE TABLE capital_recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    account_scope TEXT GENERATED ALWAYS AS (json_extract(snapshot, '$.account_scope')) VIRTUAL NOT NULL,
    identity TEXT GENERATED ALWAYS AS (json_extract(snapshot, '$.identity')) VIRTUAL NOT NULL REFERENCES policy_versions(identity),
    activation_id INTEGER GENERATED ALWAYS AS (json_extract(snapshot, '$.activation_id')) VIRTUAL NOT NULL REFERENCES policy_activations(id),
    snapshot TEXT NOT NULL,
    proposal TEXT NOT NULL,
    ruling TEXT NOT NULL,
    close_day TEXT CHECK(close_day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    ledger_version INTEGER CHECK(ledger_version > 0)
);
CREATE INDEX capital_recommendations_by_scope ON capital_recommendations(account_scope, id);
CREATE INDEX capital_recommendations_by_scope_day ON capital_recommendations(account_scope, close_day, id);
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

CREATE TABLE portfolio_analysis_tasks (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES account_books(account_id),
    ledger_version INTEGER NOT NULL,
    created_by INTEGER NOT NULL REFERENCES api_keys(id),
    request_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
    calls TEXT NOT NULL DEFAULT '[]' CHECK(json_type(calls)='array'),
    facts TEXT,
    body TEXT,
    error TEXT,
    completed_at TEXT,
    UNIQUE(created_by,request_id),
    CHECK((status='done') = (facts IS NOT NULL AND body IS NOT NULL AND completed_at IS NOT NULL))
);

CREATE TABLE fast_admission (
    kind TEXT PRIMARY KEY NOT NULL,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
);
INSERT INTO fast_admission VALUES ('capital',1), ('portfolio',1);
CREATE VIEW fast_task_activity AS
SELECT 'capital' AS kind,id,status FROM capital_decision_tasks WHERE status IN ('queued','running')
UNION ALL
SELECT 'portfolio',id,status FROM portfolio_analysis_tasks WHERE status IN ('queued','running');
"""

# Append one function per later schema version; the first upgrades BASELINE_VERSION to BASELINE_VERSION + 1.
def _add_analysis_question(conn: sqlite3.Connection) -> None:
    """v45: what the holder asked of one portfolio analysis; NULL for a general review."""
    conn.execute("ALTER TABLE portfolio_analysis_tasks ADD COLUMN question TEXT")


def _index_scan_observations(conn: sqlite3.Connection) -> None:
    """v46: keep each scan's small observations beside the index key; its summary is mostly frozen company cards."""
    # SQLite never reads a bare json_extract from an index because the value carries a JSON subtype; CAST drops it.
    conn.execute("""CREATE INDEX scans_observations ON scans(
        id, status, requested_at, started_at, finished_at, error,
        CAST(json_extract(summary, '$.closes', '$.failures', '$.check_failures', '$.coverage_gaps', '$.scope',
                          '$.announcements_succeeded', '$.checks_succeeded', '$.price_deferred') AS TEXT))""")


def _index_scan_label_calls(conn: sqlite3.Connection) -> None:
    """v47: the usage page counts each scan's labelling requests without parsing its summary."""
    conn.execute("""CREATE INDEX scans_label_calls ON scans(
        id, requested_at, started_at, finished_at, CAST(json_extract(summary, '$.label_calls') AS TEXT))""")


def _add_cycle_reviews(conn: sqlite3.Connection) -> None:
    """v48: the owner's review of each closed holding cycle, corrected only by appending a version."""
    conn.execute("""CREATE TABLE account_cycle_reviews (
        account_id TEXT NOT NULL REFERENCES account_books(account_id),
        cycle_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version > 0),
        company_key TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        actor_key_id INTEGER,
        created_at TEXT NOT NULL,
        review TEXT NOT NULL,
        PRIMARY KEY(account_id, cycle_id, version))""")
    for action in ('UPDATE', 'DELETE'):
        conn.execute(f"""CREATE TRIGGER account_cycle_reviews_no_{action.lower()} BEFORE {action} ON account_cycle_reviews
            BEGIN SELECT RAISE(ABORT,'cycle reviews are append-only'); END""")


def _add_capital_corrections(conn: sqlite3.Connection) -> None:
    """v49: the owner's correction of a frozen decision. Both decisions stay as they were; this links them and says why."""
    conn.execute("""CREATE TABLE capital_corrections (
        recommendation_id INTEGER PRIMARY KEY REFERENCES capital_recommendations(id),
        corrects_id INTEGER NOT NULL UNIQUE REFERENCES capital_recommendations(id),
        reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
        created_by INTEGER NOT NULL REFERENCES api_keys(id),
        created_at TEXT NOT NULL,
        CHECK(corrects_id < recommendation_id))""")
    for action in ('UPDATE', 'DELETE'):
        conn.execute(f"""CREATE TRIGGER capital_corrections_no_{action.lower()} BEFORE {action} ON capital_corrections
            BEGIN SELECT RAISE(ABORT,'capital corrections are append-only'); END""")


def _add_review_deliveries_and_discovery(conn: sqlite3.Connection) -> None:
    """v50: which automatic reviews the owner has been told about, and what new-company discovery found."""
    conn.execute("""CREATE TABLE review_deliveries (
        run_id INTEGER PRIMARY KEY REFERENCES runs(id),
        scheduled_run_id INTEGER REFERENCES scheduled_runs(id),
        delivered_at TEXT NOT NULL)""")
    # Told means a delivered scan listed it. Everything else stays owed: a repeated line costs less than a lost one.
    # Scans before the first receipt were sent by the job this one replaced; their reviews all have newer reports.
    conn.execute("""INSERT OR IGNORE INTO review_deliveries(run_id, delivered_at)
        SELECT json_extract(n.value, '$.run_id'), told.at
        FROM (SELECT max(scan_id) AS scan, max(acked_at) AS at FROM scheduled_runs
              WHERE job IN ('closing','advisor_scan') AND status='acked') told
        JOIN scans s ON s.id <= told.scan, json_each(s.summary, '$.notify') n
        WHERE json_extract(n.value, '$.run_id') IN (SELECT id FROM runs)""")
    conn.execute("""INSERT OR IGNORE INTO review_deliveries(run_id, scheduled_run_id, delivered_at)
        SELECT CAST(j.value AS INTEGER), d.id, d.acked_at FROM scheduled_runs d, json_each(d.state, '$.reviews') j
        WHERE d.job='closing' AND d.status='acked'""")
    # One row per disclosure judged: its signal, or none. Who still waits for research is derived, never stored.
    conn.execute("""CREATE TABLE discovery_candidates (
        code TEXT NOT NULL,
        source TEXT NOT NULL CHECK(source IN ('forecast','express','periodic')),
        period TEXT NOT NULL,
        announced TEXT NOT NULL,
        revision TEXT NOT NULL,
        signal TEXT CHECK(signal IS NULL OR json_valid(signal)),
        first_seen TEXT NOT NULL,
        PRIMARY KEY(code, source, period, announced))""")
    conn.execute("""CREATE TABLE discovery_days (
        day TEXT PRIMARY KEY,
        checks INTEGER NOT NULL,
        failures INTEGER NOT NULL,
        disclosed TEXT NOT NULL CHECK(json_valid(disclosed)),
        checked_at TEXT NOT NULL)""")


def _add_capital_responses(conn: sqlite3.Connection) -> None:
    """v51: append-only owner responses to capital change recommendations, never read by models or scoring."""
    conn.execute("""CREATE TABLE capital_responses (
        id INTEGER PRIMARY KEY,
        recommendation_id INTEGER NOT NULL REFERENCES capital_recommendations(id),
        response TEXT NOT NULL CHECK(response IN ('followed', 'waiting', 'disagreed', 'missed')),
        note TEXT CHECK(note IS NULL OR (length(trim(note)) > 0 AND length(note) <= 300)),
        created_by INTEGER NOT NULL REFERENCES api_keys(id),
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX capital_responses_by_rec ON capital_responses(recommendation_id, id)")
    for action in ('UPDATE', 'DELETE'):
        conn.execute(f"""CREATE TRIGGER capital_responses_no_{action.lower()} BEFORE {action} ON capital_responses
            BEGIN SELECT RAISE(ABORT,'capital responses are append-only'); END""")


def _add_stop_acknowledgements(conn: sqlite3.Connection) -> None:
    """v52: append-only first-tier stop acknowledgements for display and alert delivery only."""
    conn.execute("""CREATE TABLE stop_acknowledgements (
        id INTEGER PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES account_books(account_id),
        cycle_id TEXT NOT NULL,
        code TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('acknowledged', 'withdrawn')),
        stop_price TEXT NOT NULL,
        reason TEXT CHECK((status = 'acknowledged' AND reason IS NOT NULL AND length(trim(reason)) > 0 AND length(reason) <= 300)
                          OR (status = 'withdrawn' AND (reason IS NULL OR (length(trim(reason)) > 0 AND length(reason) <= 300)))),
        review_on TEXT CHECK((status = 'acknowledged' AND review_on IS NOT NULL) OR (status = 'withdrawn' AND review_on IS NULL)),
        recheck_price TEXT CHECK(status = 'acknowledged' OR recheck_price IS NULL),
        created_by INTEGER NOT NULL REFERENCES api_keys(id),
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX stop_acknowledgements_by_cycle ON stop_acknowledgements(account_id, cycle_id, id)")
    conn.execute("CREATE INDEX stop_acknowledgements_by_code ON stop_acknowledgements(account_id, code, id)")
    for action in ('UPDATE', 'DELETE'):
        conn.execute(f"""CREATE TRIGGER stop_acknowledgements_no_{action.lower()} BEFORE {action} ON stop_acknowledgements
            BEGIN SELECT RAISE(ABORT,'stop acknowledgements are append-only'); END""")


def _reuse_alerts_and_drop_followed(conn: sqlite3.Connection) -> None:
    """v53: holding through a stop is an ordinary cycle alert, and trades that followed advice are in the ledger."""
    for table in ('stop_acknowledgements', 'capital_responses'):
        if conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
            raise RuntimeError(f'{table} 已有记录，不能直接改表')
        conn.execute(f'DROP TABLE {table}')
    conn.execute("""CREATE TABLE capital_responses (
        id INTEGER PRIMARY KEY,
        recommendation_id INTEGER NOT NULL REFERENCES capital_recommendations(id),
        response TEXT NOT NULL CHECK(response IN ('waiting', 'disagreed', 'missed')),
        note TEXT CHECK(note IS NULL OR (length(trim(note)) > 0 AND length(note) <= 300)),
        created_by INTEGER NOT NULL REFERENCES api_keys(id),
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX capital_responses_by_rec ON capital_responses(recommendation_id, id)")
    for action in ('UPDATE', 'DELETE'):
        conn.execute(f"""CREATE TRIGGER capital_responses_no_{action.lower()} BEFORE {action} ON capital_responses
            BEGIN SELECT RAISE(ABORT,'capital responses are append-only'); END""")


def _add_order_checks(conn: sqlite3.Connection) -> None:
    """v54: current order clearance is not part of the frozen ruling or simulated fills."""
    conn.execute("""CREATE TABLE capital_order_checks (
        recommendation_id INTEGER PRIMARY KEY REFERENCES capital_recommendations(id) ON DELETE CASCADE,
        checked_at TEXT NOT NULL,
        calendars TEXT NOT NULL CHECK(json_type(calendars) = 'object'))""")


def _scope_capital_responses(conn: sqlite3.Connection) -> None:
    """v55: preserve earlier responses verbatim; they never identified a security."""
    conn.execute("""CREATE TABLE scoped_responses (
        id INTEGER PRIMARY KEY,
        recommendation_id INTEGER NOT NULL REFERENCES capital_recommendations(id),
        code TEXT CHECK(code GLOB '[0-9][0-9][0-9][0-9][0-9][0-9]'),
        response TEXT NOT NULL CHECK(response IN ('waiting', 'disagreed', 'missed', 'other')),
        note TEXT CHECK(note IS NULL OR (length(trim(note)) > 0 AND length(note) <= 300)),
        created_by INTEGER NOT NULL REFERENCES api_keys(id),
        created_at TEXT NOT NULL,
        CHECK(response != 'other' OR note IS NOT NULL))""")
    conn.execute("""INSERT INTO scoped_responses(id, recommendation_id, response, note, created_by, created_at)
                    SELECT id, recommendation_id, response, note, created_by, created_at FROM capital_responses""")
    conn.execute("DROP TABLE capital_responses")
    conn.execute("ALTER TABLE scoped_responses RENAME TO capital_responses")
    conn.execute("CREATE INDEX capital_responses_by_rec ON capital_responses(recommendation_id, code, id)")
    conn.execute("""CREATE TRIGGER capital_responses_require_code BEFORE INSERT ON capital_responses
                    WHEN NEW.code IS NULL BEGIN SELECT RAISE(ABORT,'missing response code'); END""")
    for action in ('UPDATE', 'DELETE'):
        conn.execute(f"""CREATE TRIGGER capital_responses_no_{action.lower()} BEFORE {action} ON capital_responses
            BEGIN SELECT RAISE(ABORT,'capital responses are append-only'); END""")


POST_BASELINE_MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    _add_analysis_question, _index_scan_observations, _index_scan_label_calls, _add_cycle_reviews,
    _add_capital_corrections, _add_review_deliveries_and_discovery, _add_capital_responses,
    _add_stop_acknowledgements, _reuse_alerts_and_drop_followed, _add_order_checks, _scope_capital_responses)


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


def probe(path: Path | str, *, timeout: float = 5) -> sqlite3.Connection:
    """Open an existing file read-only without requiring this code's schema, for backups, release checks and offline scripts."""
    uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _schema_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if 0 < version < BASELINE_VERSION:
        raise RuntimeError(f"数据库 schema 版本为 {version}，低于受支持的 v{BASELINE_VERSION} 基线")
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"数据库 schema 版本为 {version}，高于当前支持版本 {SCHEMA_VERSION}；拒绝降级或覆写")
    return version


def check_migratable(conn: sqlite3.Connection) -> int:
    """Check a database before release migration: any version from the baseline up to SCHEMA_VERSION."""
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
                  "SELECT account_id,cycle_id,version,review FROM account_cycle_reviews",
                  "SELECT capture_context FROM policy_evaluations",
                  "SELECT role,kind,client,revoked_at,token_hash FROM api_keys",
                  "SELECT scope,close_day,ledger_version FROM capital_decision_tasks",
                  "SELECT question FROM portfolio_analysis_tasks",
                  "SELECT kind,id,status FROM fast_task_activity",
                  "SELECT close_day,ledger_version FROM capital_recommendations",
                  "SELECT recommendation_id,checked_at,calendars FROM capital_order_checks",
                  "SELECT recommendation_id,code,response,note,created_by,created_at FROM capital_responses",):
        conn.execute(query + " LIMIT 1").fetchone()
    return version


def migrate(conn: sqlite3.Connection) -> None:
    """Install the baseline and any subsequent revisions atomically under one writer lock."""
    with transaction(conn):
        version = _schema_version(conn)
        if version == 0:
            # executescript commits an existing transaction. Split only at complete SQL
            # statements so trigger bodies stay intact and concurrent creators serialize.
            statement = ""
            for line in BASELINE_SCHEMA.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            version = BASELINE_VERSION
            conn.execute(f"PRAGMA user_version = {version}")
        for target, upgrade in enumerate(POST_BASELINE_MIGRATIONS, start=BASELINE_VERSION + 1):
            if version < target:
                upgrade(conn)
                conn.execute(f"PRAGMA user_version = {target}")
        check_ready(conn)


def migrate_database(path: Path | None = None) -> sqlite3.Connection:
    """Initialize or upgrade the database and return an application connection."""
    path = path or DATA / "app.db"
    in_memory = path == Path(":memory:")
    if not in_memory:
        path = path.resolve()
        if path.is_file():
            with closing(probe(path, timeout=30)) as existing:
                _schema_version(existing)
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
            ORDER BY request_id GLOB 'holding-*' DESC, id LIMIT 1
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
