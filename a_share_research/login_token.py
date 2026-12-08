"""Issue or revoke a short-lived, read-only browser session in private Playwright state."""

import argparse
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

from a_share_research import db


READONLY_PREFIX = "readonly."  # Part of the hashed bearer, not an editable cookie attribute.


def mint(conn, minutes: int) -> str:
    if not 1 <= minutes <= 15:
        raise ValueError("会话有效期须在 1–15 分钟之间")
    token = READONLY_PREFIX + secrets.token_urlsafe(32)
    conn.execute("INSERT INTO sessions VALUES (?, ?)",
                 (hashlib.sha256(token.encode()).hexdigest(), time.time() + minutes * 60))
    return token


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", nargs="?", choices=("issue", "revoke"), default="issue")
    parser.add_argument("--minutes", type=int, default=15, choices=range(1, 16), metavar="1-15")
    parser.add_argument("--storage-state", type=Path, required=True, help="private Playwright browser state")
    args = parser.parse_args()
    origin = urlparse(os.environ.get("PUBLIC_BASE_URL", ""))
    if args.action == "issue" and (origin.scheme not in ("http", "https") or not origin.hostname
                               or origin.username or origin.password):
        parser.error("--storage-state requires a valid PUBLIC_BASE_URL")
    conn = db.open()
    try:
        if args.action == "revoke":
            cookies = json.loads(args.storage_state.read_bytes())["cookies"]
            tokens = [c["value"] for c in cookies if c["name"] == "session"]
            if len(tokens) != 1 or not tokens[0].startswith(READONLY_PREFIX):
                parser.error("文件不含唯一的只读验收会话")
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(tokens[0].encode()).hexdigest(),))
        else:
            # Exclusive creation keeps an existing credential file intact.
            descriptor = os.open(args.storage_state, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "w") as file, db.transaction(conn):
                    token = mint(conn, args.minutes)
                    cookie = {"name": "session", "value": token, "domain": origin.hostname, "path": "/",
                              "httpOnly": True, "secure": origin.scheme == "https", "sameSite": "Lax",
                              "expires": time.time() + args.minutes * 60}
                    json.dump({"cookies": [cookie], "origins": []}, file)
                    file.flush()
                    os.fsync(file.fileno())
            except BaseException:
                args.storage_state.unlink(missing_ok=True)
                raise
            logging.getLogger(__name__).info(
                "Browser state saved to %s; revoke with login_token revoke and remove it after use",
                args.storage_state,
            )

    finally:
        conn.close()


if __name__ == "__main__":
    main()
