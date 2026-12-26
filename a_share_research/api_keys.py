"""Manage persistent API keys locally; creation writes the bearer to a private 0600 file."""

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from a_share_research import db


Role = Literal["research", "assistant", "owner"]
ROLES = ("research", "assistant", "owner")
WEB_PROXY_NAME = "web-owner-proxy"


@dataclass(frozen=True)
class Principal:
    key_id: int
    role: Role


def is_active(conn: sqlite3.Connection, key_id: int) -> bool:
    """Recheck the grant against the caller's database snapshot, including during a write."""
    return conn.execute("""
        SELECT 1 FROM api_keys k WHERE k.id=? AND k.revoked_at IS NULL
        AND (k.kind='pat' OR EXISTS (
            SELECT 1 FROM oauth_clients c WHERE c.client_id=k.client AND c.revoked_at IS NULL))
        """, (key_id,)).fetchone() is not None


def active_principal(conn: sqlite3.Connection, key_id: int) -> Principal | None:
    """The identity behind a queued task, unless its grant was revoked while it waited."""
    if not is_active(conn, key_id):
        return None
    return Principal(*conn.execute("SELECT id, role FROM api_keys WHERE id=?", (key_id,)).fetchone())


def assert_no_active_research_keys(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM api_keys WHERE role='research' AND revoked_at IS NULL LIMIT 1").fetchone():
        raise RuntimeError("存在未撤销的 research 凭据；请先撤销后再启动")


def authenticate(conn: sqlite3.Connection, token: str) -> Principal | None:
    """Look up a persistent token without writes; revoked/unknown tokens return None."""
    row = conn.execute("SELECT id, role FROM api_keys WHERE kind='pat' AND revoked_at IS NULL AND token_hash = ?",
                       (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
    if row is None:
        return None
    return Principal(key_id=row[0], role=row[1])


def web_proxy_principal(conn: sqlite3.Connection) -> Principal | None:
    row = conn.execute("SELECT id,role FROM api_keys WHERE name=? AND kind='pat' AND token_hash IS NULL AND revoked_at IS NULL "
                       "ORDER BY id LIMIT 1", (WEB_PROXY_NAME,)).fetchone()
    return Principal(*row) if row else None


def strip_token(conn: sqlite3.Connection, key_id: int) -> bool:
    """Retire a PAT bearer while retaining its audit identity and revocation state."""
    return conn.execute("UPDATE api_keys SET token_hash=NULL WHERE id=? AND kind='pat' AND token_hash IS NOT NULL",
                        (key_id,)).rowcount == 1


def _web_proxy_ids(conn: sqlite3.Connection) -> list[int]:
    return [row[0] for row in conn.execute("SELECT id FROM api_keys WHERE name=? AND kind='pat' ORDER BY id",
                                           (WEB_PROXY_NAME,))]


def enable_web_proxy(conn: sqlite3.Connection) -> int:
    """Retain the earliest web audit identity and retire duplicate web PATs."""
    with db.transaction(conn):
        if ids := _web_proxy_ids(conn):
            primary, *duplicates = ids
            for key_id in duplicates:
                if not revoke(conn, key_id):
                    strip_token(conn, key_id)
            conn.execute("UPDATE api_keys SET revoked_at=NULL,token_hash=NULL WHERE id=?", (primary,))
            return primary
        rowid = conn.execute("INSERT INTO api_keys(name,created_at,role) VALUES (?,?,'assistant')",
                             (WEB_PROXY_NAME, db.now())).lastrowid
        assert rowid is not None
        return rowid


def _validate_create(name: str, role: Role) -> str:
    if role == "research":
        raise ValueError("不再支持创建 research 角色 Key")
    if role not in ROLES:
        raise ValueError("未知 Key 类型")
    name = name.strip()
    if not 1 <= len(name) <= 80 or not name.isprintable():
        raise ValueError("Key 名称须为 1–80 个可打印字符")
    if name == WEB_PROXY_NAME:
        raise ValueError("web-owner-proxy 为系统保留审计主体，请用 web-proxy enable")
    return name


def create(conn, name: str, *, role: Role = "assistant") -> str:
    name = _validate_create(name, role)
    token = "asr_" + secrets.token_urlsafe(32)
    conn.execute("INSERT INTO api_keys (name, token_hash, created_at, role) VALUES (?, ?, ?, ?)",
                 (name, hashlib.sha256(token.encode()).hexdigest(), db.now(), role))
    return token


def revoke(conn: sqlite3.Connection, key_id: int) -> bool:
    return conn.execute("UPDATE api_keys SET revoked_at=?, token_hash=NULL WHERE id=? AND revoked_at IS NULL",
                        (db.now(), key_id)).rowcount == 1


@contextmanager
def credential_file(conn: sqlite3.Connection, path: Path):
    """Commit the new credential only after its exclusive private file is durable."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as file, db.transaction(conn):
            yield file
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    create_parser = actions.add_parser("create", help="创建 Key 并写入私有文件")
    create_parser.add_argument("name")
    create_parser.add_argument("--output-file", type=Path, required=True)
    create_parser.add_argument("--role", choices=("assistant", "owner"), default="assistant")
    actions.add_parser("list", help="列出有效 Key 的编号、名称与创建时间")
    actions.add_parser("revoke", help="按编号撤销 Key").add_argument("id", type=int)
    actions.add_parser("web-proxy", help="管理网页账户审计主体").add_argument(
        "operation", choices=("strip-token", "enable", "disable"))
    args = parser.parse_args()
    with closing(db.open()) as conn:
        if args.action == "create":
            try:
                _validate_create(args.name, args.role)
            except ValueError as exc:
                parser.error(str(exc))
            with credential_file(conn, args.output_file) as file:
                file.write(create(conn, args.name, role=args.role) + "\n")
        elif args.action == "list":
            rows = conn.execute("SELECT id, name, created_at, role FROM api_keys WHERE kind='pat' "
                                "AND revoked_at IS NULL ORDER BY id").fetchall()
            print(json.dumps([dict(row) for row in rows], ensure_ascii=False))
        elif args.action == "revoke":
            if not revoke(conn, args.id):
                parser.error("Key 不存在或已撤销")
            print(json.dumps({"id": args.id, "revoked": True}))
        elif args.operation == "enable":
            print(json.dumps({"id": enable_web_proxy(conn), "enabled": True}))
        else:
            with db.transaction(conn):
                operation, field = (strip_token, "stripped") if args.operation == "strip-token" else (revoke, "revoked")
                changed_ids = [key_id for key_id in _web_proxy_ids(conn) if operation(conn, key_id)]
            print(json.dumps({field: changed_ids}))


if __name__ == "__main__":
    main()
