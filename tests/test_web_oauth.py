"""Owner consent and public-client OAuth over the in-process web app."""

import html
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys, oauth_store
from a_share_research.web_auth import PENDING_COOKIE, STATE_COOKIE
from support.mcp import BINDING, REDIRECT
from support.web import legacy_web_proxy

# RFC 7636 Appendix B verifier for the existing store fixture's S256 challenge.
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
AUTHORIZE = "/oauth/authorize"
CONSENT = "/oauth/consent"
TOKEN = "/oauth/token"
CALLBACK = REDIRECT + "?flow=mcp"
CLIENT_ORIGIN = "https://client.example"


@pytest.fixture
def browser(web):
    base = web.settings.base_url
    with TestClient(web.app, base_url=base, headers={"Origin": base}, follow_redirects=False) as client:
        yield client


@pytest.fixture
def params(web):
    oauth_store.register_client(web.conn, "browser", "Browser", [CALLBACK, REDIRECT])
    oauth_store.register_client(web.conn, "other", "Other", ["https://other.example/callback"])
    return {**BINDING, "redirect_uri": CALLBACK, "resource": web.settings.base_url + "/mcp",
            "code_challenge_method": "S256", "response_type": "code", "state": "outer+a/b&c=1"}


def hidden(response, name):
    assert response.status_code == 200, response.text
    match = re.search(rf'name="{name}" value="([^"]+)"', response.text)
    assert match is not None, name
    return html.unescape(match[1])


def authorize(browser, params):
    """Follow the SDK authorization endpoint to the owner consent page."""
    response = browser.get(AUTHORIZE, params=params)
    assert response.status_code == 302, response.text
    assert urlsplit(response.headers["location"]).path == CONSENT
    return browser.get(response.headers["location"])


def decide(browser, page, decision):
    return browser.post(CONSENT, data={
        "decision": decision, "csrf": hidden(page, "csrf"), "consent_id": hidden(page, "consent_id"),
    })


def callback_query(response, params):
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    expected = urlsplit(params["redirect_uri"])
    assert (location.scheme, location.netloc, location.path) == (expected.scheme, expected.netloc, expected.path)
    query = parse_qs(location.query)
    assert query["state"] == [params["state"]]
    for field, values in parse_qs(expected.query).items():
        assert query[field] == values
    return query


def code_request(browser, params):
    consent = authorize(browser, params)
    code, = callback_query(decide(browser, consent, "approve"), params)["code"]
    return {"grant_type": "authorization_code", "code": code, "client_id": params["client_id"],
            "redirect_uri": params["redirect_uri"], "code_verifier": VERIFIER, "resource": params["resource"]}


def token_request(browser, data, *, error=None):
    response = browser.post(TOKEN, data=data, headers={"Origin": CLIENT_ORIGIN})
    assert response.status_code == {None: 200, "invalid_client": 401}.get(error, 400), response.text
    assert "no-store" in response.headers["cache-control"]
    body = response.json()
    if error:
        assert body["error"] == error
        assert "access_token" not in body and "refresh_token" not in body
    else:
        assert body["token_type"].lower() == "bearer" and body["expires_in"] > 0
    return body


def test_discovery_and_token_endpoint_do_not_restore_a_device(web, browser):
    assert browser.post("/auth/dev").status_code == 303
    csrf = hidden(browser.get("/connections"), "csrf")
    assert browser.post("/auth/remember-device", data={"csrf": csrf}).status_code == 303
    web.conn.execute("UPDATE sessions SET expires_at=0")

    base = web.settings.base_url
    protected = browser.get("/.well-known/oauth-protected-resource/mcp").json()
    assert protected["resource"] == base + "/mcp" and protected["authorization_servers"] == [base]
    issuer = browser.get("/.well-known/oauth-authorization-server").json()
    assert "scopes_supported" not in issuer and "scopes_supported" not in protected
    assert issuer["issuer"] == base
    assert issuer["authorization_endpoint"] == base + AUTHORIZE and issuer["token_endpoint"] == base + TOKEN
    assert issuer["code_challenge_methods_supported"] == ["S256"]
    assert issuer["token_endpoint_auth_methods_supported"] == ["none"]
    assert "registration_endpoint" not in issuer and "revocation_endpoint" not in issuer
    assert browser.post("/register", json={"redirect_uris": [CALLBACK]}).status_code == 404
    assert set(issuer["grant_types_supported"]) == {"authorization_code", "refresh_token"}
    assert issuer["response_types_supported"] == ["code"]
    cross_origin = {"Origin": CLIENT_ORIGIN}
    assert browser.post("/.well-known/oauth-authorization-server", headers=cross_origin).status_code == 405
    assert browser.post("/auth/dev", headers=cross_origin).status_code == 403
    token_request(browser, {"client_id": "unregistered", "grant_type": "refresh_token"}, error="invalid_client")
    assert web.conn.execute("SELECT 1 FROM sessions WHERE expires_at>0").fetchone() is None
    assert browser.get("/connections").status_code == 200
    assert web.conn.execute("SELECT 1 FROM sessions WHERE expires_at>0").fetchone()


