"""Owner switch for accepting new fast-lane work; tasks already accepted keep running."""
import sqlite3

from a_share_research.errors import RequestError


def require(conn: sqlite3.Connection, kind: str) -> None:
    """Call inside the same write transaction as an insert or explicit requeue."""
    if not conn.execute("SELECT 1 FROM fast_admission WHERE kind=? AND enabled=1", (kind,)).fetchone():
        raise RequestError("该类任务已暂停受理，仍可查看已有结果", 503)
