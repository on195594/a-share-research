"""Browser session, GitHub sign-in and MCP OAuth routes for the owner Web app."""

import hashlib
import hmac
import logging
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams
from starlette.exceptions import HTTPException as StarletteHTTPException

from a_share_research import api_keys, db, oauth, oauth_store
from a_share_research.login_token import READONLY_PREFIX, SESSION_COOKIE
from a_share_research.core.market_data import ProviderTransportError


STATE_COOKIE = "oauth_state"
PENDING_COOKIE = "mcp_authorization"
LEDGER_RETURN_COOKIE = "resume_ledger"
SESSION_SECONDS = 8 * 3600
DEVICE_COOKIE = "remember_device"
DEVICE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
DEVICE_SECONDS = 30 * 24 * 3600


SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "x-frame-options": "DENY",
}


def _csp(form_action_extra: str | None = None) -> str:
    form_action = "form-action 'self' https://github.com"
    if form_action_extra:
        form_action += " " + form_action_extra
    return (f"default-src 'self'; {form_action}; base-uri 'none'; frame-ancestors 'none'; "
            "object-src 'none'; img-src 'self'")


def same_origin(request: Request, base_url: str) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site:
        return site == "same-origin"
    origin = request.headers.get("origin") or ""
    return origin == base_url


def login_required() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