def test_login_resumes_consent_and_keeps_states_and_callback_csp_separate(web, browser, params):
    first = authorize(browser, params)
    assert first.status_code == 303 and urlsplit(first.headers["location"]).path == "/login"
    login = browser.get(first.headers["location"])
    resume = hidden(login, "resume")
    github_link = re.search(r'href="(/auth/github[^"]*)"', login.text)[1]
    github = browser.get(html.unescape(github_link))
    github_state, = parse_qs(urlsplit(github.headers["location"]).query)["state"]
    assert github_state == resume and github_state != params["state"]
    assert browser.get("/oauth_callback", params={"state": params["state"], "code": "unused"}).status_code == 400

    # The offline login fixture completes the same session transition as GitHub.
    resumed = browser.post("/auth/dev", data={"resume": resume})
    assert resumed.status_code == 303
    assert PENDING_COOKIE not in browser.cookies
    consent = browser.get(resumed.headers["location"])
    assert all(text in consent.text for text in ("Browser", "可读账户", "追加账本", "发起付费研究"))
    csp = consent.headers["content-security-policy"]
    form_action = next(rule.strip() for rule in csp.split(";") if rule.strip().startswith("form-action "))
    assert CLIENT_ORIGIN in form_action.split() and "https://other.example" not in form_action.split()
    assert CLIENT_ORIGIN not in login.headers["content-security-policy"]
    assert CLIENT_ORIGIN not in browser.get("/connections").headers["content-security-policy"]

    data = {"decision": "approve", "consent_id": hidden(consent, "consent_id")}
    assert browser.post(CONSENT, data=data).status_code == 403
    assert browser.post(CONSENT, data={**data, "csrf": hidden(consent, "csrf")},
                        headers={"Origin": CLIENT_ORIGIN}).status_code == 403
    assert browser.post(CONSENT, data={**data, "csrf": hidden(consent, "csrf"),
                                       "consent_id": data["consent_id"] + "x"}).status_code == 400
    forged = browser.get(CONSENT, params={"request": "0." + params["client_id"]})
    assert forged.status_code == 400 and "consent_id" not in forged.text
    denied = callback_query(decide(browser, consent, "deny"), params)
    assert denied["error"] == ["access_denied"] and "code" not in denied
    assert web.conn.execute("SELECT 1 FROM oauth_codes").fetchone() is None


@pytest.mark.parametrize("outcome,expected", [("owner", 303), ("other", 403), ("transport", 502)])
def test_github_callback_exchanges_bound_code_and_only_signs_in_owner(web, monkeypatch, outcome, expected):
    from dataclasses import replace
    from a_share_research.core.market_data import ProviderTransportError
    from a_share_research.core.providers import github_oauth

    settings = replace(web.settings, github_user_id="101", github_client_id="test-client",
                       github_client_secret="test-secret", dev_login=False)

    def exchange(**grant):
        assert grant == dict(client_id=settings.github_client_id, client_secret=settings.github_client_secret,
                             code="test-code", redirect_uri=settings.base_url + "/oauth_callback")
        return "test-access-token"

    def user(token):
        assert token == "test-access-token"
        if outcome == "transport":
            raise ProviderTransportError("GitHub unavailable")
        return {"id": 101 if outcome == "owner" else 102}

    monkeypatch.setattr(github_oauth, "exchange_code", exchange)
    monkeypatch.setattr(github_oauth, "fetch_user", user)
    with TestClient(web.create_app(settings_override=settings), base_url=settings.base_url,
                    follow_redirects=False) as client:
        start = client.get("/auth/github")
        state, = parse_qs(urlsplit(start.headers["location"]).query)["state"]
        response = client.get("/oauth_callback", params={"state": state, "code": "test-code"})
        assert response.status_code == expected
        assert ("session" in client.cookies) == (outcome == "owner")
        assert [row[0] for row in web.conn.execute("SELECT token_hash FROM sessions")] == (
            [oauth_store.token_hash(client.cookies["session"])] if outcome == "owner" else []
        )
        if outcome == "owner":
            assert response.headers["location"] == "/"
            assert STATE_COOKIE not in client.cookies


