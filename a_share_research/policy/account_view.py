"""Verified economic holdings and the revisions used by policy evaluation."""
import json
import sqlite3

from a_share_research import db
from a_share_research.account import ledger
from a_share_research.policy import registry
from a_share_research.policy.domain import BENCHMARK


def bound_account_id(conn: sqlite3.Connection) -> str:
    try:
        return ledger.bound_account(conn)['account_id']
    except ledger.LedgerError as exc:
        raise registry.PolicyError(str(exc), exc.status) from exc


def account_watermarks(conn: sqlite3.Connection) -> dict | None:
    """Track ledger and analysis edits, excluding daily dividend-check progress."""
    row = conn.execute('''
        SELECT b.account_id,b.account_scope,b.version,p.version,
               (SELECT COALESCE(MAX(id),0) FROM account_observations WHERE account_id=b.account_id)
        FROM account_books b LEFT JOIN account_position_books p USING(account_id)
        WHERE b.is_bound=1
    ''').fetchone()
    if row is None:
        return None
    account, scope, version, positions_version, observed_id = row
    versions = dict(conn.execute("SELECT cycle_id, MAX(version) FROM account_analysis_history "
                                 "WHERE account_id=? AND source != 'dividend_watermark' GROUP BY cycle_id", (account,)))
    return dict(account_id=account, account_scope=scope, account_version=version,
                position_version=positions_version, last_observation_id=observed_id, analysis_versions=versions)


def verified_current(conn: sqlite3.Connection, *, verify_evidence: bool = True,
                     gap_code: str | None = None) -> dict:
    """Read economic positions even when an open stock cycle awaits its first policy baseline."""
    try:
        account = ledger.verified_bound_account(conn, verify_evidence=verify_evidence)
        codes = ledger.holding_codes(conn, account)
    except ledger.LedgerError as exc:
        raise registry.PolicyError(str(exc), exc.status) from exc
    source = account_watermarks(conn)
    gaps = []
    for raw, in conn.execute('''
        SELECT c.value FROM account_position_books b,json_each(b.projection,'$.cycles') c
        WHERE b.account_id=? AND c.value ->> '$.exit_date' IS NULL AND c.value ->> '$.code' != ?
          AND (? IS NULL OR c.value ->> '$.code'=?)
          AND (SELECT h.snapshot ->> '$.policy_baseline' FROM account_analysis_history h
               WHERE h.account_id=b.account_id AND h.cycle_id=c.value ->> '$.cycle_id'
               ORDER BY version DESC LIMIT 1) IS NULL
    ''', (account, BENCHMARK, gap_code, gap_code)):
        cycle = json.loads(raw)
        gaps.append(f"{cycle['code']} 周期 {cycle['cycle_id']} 待初始化政策框架")
    return dict(codes=codes, source=source, policy_gaps=gaps)


def current_holding_codes(conn: sqlite3.Connection, *, allow_unconfigured: bool = False,
                          verify_evidence: bool = True) -> list[str]:
    if allow_unconfigured and not conn.execute('SELECT 1 FROM account_books WHERE is_bound=1').fetchone():
        return []
    try:
        account = ledger.verified_bound_account(conn, verify_evidence=verify_evidence)
        return ledger.holding_codes(conn, account)
    except ledger.LedgerError as exc:
        raise registry.PolicyError(str(exc), exc.status) from exc


def current(conn: sqlite3.Connection, principal) -> dict:
    with db.transaction(conn, immediate=False):
        registry._authorize(conn, principal)
        return verified_current(conn)