class AuthRouter(APIRouter):
    """Use the page connection, settings and templates of the app serving each request."""

    def __init__(self, page_conn, page_settings, render, connections_page, *, asset_version: str):
        super().__init__()
        self.page_conn = page_conn
        self.page_settings = page_settings
        self.render = render
        self.asset_version = asset_version
        self.connections_page = connections_page
        self.add_api_route("/login", self.login, methods=["GET"])
        self.add_api_route("/auth/github", self.github_start, methods=["GET"])
        self.add_api_route("/oauth_callback", self.github_callback, methods=["GET"])
        self.add_api_route("/auth/dev", self.dev_login, methods=["POST"])
        self.add_api_route("/auth/remember-device", self.remember_device, methods=["POST"])
        self.add_api_route("/logout", self.logout, methods=["POST"])
        self.add_api_route("/.well-known/oauth-protected-resource/mcp", self.protected_resource, methods=["GET"])
        self.add_api_route("/.well-known/oauth-authorization-server", self.authorization_server, methods=["GET"])
        self.add_api_route("/oauth/authorize", self.authorize, methods=["GET"])
        self.add_api_route("/oauth/authorize", self.consent, methods=["POST"])
        self.add_api_route("/oauth/token", self.oauth_token, methods=["POST"])
        self.add_api_route("/connections/clients", self.register_client, methods=["POST"])
        self.add_api_route("/connections/clients/revoke", self.disconnect_client, methods=["POST"])
        self.add_api_route("/connections/grants/{grant_id}/revoke", self.disconnect_grant, methods=["POST"])

    async def guard(self, request: Request, call_next):
        settings = self.page_settings(request)
        path = request.scope["path"]
        host = request.headers.get("host", "").lower()
        probe = path in ("/health", "/ready")
        local_probe = probe and re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", host)
        if path != "/mcp" and not local_probe and host != urlsplit(settings.base_url).netloc.lower():
            return Response("Invalid Host header", status_code=403, media_type="text/plain")
        machine = path.startswith("/.well-known/") or path in ("/oauth/token", "/mcp")
        if request.method not in ("GET", "HEAD") and not machine and not same_origin(request, settings.base_url):
            return Response("Cross-origin request refused", status_code=403, media_type="text/plain")
        readonly = request.cookies.get(SESSION_COOKIE, "").startswith(READONLY_PREFIX)
        if readonly and (request.method not in ("GET", "HEAD") or path.startswith(("/auth/", "/oauth/"))
                         or path in ("/oauth_callback", "/mcp", "/account/evidence", "/account/ledger/new")):
            return Response("Read-only browser session", status_code=403, media_type="text/plain")
        # Restore only safe page reads, never use a device cookie as API/write authorization.
        restored = None
        if (not readonly and not machine and not probe and request.method in ("GET", "HEAD") and not path.startswith(("/static/", "/auth/"))
                and path != "/oauth_callback"
                and DEVICE_TOKEN.fullmatch(request.cookies.get(DEVICE_COOKIE, ""))):
            restored = await run_in_threadpool(self.restore_device, request)
        response = await call_next(request)
        if restored:
            token, age = restored
            self.set_cookie(response, SESSION_COOKIE, token, age, request)
        response.headers.update(SECURITY_HEADERS)
        response.headers["content-security-policy"] = _csp(form_action_extra=getattr(request.state, "consent_origin", None))
        if path == "/oauth/token":
            response.headers["cache-control"] = "no-store"
            response.headers["pragma"] = "no-cache"
        elif not path.startswith("/static/"):
            response.headers["cache-control"] = "no-store, no-transform"
        elif request.query_params.get("v") == self.asset_version:
            response.headers["cache-control"] = "public, max-age=31536000, immutable"
        return response

    def message(self, request: Request, session: str | None, title: str, text: str, status: int) -> HTMLResponse:
        return self.render(request, "message.html", session, status, title=title, text=text)

    def current_session(self, request: Request) -> str | None:
        conn = self.page_conn(request)
        settings = self.page_settings(request)
        token = getattr(request.state, "session_token", None) or request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        return oauth_store.active_session(conn, token, settings.github_user_id, time.time())

    def active_device(self, request: Request):
        conn = self.page_conn(request)
        settings = self.page_settings(request)
        token = request.cookies.get(DEVICE_COOKIE, "")
        if not DEVICE_TOKEN.fullmatch(token):
            return None
        return oauth_store.active_device(conn, token, settings.github_user_id, time.time())

    def restore_device(self, request: Request):
        conn = self.page_conn(request)
        if self.current_session(request):
            return None
        with db.transaction(conn):
            device = self.active_device(request)
            if not device:
                return None
            token = secrets.token_urlsafe(32)
            expires = min(time.time() + SESSION_SECONDS, device["expires_at"])
            oauth_store.purge_expired_sessions(conn, time.time())
            session_hash = oauth_store.token_hash(token)
            oauth_store.save_session(conn, session_hash, expires)
            oauth_store.link_device_session(conn, session_hash, device["token_hash"])
        request.state.session_token = token
        return token, max(1, int(expires - time.time()))

    def csrf_token(self, session: str, request: Request | None = None) -> str:
        settings = self.page_settings(request)
        return hmac.new(settings.session_secret.encode(), b"csrf:" + session.encode(), hashlib.sha256).hexdigest()

    def csrf_ok(self, session: str, supplied: str, request: Request | None = None) -> bool:
        return bool(re.fullmatch(r"[a-f0-9]{64}", supplied)) and hmac.compare_digest(supplied, self.csrf_token(session, request))

    def set_cookie(self, response: Response, name: str, value: str, age: int, request: Request | None = None) -> None:
        settings = self.page_settings(request)
        response.set_cookie(name, value, max_age=age, path="/", httponly=True, samesite="lax", secure=settings.secure)

    def pending_query(self, request: Request, state: str) -> str | None:
        settings = self.page_settings(request)
        ticket = request.cookies.get(PENDING_COOKIE)
        if state and ticket:
            return oauth.read_consent(ticket, "login:" + state, settings.session_secret)
        return None

    def after_login(self, request: Request | None, state: str) -> RedirectResponse:
        target = "/account/ledger/new" if request and request.cookies.get(LEDGER_RETURN_COOKIE) == "1" else "/"
        if request and (query := self.pending_query(request, state)):
            try:
                auth = self.registered_authorization(query, request)
            except oauth.OAuthError as exc:
                logging.getLogger(__name__).info("Discarding pending authorization: %s", exc)
            else:
                target = "/oauth/authorize?" + auth.query()
        response = RedirectResponse(target, status_code=303)
        if request and LEDGER_RETURN_COOKIE in request.cookies:
            response.delete_cookie(LEDGER_RETURN_COOKIE, path="/")
        if request and PENDING_COOKIE in request.cookies:
            response.delete_cookie(PENDING_COOKIE, path="/")
        return response

    def start_session(self, request: Request | None = None, state: str = "") -> RedirectResponse:
        conn = self.page_conn(request)
        token = secrets.token_urlsafe(32)
        with db.transaction(conn):
            now = time.time()
            oauth_store.purge_expired_sessions(conn, now)
            oauth_store.save_session(conn, oauth_store.token_hash(token), now + SESSION_SECONDS)
        response = self.after_login(request, state)
        self.set_cookie(response, SESSION_COOKIE, token, SESSION_SECONDS, request)
        if request is not None:
            request.state.session_token = token
        return response

    def login(self, request: Request, resume: str = ""):
        settings = self.page_settings(request)
        if self.current_session(request):
            return self.after_login(request, resume)
        return self.render(request, "login.html", None, dev_login=settings.dev_login, resume=resume)

    def _sign(self, message: str, request: Request | None = None) -> str:
        settings = self.page_settings(request)
        return hmac.new(settings.session_secret.encode(), b"oauth:" + message.encode(), hashlib.sha256).hexdigest()

    def new_state(self, request: Request | None = None) -> str:
        # Self-verifying (nonce.expiry.mac): no server-side table an anonymous client could fill.
        message = f"{secrets.token_urlsafe(16)}.{int(time.time()) + 600}"
        return f"{message}.{self._sign(message, request)}"

    def state_ok(self, state: str, bound: str, request: Request | None = None) -> bool:
        message, _, mac = state.rpartition(".")
        expiry = message.rpartition(".")[2]
        return (bool(bound) and hmac.compare_digest(state, bound) and hmac.compare_digest(mac, self._sign(message, request))
                and expiry.isdigit() and int(expiry) > time.time())

    def github_start(self, request: Request, resume: str = ""):
        settings = self.page_settings(request)
        state = resume if self.pending_query(request, resume) else self.new_state(request)
        response = RedirectResponse("https://github.com/login/oauth/authorize?" + urlencode({
            "client_id": settings.github_client_id, "redirect_uri": settings.base_url + "/oauth_callback",
            "state": state, "allow_signup": "false",
        }), status_code=303)
        self.set_cookie(response, STATE_COOKIE, state, 600, request)  # binds the state to this browser
        return response

    def github_callback(self, request: Request, code: str = "", state: str = ""):
        settings = self.page_settings(request)
        if not (code and self.state_ok(state, request.cookies.get(STATE_COOKIE, ""), request)):
            return self.message(request, None, "登录已过期", "请回到首页重新登录。", 400)
        try:
            user_id = oauth.github_user_id(client_id=settings.github_client_id, client_secret=settings.github_client_secret,
                                          code=code, redirect_uri=settings.base_url + "/oauth_callback")
        except ProviderTransportError:
            return self.message(request, None, "GitHub 登录失败", "暂时无法连接 GitHub，请稍后回到首页重试。", 502)
        if user_id != settings.github_user_id:
            return self.message(request, None, "该账号无权访问", "这是个人使用的站点，只允许所有者的 GitHub 账号登录。", 403)
        response = self.start_session(request, state)
        response.delete_cookie(STATE_COOKIE, path="/")
        return response

    def dev_login(self, request: Request, resume: str = Form("")):
        settings = self.page_settings(request)
        if not settings.dev_login:
            return Response("Not Found", status_code=404, media_type="text/plain")
        return self.start_session(request, resume)

    def remember_device(self, request: Request, csrf: str = Form(""), return_path: str = Form("/")):
        conn = self.page_conn(request)
        settings = self.page_settings(request)
        session = self.current_session(request)
        if not session:
            return login_required()
        if not self.csrf_ok(session, csrf, request):
            return self.message(request, session, "页面已过期", "请刷新页面后重试。", 403)
        # Only a local ASCII path, never a URL, query or backslash-based network path.
        destination = return_path if re.fullmatch(r"/[A-Za-z0-9/_.*-]*", return_path) and not return_path.startswith("//") else "/"
        # Production persistent credentials require HTTPS; local development remains testable.
        if not settings.secure and not settings.dev_login:
            return self.message(request, session, "需要安全连接", "请通过 HTTPS 登记此设备。", 403)
        with db.transaction(conn):
            # A concurrent logout may have revoked the session before this write acquired its lock.
            if not self.current_session(request):
                return login_required()
            if self.active_device(request):
                return RedirectResponse(destination, status_code=303)
            token = secrets.token_urlsafe(32)
            oauth_store.remember_device(conn, session, oauth_store.token_hash(token), settings.github_user_id,
                                        time.time() + DEVICE_SECONDS)
        response = RedirectResponse(destination, status_code=303)
        self.set_cookie(response, DEVICE_COOKIE, token, DEVICE_SECONDS, request)
        return response

    def logout(self, request: Request, csrf: str = Form("")):
        conn = self.page_conn(request)
        session = self.current_session(request)
        if not session or not self.csrf_ok(session, csrf, request):
            return self.message(request, session, "页面已过期", "请刷新页面后再退出。", 403)
        with db.transaction(conn):
            if linked := oauth_store.linked_device(conn, session):
                oauth_store.revoke_device(conn, linked)
            if device := self.active_device(request):
                oauth_store.revoke_device(conn, device["token_hash"])
            oauth_store.delete_session(conn, session)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(DEVICE_COOKIE, path="/")
        response.delete_cookie(LEDGER_RETURN_COOKIE, path="/")
        response.delete_cookie(PENDING_COOKIE, path="/")
        response.delete_cookie(STATE_COOKIE, path="/")
        return response

    def protected_resource(self, request: Request):
        settings = self.page_settings(request)
        return {"resource": settings.base_url + "/mcp", "authorization_servers": [settings.base_url]}

    def authorization_server(self, request: Request):
        settings = self.page_settings(request)
        return {"issuer": settings.base_url, "authorization_endpoint": settings.base_url + "/oauth/authorize",
                "token_endpoint": settings.base_url + "/oauth/token", "grant_types_supported": ["authorization_code", "refresh_token"],
                "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"]}

    def owner_form_error(self, request: Request, session: str | None, csrf: str):
        if not session:
            return login_required()
        if not self.csrf_ok(session, csrf, request):
            return self.message(request, session, "页面已过期", "请刷新页面后重试。", 403)
        return None

    def authorize(self, request: Request):
        conn = self.page_conn(request)
        settings = self.page_settings(request)
        session = self.current_session(request)
        params = request.query_params
        client = oauth_store.get_client(conn, params.get("client_id", ""))
        uri = params.get("redirect_uri", "")
        if (len(params.getlist("client_id")) != 1 or len(params.getlist("redirect_uri")) != 1
                or not client or uri not in client["redirect_uris"]):
            return self.message(request, session, "无法授权", "客户端或回调地址未登记，或客户端已撤销。", 400)
        try:
            origin = oauth.redirect_origin(uri)
        except ValueError as exc:
            return self.message(request, session, "无法授权", str(exc), 400)
        try:
            if len(params) != len(params.multi_items()):
                raise oauth.OAuthError("invalid_request", "授权参数重复。")
            auth = oauth.Authorization.parse(params, settings.base_url + "/mcp")
        except oauth.OAuthError as exc:
            state = params.get("state") if len(params.getlist("state")) == 1 else None
            return RedirectResponse(oauth.callback(uri, state, error=exc.error), status_code=302)

        if not session:
            state = self.new_state(request)
            ticket = oauth.consent_form(auth, "login:" + state, settings.session_secret)
            if len(ticket) > 3800:  # Leave room for cookie attributes in the browser's 4 KiB limit.
                return self.message(request, None, "无法保存待授权请求", "请先登录，再从客户端重新连接。", 400)
            response = RedirectResponse("/login?" + urlencode({"resume": state}), status_code=303)
            self.set_cookie(response, PENDING_COOKIE, ticket, oauth.CONSENT_SECONDS, request)
            return response
        request.state.consent_origin = origin
        return self.render(request, "oauth_consent.html", session, client=client, redirect_uri=uri,
                           consent_id=oauth.consent_form(auth, session, settings.session_secret))

    def registered_authorization(self, query: str, request: Request | None = None) -> oauth.Authorization:
        conn = self.page_conn(request)
        settings = self.page_settings(request)
        auth = oauth.Authorization.parse(QueryParams(query), settings.base_url + "/mcp")
        client = oauth_store.get_client(conn, auth.client_id)
        if not client or auth.redirect_uri not in client["redirect_uris"]:
            raise oauth.OAuthError("invalid_request", "客户端或回调地址已失效，请从客户端重新连接。")
        return auth

    def consent(self, request: Request, csrf: str = Form(""), consent_id: str = Form(""), decision: str = Form("")):
        conn = self.page_conn(request)
        settings = self.page_settings(request)
        session = self.current_session(request)
        if error := self.owner_form_error(request, session, csrf):
            return error
        query = oauth.read_consent(consent_id, session, settings.session_secret)
        if not query or decision not in ("approve", "deny"):
            return self.message(request, session, "无法授权", "同意页已失效，请从客户端重新连接。", 400)
        try:
            auth = self.registered_authorization(query, request)
        except oauth.OAuthError as exc:
            return self.message(request, session, "无法授权", str(exc), 400)
        if decision == "deny":
            target = oauth.callback(auth.redirect_uri, auth.state, error="access_denied")
        else:
            try:
                code = oauth.approve(conn, auth, consent_id, settings.session_secret)
            except oauth.OAuthError as exc:
                return self.message(request, session, "无法授权", str(exc), 400)
            target = oauth.callback(auth.redirect_uri, auth.state, code=code)
        return RedirectResponse(target, status_code=302)

    async def oauth_token(self, request: Request):
        conn = self.page_conn(request)
        settings = self.page_settings(request)
        try:
            if "authorization" in request.headers:
                raise oauth.OAuthError("invalid_client", "public clients use token_endpoint_auth_method none")
            if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/x-www-form-urlencoded":
                raise oauth.OAuthError("invalid_request", "use application/x-www-form-urlencoded")
            try:
                form = await request.form()
            except StarletteHTTPException as exc:
                raise oauth.OAuthError("invalid_request", "invalid form body") from exc
            if len(form) != len(form.multi_items()):
                raise oauth.OAuthError("invalid_request", "duplicate token request parameter")
            if form.get("client_secret") or form.get("client_assertion"):
                raise oauth.OAuthError("invalid_client", "public clients use token_endpoint_auth_method none")
            return await run_in_threadpool(oauth.exchange, conn, form, settings.base_url + "/mcp")
        except oauth.OAuthError as exc:
            return JSONResponse({"error": exc.error, "error_description": str(exc)}, status_code=400)

    def register_client(self, request: Request, csrf: str = Form(""), name: str = Form(""), redirect_uris: str = Form("")):
        conn = self.page_conn(request)
        session = self.current_session(request)
        if error := self.owner_form_error(request, session, csrf):
            return error
        name = name.strip()
        uris = list(dict.fromkeys(line.strip() for line in redirect_uris.splitlines() if line.strip()))
        try:
            if not 1 <= len(name) <= 80 or not name.isprintable():
                raise ValueError("客户端名称须为 1–80 个可打印字符。")
            if not uris:
                raise ValueError("请填写至少一个回调地址。")
            for uri in uris:
                oauth.redirect_origin(uri)
        except ValueError as exc:
            return self.connections_page(request, session, 400, error=str(exc), client_name=name, redirect_uris=redirect_uris)
        with db.transaction(conn):
            if not any(client["name"] == name and set(client["redirect_uris"]) == set(uris) for client in oauth_store.clients(conn)):
                oauth_store.register_client(conn, secrets.token_urlsafe(18), name, uris)
        return RedirectResponse("/connections", status_code=303)

    def disconnect_client(self, request: Request, client_id: str = Form(...), csrf: str = Form("")):
        conn = self.page_conn(request)
        if error := self.owner_form_error(request, self.current_session(request), csrf):
            return error
        oauth_store.revoke_client(conn, client_id)
        return RedirectResponse("/connections", status_code=303)

    def disconnect_grant(self, request: Request, grant_id: int, csrf: str = Form("")):
        conn = self.page_conn(request)
        if error := self.owner_form_error(request, self.current_session(request), csrf):
            return error
        with db.transaction(conn):
            if any(row["id"] == grant_id for row in oauth_store.mcp_grants(conn)):
                api_keys.revoke(conn, grant_id)
        return RedirectResponse("/connections", status_code=303)