def test_home_login_ignores_abandoned_consent(web, browser, params):
    first = authorize(browser, params)
    abandoned = hidden(browser.get(first.headers["location"]), "resume")
    home_login = browser.get(browser.get("/").headers["location"])
    assert 'href="/auth/github"' in home_login.text and 'name="resume"' not in home_login.text
    github = browser.get("/auth/github")
    state, = parse_qs(urlsplit(github.headers["location"]).query)["state"]
    assert state != abandoned
    assert PENDING_COOKIE in browser.cookies
    assert browser.post("/auth/dev").headers["location"] == "/"
    assert PENDING_COOKIE not in browser.cookies


@pytest.mark.parametrize("change", ["revoke_client", "remove_callback"])
def test_login_discards_invalidated_authorization(web, browser, params, change):
    first = authorize(browser, params)
    resume = hidden(browser.get(first.headers["location"]), "resume")
    if change == "revoke_client":
        oauth_store.revoke_client(web.conn, params["client_id"])
    else:
        web.conn.execute("UPDATE oauth_clients SET redirect_uris='[]' WHERE client_id=?", (params["client_id"],))
    assert browser.post("/auth/dev", data={"resume": resume}).headers["location"] == "/"
    assert PENDING_COOKIE not in browser.cookies


def test_logout_clears_pending_authorization_and_login_state(web, browser, params):
    pending = authorize(browser, params)
    browser.post("/auth/dev")
    csrf = hidden(browser.get("/connections"), "csrf")
    # Cookies from an unfinished login can outlive the tab that started it.
    browser.cookies.update(pending.cookies)
    browser.get("/auth/github")
    assert PENDING_COOKIE in browser.cookies and STATE_COOKIE in browser.cookies
    assert browser.post("/logout", data={"csrf": csrf}).status_code == 303
    assert PENDING_COOKIE not in browser.cookies and STATE_COOKIE not in browser.cookies


def test_authorization_validates_client_callback_and_request_before_consent(browser, params):
    assert browser.post("/auth/dev").status_code == 303
    for change in ({"client_id": "unregistered"}, {"redirect_uri": CALLBACK + "2"}):
        response = browser.get(AUTHORIZE, params=params | change)
        assert response.status_code == 400 and "location" not in response.headers
        assert response.json()["error"] == "invalid_request"
    for change in ({"response_type": "token"}, {"code_challenge_method": "plain"},
                   {"code_challenge": ""}, {"resource": params["resource"] + "/other"}, {"resource": None}):
        response = browser.get(AUTHORIZE, params=params | change)
        if response.is_redirect:
            query = callback_query(response, params)
            assert "error" in query and "code" not in query
        else:
            assert response.status_code == 400


def test_pkce_exchange_binds_inputs_and_refresh_rotates_with_same_grant(web, browser, params):
    assert browser.post("/auth/dev").status_code == 303
    scope = "mcp offline_access"
    exchange = code_request(browser, params | {"scope": scope})
    browser.cookies.clear()
    for mismatch in ({"code_verifier": VERIFIER[::-1]}, {"client_id": "other"}):
        token_request(browser, exchange | mismatch, error="invalid_grant")
    token_request(browser, exchange | {"redirect_uri": REDIRECT}, error="invalid_request")
    tokens = token_request(browser, exchange | {"scope": scope, "client_secret": "", "client_assertion": ""})
    assert "scope" not in tokens
    token_request(browser, exchange, error="invalid_grant")

    resource = params["resource"]
    issued = oauth_store.live_token(web.conn, tokens["access_token"], "access")
    assert issued["resource"] == resource
    grant_id = issued["grant_id"]
    refresh = {"grant_type": "refresh_token", "client_id": "browser", "refresh_token": tokens["refresh_token"],
               "resource": resource}
    token_request(browser, refresh | {"client_id": "other"}, error="invalid_grant")
    # No scopes are granted, so a refresh cannot widen them.
    token_request(browser, refresh | {"scope": scope}, error="invalid_scope")
    implicit_resource = {key: value for key, value in refresh.items() if key != "resource"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(browser.post, TOKEN, data=implicit_resource) for _ in range(2)]
        accepted, rejected = sorted((r.result(timeout=10) for r in requests), key=lambda r: r.status_code)
    assert accepted.status_code == 200
    assert rejected.status_code == 400 and rejected.json()["error"] == "invalid_grant"
    rotated = accepted.json()
    assert "scope" not in rotated
    assert rotated["refresh_token"] != tokens["refresh_token"] and rotated["access_token"] != tokens["access_token"]
    assert oauth_store.live_token(web.conn, rotated["access_token"], "access")["grant_id"] == grant_id
    assert oauth_store.live_token(web.conn, rotated["refresh_token"], "access") is None
    token_request(browser, refresh, error="invalid_grant")


