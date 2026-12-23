import hashlib
import json
import sys

import pytest

from a_share_research import api_keys, db, oauth_store
from support.web import legacy_web_proxy


def test_key_cli_lists_only_metadata_and_revokes_by_stable_id(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(db, "DATA", tmp_path)
    destination = tmp_path / "pat"
    monkeypatch.setattr(sys, "argv", ["api_keys", "create", "skills-runtime", "--output-file", str(destination)])
    conn = db.migrate_database()
    api_keys.main()
    assert capsys.readouterr().out == ""
    token = destination.read_text().strip()
    assert destination.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        api_keys.main()
    assert conn.execute("SELECT count(*) FROM api_keys").fetchone()[0] == 1
    row = conn.execute("SELECT * FROM api_keys").fetchone()
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in tuple(row)
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    monkeypatch.setattr(sys, "argv", ["api_keys", "list"])
    api_keys.main()
    assert json.loads(capsys.readouterr().out) == [
        {"id": row["id"], "name": "skills-runtime", "created_at": row["created_at"], "role": "assistant"}
    ]
    monkeypatch.setattr(sys, "argv", ["api_keys", "revoke", str(row["id"])])
    api_keys.main()
    assert json.loads(capsys.readouterr().out) == {"id": row["id"], "revoked": True}
    assert conn.execute("SELECT revoked_at FROM api_keys WHERE id=?", (row['id'],)).fetchone()[0]
    assert api_keys.authenticate(conn, token) is None
    api_keys.create(conn, "skills-runtime")
    with pytest.raises(SystemExit) as exc:
        api_keys.main()
    assert exc.value.code == 2
    assert conn.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0] == 2
    monkeypatch.setattr(sys, "argv", ["api_keys", "list"])
    api_keys.main()
    remaining, = json.loads(capsys.readouterr().out)
    assert remaining["id"] > row["id"]
    for name in ("", "  ", "x" * 81, "line\nbreak"):
        with pytest.raises(ValueError):
            api_keys.create(conn, name)
    with pytest.raises(ValueError, match="web-owner-proxy 为系统保留审计主体，请用 web-proxy enable"):
        api_keys.create(conn, f" {api_keys.WEB_PROXY_NAME} ")
    for invalid in ("", api_keys.WEB_PROXY_NAME):
        rejected = tmp_path / f"rejected-{len(invalid)}"
        monkeypatch.setattr(sys, "argv", ["api_keys", "create", invalid, "--output-file", str(rejected)])
        with pytest.raises(SystemExit) as bad:
            api_keys.main()
        assert bad.value.code == 2 and not rejected.exists()
    assert conn.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0] == 2
    conn.close()


def test_web_proxy_cli_keeps_audit_id_and_retires_only_its_bearer(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(db, "DATA", tmp_path)
    conn = db.migrate_database()
    unrelated = api_keys.create(conn, "another PAT")
    oauth_store.register_client(conn, "browser", api_keys.WEB_PROXY_NAME, [])
    oauth_id = oauth_store.create_grant(conn, "browser")
    assert not api_keys.strip_token(conn, oauth_id)
    assert api_keys.web_proxy_principal(conn) is None

    def command(operation):
        monkeypatch.setattr(sys, "argv", ["api_keys", "web-proxy", operation])
        api_keys.main()
        return json.loads(capsys.readouterr().out)

    legacy, duplicate = "old-web-pat", "duplicate-web-pat"
    proxy = legacy_web_proxy(conn, legacy)
    other_proxy = legacy_web_proxy(conn, duplicate)
    assert api_keys.web_proxy_principal(conn) is None
    ids = [proxy.key_id, other_proxy.key_id]
    assert command("strip-token") == {"stripped": ids}
    assert command("strip-token") == {"stripped": []}
    assert all(api_keys.authenticate(conn, token) is None for token in (legacy, duplicate))
    assert api_keys.web_proxy_principal(conn) == proxy
    assert all(api_keys.is_active(conn, key_id) for key_id in ids)
    assert command("disable") == {"revoked": ids}
    assert command("disable") == {"revoked": []}
    assert api_keys.web_proxy_principal(conn) is None
    assert all(not api_keys.is_active(conn, key_id) for key_id in ids)
    for _ in range(2):
        assert command("enable") == {"id": proxy.key_id, "enabled": True}
    assert api_keys.authenticate(conn, legacy) is None
    assert api_keys.web_proxy_principal(conn) == proxy
    assert api_keys.is_active(conn, oauth_id) and api_keys.authenticate(conn, unrelated)
    assert conn.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0] == 4
    conn.close()


def test_enable_web_proxy_creates_one_tokenless_assistant_and_retires_duplicates(conn):
    assert api_keys.web_proxy_principal(conn) is None
    key_id = api_keys.enable_web_proxy(conn)
    assert api_keys.web_proxy_principal(conn) == api_keys.Principal(key_id, "assistant")
    row = conn.execute("SELECT kind,token_hash FROM api_keys WHERE id=?", (key_id,)).fetchone()
    assert tuple(row) == ("pat", None)
    assert api_keys.revoke(conn, key_id)
    replacement = "replacement-web-pat"
    active = legacy_web_proxy(conn, replacement)
    assert api_keys.enable_web_proxy(conn) == key_id
    assert api_keys.web_proxy_principal(conn) == api_keys.Principal(key_id, "assistant")
    assert not api_keys.is_active(conn, active.key_id) and api_keys.authenticate(conn, replacement) is None
    assert api_keys.revoke(conn, key_id)
    assert api_keys.web_proxy_principal(conn) is None
    assert api_keys.enable_web_proxy(conn) == key_id
