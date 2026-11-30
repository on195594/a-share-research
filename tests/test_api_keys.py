import hashlib
import json
import sqlite3
import sys

import pytest

from a_share_research import api_keys, db


def test_key_cli_lists_only_metadata_and_revokes_by_stable_id(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(db, "DATA", tmp_path)
    monkeypatch.setattr(sys, "argv", ["api_keys", "create", "skills-runtime"])
    api_keys.main()
    token = capsys.readouterr().out.strip()
    conn = db.connect()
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
    conn.close()


def test_roles_migrate_existing_keys_and_cannot_be_changed(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    with monkeypatch.context() as old:
        old.setattr(db, 'MIGRATIONS', db.MIGRATIONS[:10])
        conn = db.connect(path)
        conn.execute("INSERT INTO api_keys VALUES (7, 'legacy', ?, '2026-11-11')",
                     (hashlib.sha256(b'legacy-token').hexdigest(),))
        conn.close()
    conn = db.connect(path)
    assert api_keys.authenticate(conn, 'legacy-token') == api_keys.Principal(7, 'research')
    assert api_keys.authenticate(conn, 'unknown') is None
    for role, token in [
        ('assistant', api_keys.create(conn, 'default')),
        ('owner', api_keys.create(conn, 'owner', role='owner')),
    ]:
        principal = api_keys.authenticate(conn, token)
        assert principal.role == role
        assert api_keys.is_active(conn, principal.key_id)
        with pytest.raises(sqlite3.IntegrityError, match='rotate key'):
            conn.execute("UPDATE api_keys SET role=? WHERE id=?",
                         ('owner' if role != 'owner' else 'research', principal.key_id))
        assert api_keys.revoke(conn, principal.key_id)
        assert not api_keys.is_active(conn, principal.key_id)
        assert api_keys.authenticate(conn, token) is None
    with pytest.raises(ValueError, match='research'):
        api_keys.create(conn, 'retired', role='research')
    with pytest.raises(ValueError, match='类型'):
        api_keys.create(conn, 'bad', role='admin')
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO api_keys (role) VALUES ('admin')")
    conn.close()


def test_startup_precheck_requires_every_legacy_research_key_to_be_revoked(conn):
    assistant = api_keys.authenticate(conn, api_keys.create(conn, 'active assistant'))
    owner = api_keys.authenticate(conn, api_keys.create(conn, 'active owner', role='owner'))
    api_keys.assert_no_active_research_keys(conn)
    legacy_keys = [
        conn.execute("INSERT INTO api_keys(name,created_at,role) VALUES (?,?,'research')",
                     (name, db.now())).lastrowid
        for name in ('already revoked', 'still active')
    ]
    assert api_keys.revoke(conn, legacy_keys[0])
    with pytest.raises(RuntimeError, match='未撤销的 research 凭据'):
        api_keys.assert_no_active_research_keys(conn)
    assert api_keys.revoke(conn, legacy_keys[1])
    api_keys.assert_no_active_research_keys(conn)
    assert api_keys.is_active(conn, assistant.key_id) and api_keys.is_active(conn, owner.key_id)
