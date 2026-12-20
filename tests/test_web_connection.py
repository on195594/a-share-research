"""Thread-local web connections against SQLite and captured production records."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, db, model_profile
from support.continuation import RECORDS
from support.mcp import rpc
from support.web import legacy_web_proxy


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


def test_owner_switches_and_resets_models_on_settings_page(server, tmp_path):
    import json
    import re

    conn, client, url, *_ = server
    client.post(url + "/auth/dev", headers={"Origin": url})
    page = client.get(url + "/connections")
    assert "模型设置" in page.text and "使用内置默认模型" in page.text and "网页不会预检" in page.text
    assert "AI 持仓分析" in page.text and 'id="portfolio-model"' in page.text
    assert "研究作者" in page.text and "公告标题标注" in page.text and '<legend>资金决定</legend>' in page.text
    assert "引文支持分类" in page.text and "复核问题分类" in page.text
    csrf = re.search(r'name="csrf" value="([a-f0-9]+)"', page.text)[1]
    form = {"csrf": csrf, "author_provider": "openai-codex", "author_model": "candidate-model", "author_reasoning": "high",
            "author_max_tokens": "32000", "reviewer_provider": "openai-codex", "reviewer_model": "gpt-6.1-sol",
            "reviewer_reasoning": "high", "reviewer_max_tokens": "48000",
            "portfolio_provider": "openai", "portfolio_model": "independent-model",
            "portfolio_reasoning": "low", "portfolio_max_tokens": "16000"}
    form.update({f"capital_{key}": str(value) for key, value in model_profile.PROFILE.roles["capital"].model_dump().items()})
    assert client.post(url + "/connections/models", data=form, headers={"Origin": url}, follow_redirects=False).status_code == 303
    saved = json.loads((tmp_path / "models.json").read_text())
    assert saved["author"] == {"provider": "openai-codex", "model": "candidate-model", "reasoning": "high", "max_tokens": 32000}
    assert saved["portfolio"] == {"provider": "openai", "model": "independent-model", "reasoning": "low", "max_tokens": 16000}
    loaded = client.get(url + "/connections").text
    assert "已改用自定义模型" in loaded and 'value="independent-model"' in loaded
    for bad in (
        {"author_reasoning": "turbo"},
        {"portfolio_model": " "},
        {"portfolio_max_tokens": "0"},
        {"classifier_support_model": " "},
        {"classifier_support_reasoning": "low"},
        {"classifier_issues_max_tokens": "1000"},
        {"announcement_label_mode": "unknown"},
    ):
        response = client.post(url + "/connections/models", data=form | bad, headers={"Origin": url})
        assert response.status_code == 400 and "模型配置无效" in response.text
        assert json.loads((tmp_path / "models.json").read_text()) == saved
    assert client.post(url + "/connections/models", data={"csrf": csrf}, headers={"Origin": url}).status_code == 400
    assert client.post(url + "/connections/models", data={"csrf": csrf, "revoke": "unknown"}, headers={"Origin": url}).status_code == 400
    assert json.loads((tmp_path / "models.json").read_text()) == saved
    client.post(url + "/connections/models", data={"csrf": csrf, "action": "reset"}, headers={"Origin": url})
    assert not (tmp_path / "models.json").exists()


def test_factory_models_path_symmetry_409_echo_and_private_backups(web, tmp_path):
    from contextlib import closing
    from dataclasses import replace
    import json
    import os
    import re

    from fastapi.testclient import TestClient
    from a_share_research import api_keys, worker

    isolated_dir = tmp_path / "isolated-web"
    isolated_dir.mkdir()
    separate_db = isolated_dir / "app.db"
    global_models = db.DATA / "models.json"
    settings = replace(web.settings, base_url="http://localhost:8612", session_secret="isolated-models-secret-" * 2)
    origin = {"Origin": settings.base_url}

    old_umask = os.umask(0o022)
    try:
        with closing(db.migrate_database(separate_db)) as isolated:
            with TestClient(web.create_app(separate_db, settings_override=settings),
                            base_url=settings.base_url, follow_redirects=False) as client:
                assert client.post("/auth/dev", headers=origin).status_code == 303
                page = client.get("/connections")
                csrf = re.search(r'name="csrf" value="([a-f0-9]+)"', page.text)[1]

                form1 = {
                    "csrf": csrf,
                    "author_provider": "openai-codex", "author_model": "isolated-author-v1",
                    "author_reasoning": "high", "author_max_tokens": "32000",
                    "reviewer_provider": "openai-codex", "reviewer_model": "isolated-reviewer-v1",
                    "reviewer_reasoning": "medium", "reviewer_max_tokens": "24000",
                    "portfolio_provider": "openai", "portfolio_model": "isolated-portfolio-v1",
                    "portfolio_reasoning": "low", "portfolio_max_tokens": "12000",
                }
                form1.update({f"capital_{key}": str(value)
                              for key, value in model_profile.PROFILE.roles["capital"].model_dump().items()})
                res = client.post("/connections/models", data=form1, headers=origin)
                assert res.status_code == 303
                local_models = isolated_dir / "models.json"
                assert local_models.exists() and not global_models.exists()
                assert (local_models.stat().st_mode & 0o777) == 0o600
                saved_bytes = local_models.read_bytes()

                # GET /connections reads the isolated app's models.json symmetrically.
                loaded_page = client.get("/connections")
                assert "已改用自定义模型" in loaded_page.text and "isolated-author-v1" in loaded_page.text

                # Running run blocks both save and reset with 409 and echoes new provider/model in inputs & datalists.
                run_id = db.create_run(isolated, "600519", request_id="web-lock-run", status="running")
                form_409 = form1 | {
                    "author_provider": "custom-echo-provider",
                    "author_model": "custom-echo-model-409",
                }
                conflict = client.post("/connections/models", data=form_409, headers=origin)
                assert conflict.status_code == 409
                assert "暂不能切换模型" in conflict.text
                assert 'value="custom-echo-model-409"' in conflict.text
                assert '<option value="custom-echo-model-409">' in conflict.text
                assert '<option value="custom-echo-provider">' in conflict.text
                assert local_models.read_bytes() == saved_bytes

                reset_conflict = client.post("/connections/models", data={"csrf": csrf, "action": "reset"}, headers=origin)
                assert reset_conflict.status_code == 409 and local_models.read_bytes() == saved_bytes

                # Single-resume queued run (queued + step='resumed') also blocks model switching with 409.
                worker.recover(isolated, "slow")
                resumed_conflict = client.post("/connections/models", data=form_409, headers=origin)
                assert resumed_conflict.status_code == 409 and local_models.read_bytes() == saved_bytes

                # Running capital decision task also returns 409.
                db.update_run(isolated, run_id, status="done", step=None)
                key_id = api_keys.authenticate(isolated, api_keys.create(isolated, "cap-web")).key_id
                isolated.execute(
                    "INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,calls) "
                    "VALUES('capital:scope:2026-12-09', ?, ?, 'running', '[]')",
                    (key_id, db.now()),
                )
                cap_conflict = client.post("/connections/models", data=form_409, headers=origin)
                assert cap_conflict.status_code == 409 and "资金决定" in cap_conflict.text
                isolated.execute("UPDATE capital_decision_tasks SET status='done'")

                # Once idle, saving new models creates a 0600 backup and writes 0600 models.json.
                form2 = form1 | {"author_model": "isolated-author-v2"}
                assert client.post("/connections/models", data=form2, headers=origin).status_code == 303
                backup, = isolated_dir.glob("models-backup-*.json")
                assert (backup.stat().st_mode & 0o777) == 0o600 and backup.read_bytes() == saved_bytes
                assert (local_models.stat().st_mode & 0o777) == 0o600
                assert json.loads(local_models.read_text())["author"]["model"] == "isolated-author-v2"
    finally:
        os.umask(old_umask)


@pytest.fixture
def browser(web, owner_request):
    request = owner_request("/account/nav")
    with TestClient(web.app, base_url=web.settings.base_url, headers={'Origin': web.settings.base_url},
                    follow_redirects=False) as client:
        client.cookies.update(request.cookies)
        yield client


def test_web_grant_can_be_revoked_and_enabled_without_restoring_bearer(web, book, bind_account, browser):
    bind_account(web.conn, 'a')
    old_token = 'legacy-upload-web-pat'
    actor = legacy_web_proxy(web.conn, old_token)
    assert api_keys.strip_token(web.conn, actor.key_id)
    assert rpc(browser, old_token, 'tools/list').status_code == 401
    assert api_keys.revoke(web.conn, actor.key_id)
    assert "Web 账户读取未启用" in browser.get('/account/nav').text
    assert api_keys.enable_web_proxy(web.conn) == actor.key_id
    with web.app.state.gate.slot(), web.app.state.gate.slot():
        assert '写入或采集名额已满' in browser.get('/account/nav').text
    assert rpc(browser, old_token, 'tools/list').status_code == 401
