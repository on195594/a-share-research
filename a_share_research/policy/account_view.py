"""Read active company codes from the verified source selected for policy capture."""
from pathlib import Path
import sqlite3

from a_share_research import db
from a_share_research.account import ledger
from a_share_research.account.mirror import target_directory
from a_share_research.policy import monitor, registry


def bound_account_id(conn: sqlite3.Connection) -> str:
    """Resolve the explicit ledger binding without capturing portfolio or market data."""
    try:
        return ledger.bound_account(conn)['account_id']
    except ledger.LedgerError as exc:
        raise registry.PolicyError(str(exc), exc.status) from exc


def verified_current(conn: sqlite3.Connection, directory: Path, *, verify_evidence: bool = True,
                     gap_code: str | None = None) -> dict:
    """Read codes and provenance within the caller's snapshot of the shared database.

    Economic positions stay readable while a new cycle awaits v0 context or its analysis
    branch; policy_gaps names what is pending, limited to gap_code's company when given.
    """
    source, policy_gaps = monitor._source(conn, directory, verify_evidence=verify_evidence,
                                          require_v0_projection=False, gap_code=gap_code)
    try:
        codes = ledger.holding_codes(conn, source['watermark']['account_id'])
    except ledger.LedgerError as exc:
        raise registry.PolicyError(str(exc), exc.status) from exc
    return dict(codes=codes, source=source, policy_gaps=policy_gaps)


def current_holding_codes(conn: sqlite3.Connection, *, allow_unconfigured: bool = False,
                          verify_evidence: bool = True) -> list[str]:
    """Read within the caller's snapshot. Scans can start before an account source is configured."""
    if allow_unconfigured and not conn.execute('SELECT 1 FROM account_source WHERE id=1').fetchone():
        return []
    return verified_current(conn, target_directory(conn), verify_evidence=verify_evidence)['codes']


def current(conn: sqlite3.Connection, principal, database: Path) -> dict:
    """Return codes and provenance in one read transaction; never guess an account."""
    with db.transaction(conn, immediate=False):
        registry._authorize(conn, principal)
        return verified_current(conn, database.resolve().parent)