def test_token_endpoint_requires_a_registered_public_client(browser, params):
    for data in ({}, {"client_id": "unregistered"}):
        response = browser.post(TOKEN, data=data | {"grant_type": "refresh_token", "refresh_token": "x"})
        assert response.status_code == 401 and response.json()["error"] == "invalid_client"
        assert "no-store" in response.headers["cache-control"]
    token_request(browser, {"client_id": "browser", "grant_type": "client_credentials"}, error="invalid_request")


def test_retry_of_one_consent_reuses_only_its_code_and_grant(web, browser, params):
    browser.post("/auth/dev")
    consent = authorize(browser, params)
    other = params | {"client_id": "other", "redirect_uri": "https://other.example/callback", "state": "second-tab"}
    other_consent = authorize(browser, other)
    code = callback_query(decide(browser, consent, "approve"), params)["code"]
    assert callback_query(decide(browser, consent, "approve"), params)["code"] == code
    assert callback_query(decide(browser, other_consent, "approve"), other)["code"] != code
    assert web.conn.execute("SELECT COUNT(*) FROM oauth_codes").fetchone()[0] == 2
    assert web.conn.execute("SELECT COUNT(*) FROM api_keys WHERE kind='oauth'").fetchone()[0] == 2


@pytest.mark.parametrize("revoke", ["client", "grant"])
def test_owner_registration_and_revocation_stop_existing_credentials(web, browser, params, revoke):
    assert browser.get("/connections").headers["location"] == "/login"
    assert browser.post("/auth/dev").status_code == 303
    page = browser.get("/connections")
    csrf = hidden(page, "csrf")
    assert params["resource"] in page.text
    registration = {"name": "Registered", "redirect_uris": CALLBACK + "\n" + REDIRECT}
    assert browser.post("/connections/clients", data=registration).status_code == 403
    registered = browser.post("/connections/clients", data=registration | {"csrf": csrf})
    assert registered.status_code == 303
    client_id, = web.conn.execute("SELECT client_id FROM oauth_clients WHERE name='Registered'").fetchone()
    manager = browser.get("/connections")
    assert all(value in manager.text for value in (client_id, CALLBACK, REDIRECT))
    params = params | {"client_id": client_id}
    tokens = token_request(browser, code_request(browser, params))
    pending = code_request(browser, params)
    resource = params["resource"]
    grant_id = oauth_store.live_token(web.conn, tokens["access_token"], "access")["grant_id"]
    grant_ids = [row[0] for row in web.conn.execute("SELECT id FROM api_keys WHERE client=?", (client_id,))]
    assert grant_id in grant_ids
    if revoke == "client":
        action = "/connections/clients/revoke"
        assert browser.post(action, data={"client_id": client_id}).status_code == 403
        assert browser.post(action, data={"client_id": client_id, "csrf": csrf}).status_code == 303
        assert client_id not in browser.get("/connections").text
        response = browser.get(AUTHORIZE, params=params)
        assert response.status_code == 400 and "location" not in response.headers
        pending_error = refresh_error = "invalid_client"
    else:
        for key_id in grant_ids:
            action = f"/connections/grants/{key_id}/revoke"
            assert action in browser.get("/connections").text
            assert browser.post(action).status_code == 403
            assert browser.post(action, data={"csrf": csrf}).status_code == 303
            assert action not in browser.get("/connections").text
        assert web.conn.execute("SELECT revoked_at FROM api_keys WHERE id=?", (grant_id,)).fetchone()[0]
        pending_error = refresh_error = "invalid_grant"
    assert oauth_store.live_token(web.conn, tokens["access_token"], "access") is None
    token_request(browser, pending, error=pending_error)
    token_request(browser, {"grant_type": "refresh_token", "client_id": client_id, "resource": resource,
                            "refresh_token": tokens["refresh_token"]}, error=refresh_error)


def test_management_revokes_client_with_slash_in_id(web, browser):
    client_id = "browser/desktop"
    oauth_store.register_client(web.conn, client_id, "Browser", [CALLBACK])
    browser.post("/auth/dev")
    page = browser.get("/connections")
    action = "/connections/clients/revoke"
    assert f'action="{action}#connect-heading"' in page.text
    fields = {name: hidden(page, name) for name in ("client_id", "csrf")}
    assert fields["client_id"] == client_id
    assert browser.post(action, data=fields).status_code == 303
    assert oauth_store.get_client(web.conn, client_id) is None


