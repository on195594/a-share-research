"""Thread-local web connections against SQLite and captured production records."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from a_share_research import db
from support.continuation import RECORDS


@pytest.mark.parametrize("url", [
    "http://user@localhost", "http://localhost//", "http://localhost/mcp", "https://localhost?x=1",
    "https://localhost#fragment", "ftp://localhost", "http://localhost:invalid", "http:///missing",
])
def test_public_base_url_requires_an_http_origin(web, monkeypatch, url):
    monkeypatch.setenv("PUBLIC_BASE_URL", url)
    with pytest.raises(SystemExit, match="PUBLIC_BASE_URL"):
        web.Settings.from_env()


def test_public_base_url_normalizes_a_trailing_slash(web, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://localhost:8620/")
    assert web.Settings.from_env().base_url == "http://localhost:8620"


def test_other_thread_cannot_read_commit_rollback_or_close_an_open_transaction(web):
    conn = web.conn
    before = list(conn.iterdump())
    report_id = RECORDS[0]["report"]["id"]
    ready = Barrier(2, timeout=10)
    written = Barrier(2, timeout=10)
    observed = Barrier(2, timeout=10)

    def writer():
        try:
            conn.execute("SELECT 1")  # Open both connections before taking the write lock.
            ready.wait()
            with pytest.raises(RuntimeError, match="rollback isolated write"):
                with db.transaction(conn):
                    conn.execute("DELETE FROM reports WHERE id=?", (report_id,))
                    written.wait()
                    observed.wait()
                    assert conn.in_transaction
                    assert conn.execute("SELECT id FROM reports WHERE id=?", (report_id,)).fetchone() is None
                    raise RuntimeError("rollback isolated write")
        finally:
            conn.close()

    def reader():
        try:
            conn.execute("SELECT 1")
            ready.wait()
            written.wait()
            assert not conn.in_transaction
            assert conn.execute("SELECT id FROM reports WHERE id=?", (report_id,)).fetchone()[0] == report_id
            conn.commit()
            conn.rollback()
        finally:
            conn.close()
        observed.wait()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer), pool.submit(reader)]
        for future in futures:
            future.result(timeout=15)
    assert list(conn.iterdump()) == before


def test_factory_uses_its_database_and_origin_for_browser_oauth_and_mcp(web, tmp_path):
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient
    from a_share_research import api_keys
    from support.mcp import rpc

    path = tmp_path / "separate.db"
    settings = replace(web.settings, base_url="http://localhost:8610", session_secret="isolated-factory-" * 2)
    with closing(db.migrate_database(path)) as isolated:
        token = api_keys.create(isolated, "only-in-factory")
        with TestClient(web.create_app(path, settings_override=settings), base_url=settings.base_url,
                        follow_redirects=False) as client:
            assert client.post("/auth/dev", headers={"Origin": settings.base_url}).status_code == 303
            assert "only-in-factory" in client.get("/connections").text
            assert client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == settings.base_url + "/mcp"
            assert rpc(client, token, "tools/list").status_code == 200
            assert client.get("/login", headers={"Host": "127.0.0.1"}).status_code == 403
        assert isolated.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
    assert web.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_owner_switches_and_resets_research_models_on_settings_page(server, tmp_path):
    import json
    import re

    conn, client, url, *_ = server
    client.post(url + "/auth/dev", headers={"Origin": url})
    page = client.get(url + "/connections")
    assert "研究模型" in page.text and "使用内置默认模型" in page.text and "逐项以该错误失败" in page.text
    csrf = re.search(r'name="csrf" value="([a-f0-9]+)"', page.text)[1]
    form = {"csrf": csrf, "author_provider": "openai-codex", "author_model": "candidate-model", "author_reasoning": "high",
            "author_max_tokens": "32000", "reviewer_provider": "openai-codex", "reviewer_model": "gpt-6.1-sol",
            "reviewer_reasoning": "high", "reviewer_max_tokens": "48000"}
    assert client.post(url + "/connections/models", data=form, headers={"Origin": url}, allow_redirects=False).status_code == 303
    saved = json.loads((tmp_path / "models.json").read_text())
    assert saved["author"] == {"provider": "openai-codex", "model": "candidate-model", "reasoning": "high", "max_tokens": 32000}
    assert "已改用自定义模型" in client.get(url + "/connections").text
    for bad in ({"author_reasoning": "turbo"},):
        response = client.post(url + "/connections/models", data=form | bad, headers={"Origin": url})
        assert response.status_code == 400 and "模型配置无效" in response.text
        assert json.loads((tmp_path / "models.json").read_text()) == saved
    client.post(url + "/connections/models", data={"csrf": csrf, "action": "reset"}, headers={"Origin": url})
    assert not (tmp_path / "models.json").exists()
