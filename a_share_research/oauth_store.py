"""SQLite storage for browser sessions, remembered devices and MCP OAuth credentials."""

import hashlib
import json
import sqlite3
import time
from typing import Literal

from a_share_research import db


TokenKind = Literal["access", "refresh"]

# Scope every credential operation to its live grant and registered client in the same statement.
_ACTIVE_GRANTS = """
    SELECT g.id, c.client_id, c.redirect_uris FROM api_keys g
    JOIN oauth_clients c ON c.client_id=g.client
    WHERE g.kind='oauth' AND g.revoked_at IS NULL AND c.revoked_at IS NULL
"""


def token_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def save_session(conn: sqlite3.Connection, session_hash: str, expires_at: float) -> None:
    conn.execute("INSERT INTO sessions VALUES (?, ?)", (session_hash, expires_at))


def delete_session(conn: sqlite3.Connection, session_hash: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash=?", (session_hash,))


def purge_expired_sessions(conn: sqlite3.Connection, now: float) -> None:
    conn.execute("DELETE FROM device_sessions WHERE session_hash IN "
                 "(SELECT token_hash FROM sessions WHERE expires_at<=?)", (now,))
    conn.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))


def active_session(conn: sqlite3.Connection, token: str, owner_id: str, now: float) -> str | None:
    row = conn.execute(
        "SELECT s.token_hash FROM sessions s"
        " LEFT JOIN device_sessions ds ON ds.session_hash = s.token_hash"
        " LEFT JOIN remembered_devices d ON d.token_hash = ds.device_hash"
        " WHERE s.token_hash = ? AND s.expires_at > ?"
        " AND (ds.session_hash IS NULL OR (d.owner_id = ? AND d.expires_at > ?))",
        (token_hash(token), now, owner_id, now),
    ).fetchone()
    return row[0] if row else None


def active_device(conn: sqlite3.Connection, token: str, owner_id: str, now: float) -> sqlite3.Row | None:
    return conn.execute("SELECT token_hash, expires_at FROM remembered_devices "
                        "WHERE token_hash=? AND owner_id=? AND expires_at>?",
                        (token_hash(token), owner_id, now)).fetchone()


def link_device_session(conn: sqlite3.Connection, session_hash: str, device_hash: str) -> None:
    conn.execute("INSERT INTO device_sessions VALUES (?, ?)", (session_hash, device_hash))


def revoke_device(conn: sqlite3.Connection, device_hash: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash IN "
                 "(SELECT session_hash FROM device_sessions WHERE device_hash=?)", (device_hash,))
    conn.execute("DELETE FROM device_sessions WHERE device_hash=?", (device_hash,))
    conn.execute("DELETE FROM remembered_devices WHERE token_hash=?", (device_hash,))


def linked_device(conn: sqlite3.Connection, session_hash: str) -> str | None:
    row = conn.execute("SELECT device_hash FROM device_sessions WHERE session_hash=?", (session_hash,)).fetchone()
    return row[0] if row else None


def remember_device(conn: sqlite3.Connection, session_hash: str, device_hash: str, owner_id: str,
                    expires_at: float) -> None:
    # A registration retry can arrive without the first response cookie. Retire that
    # credential and its other sessions while preserving this authenticated session.
    if previous := linked_device(conn, session_hash):
        expiry = conn.execute("SELECT expires_at FROM sessions WHERE token_hash=?", (session_hash,)).fetchone()[0]
        revoke_device(conn, previous)
        save_session(conn, session_hash, expiry)
    conn.execute("INSERT INTO remembered_devices VALUES (?, ?, ?)", (device_hash, owner_id, expires_at))
    link_device_session(conn, session_hash, device_hash)


def register_client(conn: sqlite3.Connection, client_id: str, name: str, redirect_uris: list[str]) -> None:
    conn.execute("INSERT INTO oauth_clients(client_id,name,created_at,redirect_uris) VALUES(?,?,?,?)",
                 (client_id, name, db.now(), json.dumps(redirect_uris)))


def get_client(conn: sqlite3.Connection, client_id: str) -> dict | None:
    row = conn.execute("SELECT name,redirect_uris FROM oauth_clients WHERE client_id=? AND revoked_at IS NULL",
                       (client_id,)).fetchone()
    if row is None:
        return None
    return dict(client_id=client_id, name=row[0], redirect_uris=json.loads(row[1]))