def test_management_only_revokes_mcp_grants_and_checks_registration(web, browser):
    mcp = api_keys.create(web.conn, "MCP assistant")
    owner = api_keys.create(web.conn, "Local owner", role="owner")
    proxy = legacy_web_proxy(web.conn, 'legacy-connections-web-pat')
    browser.post("/auth/dev")
    assert api_keys.WEB_PROXY_NAME in browser.get("/connections").text
    assert api_keys.strip_token(web.conn, proxy.key_id)
    page = browser.get("/connections")
    csrf = hidden(page, "csrf")
    assert "MCP assistant" in page.text and "Local owner" not in page.text and mcp not in page.text
    url = "/connections/grants/{}/revoke"
    assert api_keys.WEB_PROXY_NAME not in page.text and url.format(proxy.key_id) not in page.text
    assert browser.post(url.format(proxy.key_id), data={"csrf": csrf}).status_code == 303
    assert api_keys.web_proxy_principal(web.conn) == proxy
    owner_key = api_keys.authenticate(web.conn, owner)
    assert browser.post(url.format(owner_key.key_id), data={"csrf": csrf}).status_code == 303
    assert api_keys.authenticate(web.conn, owner) == owner_key
    assert api_keys.is_active(web.conn, owner_key.key_id)
    action = url.format(api_keys.authenticate(web.conn, mcp).key_id)
    assert browser.post(action).status_code == 403
    assert browser.post(action, data={"csrf": csrf}).status_code == 303
    assert api_keys.authenticate(web.conn, mcp) is None
    invalid = browser.post("/connections/clients", data={"name": "Browser", "redirect_uris": "https://*.example/cb",
                                                         "csrf": csrf})
    assert invalid.status_code == 400 and "通配" in invalid.text
    assert web.conn.execute("SELECT 1 FROM oauth_clients").fetchone() is None


def test_signed_tickets_reject_tampering_expiry_and_cross_purpose_replay(web, monkeypatch):
    from a_share_research import oauth
    from a_share_research.web_auth import AuthRouter

    secret = web.settings.session_secret
    now = [1_700_000_000]
    monkeypatch.setattr(oauth.time, "time", lambda: now[0])

    state_ticket = oauth.sign_ticket("oauth_state", secret, 600)
    assert oauth.verify_ticket(state_ticket, "oauth_state", secret) == ""
    assert oauth.verify_ticket(state_ticket, "consent", secret) is None

    auth = oauth.Authorization("browser", CALLBACK, web.settings.base_url + "/mcp", "a" * 43, "s")
    consent_ticket = oauth.sign_ticket("consent", secret, oauth.CONSENT_SECONDS, binding="sess-1", payload=auth.query())
    assert oauth.verify_ticket(consent_ticket, "consent", secret, binding="sess-1") == auth.query()
    assert oauth.Authorization.parse(auth.query()) == auth
    # Cross-binding and cross-purpose replays must fail.
    assert oauth.verify_ticket(consent_ticket, "consent", secret, binding="sess-2") is None
    assert oauth.verify_ticket(consent_ticket, "authorize", secret) is None
    assert oauth.verify_ticket(consent_ticket, "oauth_state", secret, binding="sess-1") is None
    assert oauth.verify_ticket(consent_ticket, "oauth_state", secret) is None

    # Tampering, malformed tokens, and expiry are rejected.
    mac, body = consent_ticket.split(".", 1)
    tampered = ("0" if mac[0] != "0" else "1") + mac[1:] + "." + body
    assert oauth.verify_ticket(tampered, "consent", secret, binding="sess-1") is None
    for malformed in ("", "no-dot", "deadbeef.only-one", "deadbeef.notdigit.nonce.payload"):
        assert oauth.verify_ticket(malformed, "consent", secret, binding="sess-1") is None
    now[0] += oauth.CONSENT_SECONDS + 1
    assert oauth.verify_ticket(consent_ticket, "consent", secret, binding="sess-1") is None
    assert oauth.verify_ticket(state_ticket, "oauth_state", secret) is None

    # AuthRouter.state_ok validates binding, HMAC, expiry, and non-ASCII resilience.
    now[0] = 1_700_000_000
    router = AuthRouter(lambda r: web.conn, lambda r: web.settings, lambda *a, **kw: None, None, asset_version="v1")
    state = router.new_state()
    assert router.state_ok(state, state) is True
    assert router.state_ok(state, "") is False
    assert router.state_ok(consent_ticket, consent_ticket) is False
    assert router.state_ok("非ASCII", state) is False
