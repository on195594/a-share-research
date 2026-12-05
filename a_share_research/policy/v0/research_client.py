"""Read research results in the policy process, including cards for verified holdings."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from a_share_research import service


class ResearchNotConfigured(ValueError):
    """There is no application database to read research from."""


def _read(database: Path, handler) -> dict:
    """Answer one research-v1 read in process with the function the web service itself calls."""
    if not database.exists():
        raise ResearchNotConfigured(f"研究库不存在：{database}")
    conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        payload = handler(conn)
    except service.RequestError as exc:
        raise ValueError(f"Research {exc.status}：{exc}") from None
    finally:
        conn.close()
    if not isinstance(payload, dict) or payload.get("version") != "research-v1":
        raise ValueError("Research 响应版本不兼容")
    return payload


def read_cards(database: Path, *, verify_evidence: bool = True) -> dict:
    """Read blind research cards, subscriptions and verified holdings for the policy monitor."""
    return _read(database, lambda conn: service.company_cards(conn, holdings=True, verify_evidence=verify_evidence))


def read_overseas_shares(database: Path, report_ids: dict[str, int]) -> dict[str, dict]:
    """Latest-period T.overseas_share of each code's card report; a code without that row stays out."""
    if not report_ids:
        return {}
    conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute(
            "SELECT r.id, json_extract(t.value, '$.exact_values') FROM reports r, json_each(r.body, '$.table') t"
            " WHERE r.id IN (SELECT value FROM json_each(?)) AND json_extract(t.value, '$.id') = 'T.overseas_share'",
            (json.dumps(sorted(set(report_ids.values()))),),
        ).fetchall()
    finally:
        conn.close()
    shares = {}
    for report_id, raw in rows:
        values = json.loads(raw)
        if values:
            period = max(values)
            shares[report_id] = {"report_id": report_id, "period": period, "overseas_share": float(values[period])}
    return {code: shares[rid] for code, rid in report_ids.items() if rid in shares}
