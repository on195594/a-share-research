"""Read research results in the policy process, including cards for verified holdings."""

from __future__ import annotations

import sqlite3

from a_share_research import service
from a_share_research.policy.v0 import paths


class ResearchNotConfigured(ValueError):
    """There is no application database to read research from."""


def _read(handler) -> dict:
    """Answer one research-v1 read in process with the function the web service itself calls."""
    database = paths.cache_db_path()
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


def read_cards(*, verify_evidence: bool = True) -> dict:
    """Read blind research cards, subscriptions and verified holdings for the policy monitor."""
    return _read(lambda conn: service.company_cards(conn, holdings=True, verify_evidence=verify_evidence))
