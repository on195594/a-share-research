"""Owner account pages and the installed Skill over ASGI."""
import hashlib

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, skill_bundle
from support.mcp import rpc
from support.web import legacy_web_proxy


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


@pytest.mark.parametrize('path', ['/account/evidence', '/account/ledger/new'])
def test_retired_account_forms_are_gone(browser, path):
    assert browser.get(path).status_code == 404


def test_mcp_announces_the_repository_skill_version(web, browser):
    token = api_keys.create(web.conn, 'structural-skill-reader')
    version = hashlib.sha256((skill_bundle.SKILL_DIR / "SKILL.md").read_bytes()).hexdigest()[:12]
    instructions = rpc(browser, token, "server/discover").json()["result"]["instructions"]
    assert f"a-share Skill 版本 {version}。" in instructions