def clients(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""SELECT client_id,name,redirect_uris FROM oauth_clients
                           WHERE revoked_at IS NULL ORDER BY created_at DESC,client_id""")
    return [dict(client_id=row[0], name=row[1], redirect_uris=json.loads(row[2])) for row in rows]


def client_grant(conn: sqlite3.Connection, client_id: str) -> int | None:
    row = conn.execute(f"SELECT id FROM ({_ACTIVE_GRANTS}) WHERE client_id=? ORDER BY id LIMIT 1", (client_id,)).fetchone()
    return row[0] if row else None


def mcp_grants(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(f"""
        SELECT id,kind,client,name,created_at FROM api_keys WHERE role='assistant' AND revoked_at IS NULL
        AND (token_hash IS NOT NULL OR id IN (SELECT id FROM ({_ACTIVE_GRANTS}))) ORDER BY id DESC""").fetchall()


def create_grant(conn: sqlite3.Connection, client_id: str) -> int:
    row = conn.execute("""
        INSERT INTO api_keys(name,created_at,role,kind,client)
        SELECT name,?,'assistant','oauth',client_id FROM oauth_clients WHERE client_id=? AND revoked_at IS NULL
        RETURNING id""", (db.now(), client_id)).fetchone()
    if row is None:
        raise ValueError("OAuth 客户端未登记或已撤销")
    return row[0]


def revoke_client(conn: sqlite3.Connection, client_id: str) -> bool:
    return bool(conn.execute("UPDATE oauth_clients SET revoked_at=? WHERE client_id=? AND revoked_at IS NULL",
                             (db.now(), client_id)).rowcount)


def code_exists(conn: sqlite3.Connection, code: str) -> bool:
    return conn.execute("SELECT 1 FROM oauth_codes WHERE code_hash=?", (token_hash(code),)).fetchone() is not None


def save_code(conn: sqlite3.Connection, code: str, *, grant_id: int, client_id: str, redirect_uri: str,
              resource: str, code_challenge: str, expires_at: float) -> None:
    result = conn.execute(f"""
        INSERT INTO oauth_codes(code_hash,grant_id,client_id,redirect_uri,resource,code_challenge,expires_at)
        SELECT ?,id,client_id,?,?,?,? FROM ({_ACTIVE_GRANTS})
        WHERE id=? AND client_id=? AND ? IN (SELECT value FROM json_each(redirect_uris))""",
        (token_hash(code), redirect_uri, resource, code_challenge, expires_at, grant_id, client_id, redirect_uri))
    if not result.rowcount:
        raise ValueError("OAuth 授权无效或回调地址未登记")


def live_code(conn: sqlite3.Connection, code: str, client_id: str) -> sqlite3.Row | None:
    """An unused, unexpired code of this client; the token endpoint checks redirect and PKCE before consuming it."""
    return conn.execute(f"""
        SELECT expires_at,code_challenge,redirect_uri,resource FROM oauth_codes
        WHERE code_hash=? AND used_at IS NULL AND expires_at>? AND client_id=?
        AND grant_id IN (SELECT id FROM ({_ACTIVE_GRANTS}) WHERE client_id=?)""",
        (token_hash(code), time.time(), client_id, client_id)).fetchone()


def consume_code(conn: sqlite3.Connection, code: str) -> int | None:
    now = time.time()
    row = conn.execute(f"""
        UPDATE oauth_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL AND expires_at>?
        AND grant_id IN (SELECT id FROM ({_ACTIVE_GRANTS}) WHERE client_id=oauth_codes.client_id)
        RETURNING grant_id""", (now, token_hash(code), now)).fetchone()
    return row[0] if row else None


def save_token(conn: sqlite3.Connection, token: str, *, grant_id: int, kind: TokenKind,
               resource: str, expires_at: float) -> None:
    result = conn.execute(f"""
        INSERT INTO oauth_tokens(token_hash,grant_id,kind,resource,expires_at)
        SELECT ?,id,?,?,? FROM ({_ACTIVE_GRANTS}) WHERE id=?""",
        (token_hash(token), kind, resource, expires_at, grant_id))
    if not result.rowcount:
        raise ValueError("OAuth 授权无效")


def live_token(conn: sqlite3.Connection, token: str, kind: TokenKind) -> sqlite3.Row | None:
    return conn.execute(f"""
        SELECT t.grant_id, g.client_id, t.expires_at, t.resource FROM oauth_tokens t JOIN ({_ACTIVE_GRANTS}) g ON g.id=t.grant_id
        WHERE t.token_hash=? AND t.kind=? AND t.revoked_at IS NULL AND t.expires_at>?""",
        (token_hash(token), kind, time.time())).fetchone()


def consume_refresh(conn: sqlite3.Connection, token: str) -> int | None:
    row = conn.execute(f"""
        UPDATE oauth_tokens SET revoked_at=? WHERE token_hash=? AND kind='refresh'
        AND revoked_at IS NULL AND expires_at>? AND grant_id IN (SELECT id FROM ({_ACTIVE_GRANTS}))
        RETURNING grant_id""", (db.now(), token_hash(token), time.time())).fetchone()
    return row[0] if row else None

