"""Thread-local web connections against SQLite and captured production records."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, db
from support.continuation import RECORDS
from support.mcp import rpc
from support.web import models_form


@pytest.mark.parametrize("url", [
    "http://user@localhost", "http://localhost//", "http://localhost/mcp", "https://localhost?x=1",
    "https://localhost#fragment", "ftp://localhost", "http://localhost:invalid", "http:///missing",
])
def test_public_base_url_requires_an_http_origin(web, monkeypatch, url):
    monkeypatch.setenv("PUBLIC_BASE_URL", url)
    with pytest.raises(SystemExit, match="PUBLIC_BASE_URL"):
        web.Settings.from_env()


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


def test_owner_switches_and_resets_models_on_settings_page(server, tmp_path):
    import json

    _, client, url = server
    client.post(url + "/auth/dev", headers={"Origin": url})
    page = client.get(url + "/connections")
    assert "模型设置" in page.text and "保存时不检查模型和凭据" in page.text and "全部恢复默认" not in page.text
    assert "AI 持仓分析" in page.text and 'id="portfolio-model"' in page.text
    assert "研究作者" in page.text and "公告标题标注" in page.text and 'id="capital-model"' in page.text
    assert "引文支持分类" in page.text and "复核问题分类" not in page.text
    form = models_form(page) | {
        "author_provider": "openai-codex", "author_model": "candidate-model", "author_reasoning": "high",
        "author_max_tokens": "32000", "portfolio_provider": "openai", "portfolio_model": "independent-model",
        "portfolio_reasoning": "low", "portfolio_max_tokens": "16000",
    }
    assert client.post(url + "/connections/models", data=form, headers={"Origin": url}, follow_redirects=False).status_code == 303
    saved = json.loads((tmp_path / "models.json").read_text())
    assert saved["author"] == {"provider": "openai-codex", "model": "candidate-model", "reasoning": "high", "max_tokens": 32000}
    assert saved["portfolio"] == {"provider": "openai", "model": "independent-model", "reasoning": "low", "max_tokens": 16000}
    loaded = client.get(url + "/connections")
    assert "全部恢复默认" in loaded.text and 'value="independent-model"' in loaded.text
    form = models_form(loaded)
    current = {key: form[key] for key in ("csrf", "models_revision")}
    for bad in (
        {"author_reasoning": "turbo"},
        {"portfolio_model": " "},
        {"portfolio_max_tokens": "0"},
        {"classifier_support_model": " "},
        {"classifier_support_reasoning": "low"},
        {"classifier_support_max_tokens": "1000"},
        {"announcement_label_mode": "unknown"},
    ):
        response = client.post(url + "/connections/models", data=form | bad, headers={"Origin": url})
        assert response.status_code == 400 and "模型配置无效" in response.text
        assert json.loads((tmp_path / "models.json").read_text()) == saved
    assert client.post(url + "/connections/models", data=current, headers={"Origin": url}).status_code == 400
    assert client.post(url + "/connections/models", data=current | {"revoke": "unknown"}, headers={"Origin": url}).status_code == 400
    assert json.loads((tmp_path / "models.json").read_text()) == saved
    assert client.post(url + "/connections/models", data=current | {"action": "reset"},
                       headers={"Origin": url}).status_code == 303
    assert not (tmp_path / "models.json").exists()


@pytest.fixture
def browser(web, owner_request):
    request = owner_request("/account/nav")
    with TestClient(web.app, base_url=web.settings.base_url, headers={'Origin': web.settings.base_url},
                    follow_redirects=False) as client:
        client.cookies.update(request.cookies)
        yield client
