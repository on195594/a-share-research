"""Owner web pages, OAuth authorization and the public MCP endpoint."""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Self, get_args
from urllib.parse import urlencode, urlsplit

import requests
from fastapi import APIRouter, FastAPI, Form, Request, Query
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams
from starlette.exceptions import HTTPException as StarletteHTTPException

from a_share_research import report as report_body
from a_share_research import charts, db, batches, companies as company_data, service, reading
from a_share_research import stock_codes, api_keys, oauth, oauth_store, skill_bundle, template_filters
from a_share_research import web_account
from a_share_research.login_token import READONLY_PREFIX
from a_share_research.tools.control import Gate
from a_share_research.tools.remote_mcp import mcp_router
from a_share_research.evidence import report_source_view, citation_link

HERE = Path(__file__).parent
SESSION_COOKIE = "session"
STATE_COOKIE = "oauth_state"
PENDING_COOKIE = "mcp_authorization"
LEDGER_RETURN_COOKIE = "resume_ledger"
SESSION_SECONDS = 8 * 3600
DEVICE_COOKIE = "remember_device"
DEVICE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
DEVICE_SECONDS = 30 * 24 * 3600
STEPS = {"gather": "取资料", "explore": "补读披露与计算", "compose": "撰写报告", "review": "独立复核", "repair": "按复核意见修改",
         "price": "计算价格参考"}
SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "x-frame-options": "DENY",
}


@dataclass(frozen=True)
class Settings:
    base_url: str
    session_secret: str
    dev_login: bool
    github_client_id: str
    github_client_secret: str
    github_user_id: str

    @classmethod
    def from_env(cls) -> Self:
        base_url = os.environ.get("PUBLIC_BASE_URL", "")
        try:
            url = urlsplit(base_url)
            # Accessing port also validates its syntax and range.
            _ = url.port
            valid = (url.scheme in ("http", "https") and url.hostname and url.username is None
                     and url.path in ("", "/") and "?" not in base_url and "#" not in base_url)
        except ValueError:
            valid = False
        if not valid:
            raise SystemExit("PUBLIC_BASE_URL must be an absolute http(s) origin")
        settings = cls(
            base_url=base_url.rstrip("/"),
            session_secret=os.environ.get("SESSION_SECRET", ""),
            dev_login=os.environ.get("DEV_LOGIN") == "1",
            github_client_id=os.environ.get("GITHUB_CLIENT_ID", ""),
            github_client_secret=os.environ.get("GITHUB_CLIENT_SECRET", ""),
            github_user_id=os.environ.get("GITHUB_USER_ID", ""),
        )
        if len(settings.session_secret) < 32:
            raise SystemExit("SESSION_SECRET must be at least 32 characters")
        if settings.dev_login and url.hostname not in ("127.0.0.1", "localhost"):
            raise SystemExit("DEV_LOGIN is only allowed on a loopback PUBLIC_BASE_URL")
        if not settings.dev_login and not (
            settings.github_client_id and settings.github_client_secret and settings.github_user_id.isdigit()
        ):
            raise SystemExit("GitHub OAuth settings are required")
        return settings

    @property
    def secure(self) -> bool:
        return urlsplit(self.base_url).scheme == "https"


def _open_web_database(path: Path, *, read_only=False) -> sqlite3.Connection:
    connection = db.open(path, read_only=read_only)
    try:
        api_keys.assert_no_active_research_keys(connection)
    except (sqlite3.Error, RuntimeError):
        connection.close()
        raise
    return connection


class ThreadLocalConnectionProxy:
    """Forward connection access to one SQLite connection per calling thread."""

    def __init__(self, path: Path | None = None):
        self._path = path or db.DATA / "app.db"
        self._local = threading.local()

    def __getattr__(self, name):
        connection = getattr(self._local, "conn", None)
        if connection is None:
            connection = self._local.conn = _open_web_database(self._path)
        return getattr(connection, name)


settings = Settings.from_env()
pages = APIRouter()
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters.update(template_filters.FILTERS)
# Busts browser caches of the stylesheet and script on each deploy that changes them.
ASSET_VERSION = hashlib.sha256(b"".join(path.read_bytes() for path in sorted((HERE / "static").iterdir())
                                        if path.suffix in (".js", ".css"))).hexdigest()[:12]
templates.env.globals["asset_version"] = ASSET_VERSION
templates.env.globals["funnel_chart"] = charts.funnel
templates.env.globals["citation_link"] = citation_link
templates.env.globals["report_source_view"] = report_source_view
templates.env.globals["stance_decision"] = reading.stance_decision
templates.env.globals["batch_status_labels"] = batches.STATUS_LABELS
conn = ThreadLocalConnectionProxy()


def _page_conn(request: Request | None):
    if request is not None and (instance := request.scope.get("app")) and instance.state.page_conn is not None:
        return instance.state.page_conn
    return conn


def _page_settings(request: Request | None):
    if request is not None and (instance := request.scope.get("app")) and instance.state.settings is not None:
        return instance.state.settings
    return settings


# ---------- security ----------

def _csp(form_action_extra: str | None = None) -> str:
    form_action = "form-action 'self' https://github.com"
    if form_action_extra:
        form_action += " " + form_action_extra
    return (f"default-src 'self'; {form_action}; base-uri 'none'; frame-ancestors 'none'; "
            "object-src 'none'; img-src 'self'")


async def guard(request: Request, call_next):
    settings = _page_settings(request)
    path = request.scope["path"]
    host = request.headers.get("host", "").lower()
    probe = path in ("/health", "/ready")
    local_probe = probe and re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", host)
    if path != "/mcp" and not local_probe and host != urlsplit(settings.base_url).netloc.lower():
        return Response("Invalid Host header", status_code=403, media_type="text/plain")
    machine = path.startswith("/.well-known/") or path in ("/oauth/token", "/mcp")
    if request.method not in ("GET", "HEAD") and not machine and not same_origin(request):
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
        restored = await run_in_threadpool(restore_device, request)
    response = await call_next(request)
    if restored:
        token, age = restored
        set_cookie(response, SESSION_COOKIE, token, age, request)
    response.headers.update(SECURITY_HEADERS)
    response.headers["content-security-policy"] = _csp(form_action_extra=getattr(request.state, "consent_origin", None))
    if path == "/oauth/token":
        response.headers["cache-control"] = "no-store"
        response.headers["pragma"] = "no-cache"
    elif not path.startswith("/static/"):
        response.headers["cache-control"] = "no-store, no-transform"
    elif request.query_params.get("v") == ASSET_VERSION:
        response.headers["cache-control"] = "public, max-age=31536000, immutable"
    return response


def same_origin(request: Request) -> bool:
    settings = _page_settings(request)
    site = request.headers.get("sec-fetch-site")
    if site:
        return site == "same-origin"
    origin = request.headers.get("origin") or ""
    return origin == settings.base_url


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def current_session(request: Request) -> str | None:
    conn = _page_conn(request)
    settings = _page_settings(request)
    token = getattr(request.state, "session_token", None) or request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    row = conn.execute(
        "SELECT s.token_hash, CASE WHEN ds.session_hash IS NULL THEN s.expires_at"
        " ELSE min(s.expires_at, d.expires_at) END AS expires_at FROM sessions s"
        " LEFT JOIN device_sessions ds ON ds.session_hash = s.token_hash"
        " LEFT JOIN remembered_devices d ON d.token_hash = ds.device_hash"
        " WHERE s.token_hash = ? AND (ds.session_hash IS NULL OR d.owner_id = ?)",
        (_hash(token), settings.github_user_id),
    ).fetchone()
    if row is None or row["expires_at"] <= time.time():
        return None
    return row["token_hash"]


def active_device(request: Request):
    conn = _page_conn(request)
    settings = _page_settings(request)
    token = request.cookies.get(DEVICE_COOKIE, "")
    if not DEVICE_TOKEN.fullmatch(token):
        return None
    return conn.execute("SELECT token_hash, expires_at FROM remembered_devices "
                        "WHERE token_hash=? AND owner_id=? AND expires_at>?",
                        (_hash(token), settings.github_user_id, time.time())).fetchone()


def restore_device(request: Request):
    conn = _page_conn(request)
    if current_session(request):
        return None
    with db.transaction(conn):
        device = active_device(request)
        if not device:
            return None
        token = secrets.token_urlsafe(32)
        expires = min(time.time() + SESSION_SECONDS, device["expires_at"])
        conn.execute("DELETE FROM device_sessions WHERE session_hash IN "
                     "(SELECT token_hash FROM sessions WHERE expires_at<=?)", (time.time(),))
        conn.execute("DELETE FROM sessions WHERE expires_at<=?", (time.time(),))
        conn.execute("INSERT INTO sessions VALUES (?, ?)", (_hash(token), expires))
        conn.execute("INSERT INTO device_sessions VALUES (?, ?)", (_hash(token), device["token_hash"]))
    request.state.session_token = token
    return token, max(1, int(expires - time.time()))


def revoke_device(device_hash: str, request: Request | None = None):
    conn = _page_conn(request)
    conn.execute("DELETE FROM sessions WHERE token_hash IN "
                 "(SELECT session_hash FROM device_sessions WHERE device_hash=?)", (device_hash,))
    conn.execute("DELETE FROM device_sessions WHERE device_hash=?", (device_hash,))
    conn.execute("DELETE FROM remembered_devices WHERE token_hash=?", (device_hash,))


def csrf_token(session: str, request: Request | None = None) -> str:
    settings = _page_settings(request)
    return hmac.new(settings.session_secret.encode(), b"csrf:" + session.encode(), hashlib.sha256).hexdigest()


def csrf_ok(session: str, supplied: str, request: Request | None = None) -> bool:
    return bool(re.fullmatch(r"[a-f0-9]{64}", supplied)) and hmac.compare_digest(supplied, csrf_token(session, request))


def set_cookie(response: Response, name: str, value: str, age: int, request: Request | None = None) -> None:
    settings = _page_settings(request)
    response.set_cookie(name, value, max_age=age, path="/", httponly=True, samesite="lax", secure=settings.secure)


def pending_query(request: Request, state: str) -> str | None:
    settings = _page_settings(request)
    ticket = request.cookies.get(PENDING_COOKIE)
    if state and ticket:
        return oauth.read_consent(ticket, "login:" + state, settings.session_secret)
    return None


def after_login(request: Request | None, state: str) -> RedirectResponse:
    target = "/account/ledger/new" if request and request.cookies.get(LEDGER_RETURN_COOKIE) == "1" else "/"
    if request and (query := pending_query(request, state)):
        try:
            auth = registered_authorization(query, request)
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


def start_session(request: Request | None = None, state: str = "") -> RedirectResponse:
    conn = _page_conn(request)
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
    conn.execute("INSERT INTO sessions VALUES (?, ?)", (_hash(token), time.time() + SESSION_SECONDS))
    response = after_login(request, state)
    set_cookie(response, SESSION_COOKIE, token, SESSION_SECONDS, request)
    if request is not None:
        request.state.session_token = token
    return response


def render(request: Request, name: str, session: str | None, status: int = 200, **context) -> HTMLResponse:
    context |= {"csrf": csrf_token(session, request) if session else "", "steps": STEPS}
    return templates.TemplateResponse(request, name, context, status_code=status)


def message(request: Request, session: str | None, title: str, text: str, status: int) -> HTMLResponse:
    return render(request, "message.html", session, status, title=title, text=text)


def not_found(request: Request, session: str | None, text: str = "这个页面不存在，可能链接有误。") -> HTMLResponse:
    return message(request, session, "没有找到", text, 404)


def login_required() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


# ---------- login ----------

@pages.get("/login")
def login(request: Request, resume: str = ""):
    settings = _page_settings(request)
    if current_session(request):
        return after_login(request, resume)
    return render(request, "login.html", None, dev_login=settings.dev_login, resume=resume)


def _sign(message: str, request: Request | None = None) -> str:
    settings = _page_settings(request)
    return hmac.new(settings.session_secret.encode(), b"oauth:" + message.encode(), hashlib.sha256).hexdigest()


def new_state(request: Request | None = None) -> str:
    # Self-verifying (nonce.expiry.mac): no server-side table an anonymous client could fill.
    message = f"{secrets.token_urlsafe(16)}.{int(time.time()) + 600}"
    return f"{message}.{_sign(message, request)}"


def state_ok(state: str, bound: str, request: Request | None = None) -> bool:
    message, _, mac = state.rpartition(".")
    expiry = message.rpartition(".")[2]
    return (bool(bound) and hmac.compare_digest(state, bound) and hmac.compare_digest(mac, _sign(message, request))
            and expiry.isdigit() and int(expiry) > time.time())


@pages.get("/auth/github")
def github_start(request: Request, resume: str = ""):
    settings = _page_settings(request)
    state = resume if pending_query(request, resume) else new_state(request)
    response = RedirectResponse("https://github.com/login/oauth/authorize?" + urlencode({
        "client_id": settings.github_client_id, "redirect_uri": settings.base_url + "/oauth_callback",
        "state": state, "allow_signup": "false",
    }), status_code=303)
    set_cookie(response, STATE_COOKIE, state, 600, request)  # binds the state to this browser
    return response


@pages.get("/oauth_callback")
def github_callback(request: Request, code: str = "", state: str = ""):
    settings = _page_settings(request)
    if not (code and state_ok(state, request.cookies.get(STATE_COOKIE, ""), request)):
        return message(request, None, "登录已过期", "请回到首页重新登录。", 400)
    try:
        token = requests.post("https://github.com/login/oauth/access_token", timeout=10, headers={
            "Accept": "application/json"}, data={
            "client_id": settings.github_client_id, "client_secret": settings.github_client_secret,
            "code": code, "redirect_uri": settings.base_url + "/oauth_callback",
        }).json()["access_token"]
        user = requests.get("https://api.github.com/user", timeout=10, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}).json()
    except (requests.RequestException, KeyError, ValueError):
        return message(request, None, "GitHub 登录失败", "暂时无法连接 GitHub，请稍后回到首页重试。", 502)
    if str(user.get("id")) != settings.github_user_id:
        return message(request, None, "该账号无权访问", "这是个人使用的站点，只允许所有者的 GitHub 账号登录。", 403)
    response = start_session(request, state)
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


@pages.post("/auth/dev")
def dev_login(request: Request, resume: str = Form("")):
    settings = _page_settings(request)
    if not settings.dev_login:
        return Response("Not Found", status_code=404, media_type="text/plain")
    return start_session(request, resume)


@pages.post("/auth/remember-device")
def remember_device(request: Request, csrf: str = Form(""), return_path: str = Form("/")):
    conn = _page_conn(request)
    settings = _page_settings(request)
    session = current_session(request)
    if not session:
        return login_required()
    if not csrf_ok(session, csrf, request):
        return message(request, session, "页面已过期", "请刷新页面后重试。", 403)
    # Only a local ASCII path, never a URL, query or backslash-based network path.
    destination = return_path if re.fullmatch(r"/[A-Za-z0-9/_.*-]*", return_path) and not return_path.startswith("//") else "/"
    # Production persistent credentials require HTTPS; local development remains testable.
    if not settings.secure and not settings.dev_login:
        return message(request, session, "需要安全连接", "请通过 HTTPS 登记此设备。", 403)
    with db.transaction(conn):
        # A concurrent logout may have revoked the session before this write acquired its lock.
        if not current_session(request):
            return login_required()
        if active_device(request):
            return RedirectResponse(destination, status_code=303)
        # A retried registration without its response cookie replaces, rather than orphans,
        # the previous credential belonging to this session.
        linked = conn.execute("SELECT device_hash FROM device_sessions WHERE session_hash=?", (session,)).fetchone()
        if linked:
            expiry = conn.execute("SELECT expires_at FROM sessions WHERE token_hash=?", (session,)).fetchone()[0]
            revoke_device(linked["device_hash"], request)
            conn.execute("INSERT INTO sessions VALUES (?, ?)", (session, expiry))
        token = secrets.token_urlsafe(32)
        conn.execute("INSERT INTO remembered_devices VALUES (?, ?, ?)",
                     (_hash(token), settings.github_user_id, time.time() + DEVICE_SECONDS))
        conn.execute("INSERT OR REPLACE INTO device_sessions VALUES (?, ?)", (session, _hash(token)))
    response = RedirectResponse(destination, status_code=303)
    set_cookie(response, DEVICE_COOKIE, token, DEVICE_SECONDS, request)
    return response


@pages.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    conn = _page_conn(request)
    session = current_session(request)
    if not session or not csrf_ok(session, csrf, request):
        return message(request, session, "页面已过期", "请刷新页面后再退出。", 403)
    with db.transaction(conn):
        linked = conn.execute("SELECT device_hash FROM device_sessions WHERE session_hash=?", (session,)).fetchone()
        if linked:
            revoke_device(linked["device_hash"], request)
        device = active_device(request)
        if device:
            revoke_device(device["token_hash"], request)
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (session,))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(DEVICE_COOKIE, path="/")
    response.delete_cookie(LEDGER_RETURN_COOKIE, path="/")
    response.delete_cookie(PENDING_COOKIE, path="/")
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


# ---------- MCP OAuth ----------

@pages.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource(request: Request):
    settings = _page_settings(request)
    return {"resource": settings.base_url + "/mcp", "authorization_servers": [settings.base_url]}


@pages.get("/.well-known/oauth-authorization-server")
def authorization_server(request: Request):
    settings = _page_settings(request)
    return {"issuer": settings.base_url, "authorization_endpoint": settings.base_url + "/oauth/authorize",
            "token_endpoint": settings.base_url + "/oauth/token", "grant_types_supported": ["authorization_code", "refresh_token"],
            "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"]}


def owner_form_error(request: Request, session: str | None, csrf: str):
    if not session:
        return login_required()
    if not csrf_ok(session, csrf, request):
        return message(request, session, "页面已过期", "请刷新页面后重试。", 403)
    return None


@pages.get("/oauth/authorize")
def authorize(request: Request):
    conn = _page_conn(request)
    settings = _page_settings(request)
    session = current_session(request)
    params = request.query_params
    client = oauth_store.get_client(conn, params.get("client_id", ""))
    uri = params.get("redirect_uri", "")
    if (len(params.getlist("client_id")) != 1 or len(params.getlist("redirect_uri")) != 1
            or not client or uri not in client["redirect_uris"]):
        return message(request, session, "无法授权", "客户端或回调地址未登记，或客户端已撤销。", 400)
    try:
        origin = oauth.redirect_origin(uri)
    except ValueError as exc:
        return message(request, session, "无法授权", str(exc), 400)
    try:
        if len(params) != len(params.multi_items()):
            raise oauth.OAuthError("invalid_request", "授权参数重复。")
        auth = oauth.Authorization.parse(params, settings.base_url + "/mcp")
    except oauth.OAuthError as exc:
        state = params.get("state") if len(params.getlist("state")) == 1 else None
        return RedirectResponse(oauth.callback(uri, state, error=exc.error), status_code=302)

    if not session:
        state = new_state(request)
        ticket = oauth.consent_form(auth, "login:" + state, settings.session_secret)
        if len(ticket) > 3800:  # Leave room for cookie attributes in the browser's 4 KiB limit.
            return message(request, None, "无法保存待授权请求", "请先登录，再从客户端重新连接。", 400)
        response = RedirectResponse("/login?" + urlencode({"resume": state}), status_code=303)
        set_cookie(response, PENDING_COOKIE, ticket, oauth.CONSENT_SECONDS, request)
        return response
    request.state.consent_origin = origin
    return render(request, "oauth_consent.html", session, client=client, redirect_uri=uri,
                  consent_id=oauth.consent_form(auth, session, settings.session_secret))


def registered_authorization(query: str, request: Request | None = None) -> oauth.Authorization:
    conn = _page_conn(request)
    settings = _page_settings(request)
    auth = oauth.Authorization.parse(QueryParams(query), settings.base_url + "/mcp")
    client = oauth_store.get_client(conn, auth.client_id)
    if not client or auth.redirect_uri not in client["redirect_uris"]:
        raise oauth.OAuthError("invalid_request", "客户端或回调地址已失效，请从客户端重新连接。")
    return auth


@pages.post("/oauth/authorize")
def consent(request: Request, csrf: str = Form(""), consent_id: str = Form(""), decision: str = Form("")):
    conn = _page_conn(request)
    settings = _page_settings(request)
    session = current_session(request)
    if error := owner_form_error(request, session, csrf):
        return error
    query = oauth.read_consent(consent_id, session, settings.session_secret)
    if not query or decision not in ("approve", "deny"):
        return message(request, session, "无法授权", "同意页已失效，请从客户端重新连接。", 400)
    try:
        auth = registered_authorization(query, request)
    except oauth.OAuthError as exc:
        return message(request, session, "无法授权", str(exc), 400)
    if decision == "deny":
        target = oauth.callback(auth.redirect_uri, auth.state, error="access_denied")
    else:
        try:
            code = oauth.approve(conn, auth, consent_id, settings.session_secret)
        except oauth.OAuthError as exc:
            return message(request, session, "无法授权", str(exc), 400)
        target = oauth.callback(auth.redirect_uri, auth.state, code=code)
    return RedirectResponse(target, status_code=302)


@pages.post("/oauth/token")
async def oauth_token(request: Request):
    conn = _page_conn(request)
    settings = _page_settings(request)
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


def _models_path(request: Request) -> Path:
    from a_share_research import model_profile
    instance = request.scope.get("app")
    database = getattr(instance.state, "database", None) if instance is not None else None
    return Path(database).parent / "models.json" if database is not None else model_profile.override_path()


def connections_page(request: Request, session: str, status: int = 200, **fields):
    conn = _page_conn(request)
    settings = _page_settings(request)
    device = active_device(request)
    device_until = datetime.fromtimestamp(device["expires_at"], db.SHANGHAI).strftime("%Y-%m-%d %H:%M") if device else ""
    from a_share_research import model_profile
    defaults = model_profile.PROFILE.roles
    try:
        active = model_profile.load_active(override=_models_path(request))
        roles, override = active.profile.roles, active.override_used
    except (OSError, ValueError) as exc:
        roles, override = defaults, True
        fields.setdefault("model_error", f"当前 models.json 无效，研究任务会失败：{exc}")
    display_roles = fields.pop("model_roles", None) or roles
    candidates = {role: sorted({defaults[role].model, display_roles[role].model, *(m.model for m in defaults.values())})
                  for role in defaults}
    return render(request, "connections.html", session, status, clients=oauth_store.clients(conn),
                  grants=oauth_store.mcp_grants(conn), resource=settings.base_url + "/mcp",
                  device_until=device_until, roles=display_roles, defaults=defaults,
                  override=override, candidates=candidates,
                  providers=sorted({m.provider for m in (*defaults.values(), *display_roles.values())}),
                  reasoning_levels=get_args(model_profile.Reasoning), **fields)


@pages.get("/connections")
def connections(request: Request):
    session = current_session(request)
    return connections_page(request, session) if session else login_required()


@pages.get("/connections/skill.zip")
def download_skill(request: Request):
    if not current_session(request):
        return login_required()
    return Response(skill_bundle.archive(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="a-share-{skill_bundle.version()}.zip"'})


@pages.post("/connections/clients")
def register_client(request: Request, csrf: str = Form(""), name: str = Form(""), redirect_uris: str = Form("")):
    conn = _page_conn(request)
    session = current_session(request)
    if error := owner_form_error(request, session, csrf):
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
        return connections_page(request, session, 400, error=str(exc), client_name=name, redirect_uris=redirect_uris)
    with db.transaction(conn):
        if not any(client["name"] == name and set(client["redirect_uris"]) == set(uris) for client in oauth_store.clients(conn)):
            oauth_store.register_client(conn, secrets.token_urlsafe(18), name, uris)
    return RedirectResponse("/connections", status_code=303)


@pages.post("/connections/models")
async def save_models(request: Request):
    from a_share_research import model_profile
    form = await request.form()
    session = current_session(request)
    if error := owner_form_error(request, session, str(form.get("csrf", ""))):
        return error
    conn = _page_conn(request)
    path = _models_path(request)
    if form.get("action") == "reset":
        roles = None
        raw_bytes = None
    else:
        submitted = {role: {key: str(form.get(f"{role}_{key}", "")).strip() for key in ("provider", "model", "reasoning", "max_tokens")}
                     for role in ("author", "reviewer")}
        try:
            roles = {role: model_profile.Model(**values | {"max_tokens": int(values["max_tokens"] or 0)})
                     for role, values in submitted.items()}
        except ValueError as exc:
            return connections_page(request, session, 400, model_error=f"模型配置无效：{exc}")
        if roles == model_profile.PROFILE.roles:
            raw_bytes = None
        else:
            raw_bytes = (json.dumps({role: model.model_dump() for role, model in roles.items()},
                                    ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        model_profile.publish_override_locked(conn, raw_bytes, target=path)
    except model_profile.InFlightTaskError as exc:
        return connections_page(request, session, 409, model_error=f"暂不能切换模型：{exc}", model_roles=roles)
    return RedirectResponse("/connections#models-heading", status_code=303)


@pages.post("/connections/clients/revoke")
def disconnect_client(request: Request, client_id: str = Form(...), csrf: str = Form("")):
    conn = _page_conn(request)
    if error := owner_form_error(request, current_session(request), csrf):
        return error
    oauth_store.revoke_client(conn, client_id)
    return RedirectResponse("/connections", status_code=303)


@pages.post("/connections/grants/{grant_id}/revoke")
def disconnect_grant(request: Request, grant_id: int, csrf: str = Form("")):
    conn = _page_conn(request)
    if error := owner_form_error(request, current_session(request), csrf):
        return error
    with db.transaction(conn):
        if any(row["id"] == grant_id for row in oauth_store.mcp_grants(conn)):
            api_keys.revoke(conn, grant_id)
    return RedirectResponse("/connections", status_code=303)


# ---------- pages ----------

def _prefers_json(request: Request) -> bool:
    # These owner pages default to HTML. Clients may explicitly prefer the original JSON view;
    # ?format=json lets a plain link open it without inlining a large record into the page.
    if request.query_params.get("format") == "json":
        return True
    weights = {}
    for item in request.headers.get("accept", "").lower().split(","):
        media_type, *params = (part.strip() for part in item.split(";"))
        if media_type not in ("text/html", "application/json"):
            continue
        quality = next((p[2:] for p in params if p.startswith("q=")), "1")
        if re.fullmatch(r"(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)", quality):
            weights[media_type] = float(quality)
    return weights.get("application/json", 0) > weights.get("text/html", 0)


def _owner_read(request, template, read, *args, extra=None):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    as_json = template is None or _prefers_json(request)
    try:
        view = read(conn, *args)
    except service.RequestError as exc:
        response = (JSONResponse({"detail": str(exc)}, status_code=exc.status) if as_json else
                    message(request, session, "无法读取记录", str(exc), exc.status))
    else:
        response = JSONResponse(view) if as_json else render(request, template, session, view=view,
                                                             **(extra(conn, view) if extra else {}))
    if template is not None:
        response.headers["Vary"] = "Accept"
    return response


def _overview():
    # Load policy-backed views only when a page needs them.
    from a_share_research import overview
    return overview


@pages.get("/portfolio/overview")
def portfolio_overview(request: Request):
    return _owner_read(request, "overview.html", _overview().portfolio_overview)


@pages.get("/stock/{code}/overview")
def company_overview(request: Request, code: str):
    return _owner_read(request, "overview.html", _overview().company_overview, code)


@pages.get("/policy/evaluations/{evaluation_id}")
def monitor_detail(request: Request, evaluation_id: int):
    return _owner_read(request, "monitor_detail.html", _overview().monitor_detail, evaluation_id)


@pages.get("/account/receipts/{receipt_id}")
def receipt_detail(request: Request, receipt_id: int):
    overview = _overview()
    return _owner_read(request, "receipt_detail.html", overview.receipt_detail, receipt_id,
                       extra=lambda conn, view: {"names": overview.code_names(
                           conn, view["account_id"], view["before"]["positions"].keys() | view["after"]["positions"].keys())})


async def _account_form(request: Request, page):
    session = current_session(request)
    if not session:
        response = login_required()
        if request.url.path == "/account/ledger/new":
            set_cookie(response, LEDGER_RETURN_COOKIE, "1", 600, request)
        return response
    enabled = _holdings_actions(request)
    if request.method == "POST":
        async with request.form() as form:
            if error := owner_form_error(request, session, str(form.get("csrf", ""))):
                return error
            return await page(request, session, enabled, render, form)
    return await page(request, session, enabled, render)


@pages.api_route("/account/evidence", methods=["GET", "POST"])
async def account_evidence(request: Request):
    return await _account_form(request, web_account.evidence_page)


@pages.api_route("/account/ledger/new", methods=["GET", "POST"])
async def ledger_new(request: Request):
    conn = _page_conn(request)
    return await _account_form(request, partial(web_account.ledger_page, connection=conn))


@pages.get("/account/nav")
async def account_nav(request: Request, start: str = "", end: str = ""):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    enabled = _holdings_actions(request)
    start, end = start.strip(), end.strip()
    context = dict(view=None, error=None, start=start, end=end)
    arguments = {key: value for key, value in (("start", start), ("end", end)) if value}
    try:
        for value in arguments.values():
            date.fromisoformat(value)
    except ValueError:
        context["error"] = "起点和终点须为 YYYY-MM-DD 格式的日期"
    if not enabled:
        context["error"] = "Web 账户读取未启用"
    elif context["error"] is None:
        from a_share_research.tools.registry import ToolError

        try:
            context["view"] = await web_account.invoke(request, "account_nav", arguments)
        except ToolError as exc:
            context["error"] = str(exc)
    overview = _overview()
    with db.transaction(conn, immediate=False):
        scores = overview.capital_scores(conn, overview.bound_scope(conn), nav_view=context["view"])
    return render(request, "nav.html", session, scores=scores, **context)


def _policy_page(request: Request, session: str, status: int = 200, **extra):
    conn = _page_conn(request)
    from a_share_research.policy.presentation import owner_view
    try:
        view=owner_view(conn)
    except sqlite3.Error:
        logging.getLogger(__name__).exception('Policy page storage read failed')
        return message(request,session,"暂时无法读取政策","政策记录暂时无法读取，请稍后重试。",503)
    parameters=(view['manifest'] or {}).get('parameters',{})
    return render(request,"policy.html",session,status,policy=view,parameters=parameters,
                  parameters_json=json.dumps(parameters,ensure_ascii=False,indent=2),
                  adjust_request_id=uuid.uuid4().hex,**extra)


@pages.get("/policy")
def policy_page(request: Request):
    if not (session := current_session(request)):
        return login_required()
    return _policy_page(request, session)


def _form_number(text: str, label: str):
    text = text.strip()
    if not text:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?", text):
        raise ValueError(f"{label}须为非负数字，不带千分位")
    value = Decimal(text)
    return int(value) if value == value.to_integral_value() else float(value)


@pages.post("/policy/parameters")
async def adjust_policy(request: Request):
    from a_share_research.policy import registry
    form = await request.form()
    session = current_session(request)
    if error := owner_form_error(request, session, str(form.get("csrf", ""))):
        return error
    try:
        changes = {field: _form_number(str(form.get(field, "")), label) for field, label in registry.ADJUSTABLE.items()
                   if field != "untradable_boards"}
        changes["untradable_boards"] = [str(value) for value in form.getlist("untradable_boards")]
        expected_id = int(str(form.get("expected_id", "")))
        request_id = str(form.get("request_id", ""))
        conn = _page_conn(request)
        registry.adjust(conn, changes, expected_id=expected_id, request_id=request_id)
    except ValueError as exc:
        status = exc.status if isinstance(exc, registry.PolicyError) else 422
        return _policy_page(request, session, status, adjust_error=str(exc))
    return RedirectResponse("/policy#policy-parameters", status_code=303)


@pages.get("/research-library")
def research_library(request: Request, q: str = "", history: bool = False, scope: str = "",
                     page: int = Query(1, ge=1, le=10000)):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    q = q.strip()
    whole_library = bool(q) and scope == "all"
    history = bool(q) and history
    results = reading.library_results(conn, q, history=history, whole_library=whole_library, page=page)
    base = {"q": q} if q else {}
    current = base | ({"history": "true"} if q and history else {}) | ({"scope": "all"} if q and whole_library else {})
    toggled = {k: v for k, v in current.items() if k != "history"} | ({} if history else {"history": "true"})
    return render(request, "research_library.html", session, q=q, history=history, whole_library=whole_library, page=page, **results,
                  history_url="/research-library?" + urlencode(toggled),
                  all_url="/research-library?" + urlencode(current | {"scope": "all"}),
                  previous_url="/research-library?" + urlencode(current | {"page": page - 1}),
                  next_url="/research-library?" + urlencode(current | {"page": page + 1}))


def home_page(request: Request, session: str, status: int = 200, **context) -> HTMLResponse:
    conn = _page_conn(request)
    overview = _overview()
    with db.transaction(conn, immediate=False):
        capital = overview.capital_recommendation(conn, overview.bound_scope(conn))
        alerts = overview.portfolio_alerts(conn)
    latest = reading.latest_reports(conn, include_checkpoint=False)
    companies = [r for r in latest if r["own"]]
    pending, pending_more = reading.pending_reviews(conn)
    # Failed reviews never reach the home shortlist, so their last passed report is not looked up here.
    cards = reading.report_cards(conn, companies, {})
    listed = {r['id'] for r in pending}
    due = company_data.due_report(datetime.now(db.SHANGHAI).date())
    return render(request, "home.html", session, status, companies=cards, **capital, alerts=alerts,
                  capital_actions=_holdings_actions(request),
                  stale=[c for c in cards if c["coverage"] and c["coverage"] < due[0]], due=due,
                  pending=pending, pending_more=pending_more,
                  active=[r for r in reading.active_runs(conn) if r['id'] not in listed], **context)


@pages.get("/")
def home(request: Request):
    if not (session := current_session(request)):
        return login_required()
    return home_page(request, session, request_id=uuid.uuid4().hex)


@pages.post("/capital/decision")
async def request_capital_decision(request: Request):
    from a_share_research.tools.registry import ToolError

    form = await request.form()
    session = current_session(request)
    if error := owner_form_error(request, session, str(form.get("csrf", ""))):
        return error
    try:
        await web_account.invoke(request, "capital_decision_request", {})
    except ToolError as exc:
        return message(request, session, "无法重新生成资金决定", str(exc), exc.status)
    return RedirectResponse("/", status_code=303)


@pages.post("/research")
def start_research(request: Request, q: str = Form(""), request_id: str = Form(""), csrf: str = Form(""),
                   again: str = Form(""), question: str = Form(""), parent_report_id: int | None = Form(None)):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    if not csrf_ok(session, csrf, request):
        return message(request, session, "页面已过期", "请返回首页重新提交。", 403)
    try:
        result = service.request_research(conn, "web-owner", request_id, q, question=question,
                                          parent_report_id=parent_report_id, form=True, again=bool(again))
    except service.RequestError as exc:
        if exc.status == 503:
            return home_page(request, session, 503, request_id=request_id, q=q, question=question, error=str(exc))
        return message(request, session, "无法提交研究", str(exc), exc.status)
    if "run_id" in result:
        return RedirectResponse(result["path"], status_code=303)
    return home_page(request, session, request_id=request_id, question=question, **result)


def _holdings_actions(request: Request | None = None) -> bool:
    return web_account.principal(_page_conn(request)) is not None


def _holdings_refusal(request: Request, session: str, mode: str | None):
    if mode != "holdings_context" or _holdings_actions(request):
        return None
    return message(request, session, "无法提交知仓任务",
                   "网页核查与重试需要已配置的账户代理和绑定账本；知仓研究也可通过 MCP 发起。", 403)


@pages.get("/runs/{run_id}")
def run_page(request: Request, run_id: int):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    run = reading.run(conn, run_id)
    if run is None:
        return not_found(request, session)
    if run["kind"] == "price" and run["status"] == "done":
        return RedirectResponse(f"/stock/{run['code']}#price", status_code=303)
    report = reading.report_for_run(conn, run_id)
    if report and run["status"] in ("done", "failed"):
        return RedirectResponse(f"/reports/{report['id']}", status_code=303)
    ahead, blocker_key, blocker_text = 0, "", ""
    if run["status"] == "queued":
        ahead = reading.queue_ahead(conn, run_id)[0]
        blocker = reading.queue_blockers(conn, run["kind"])
        if run["kind"] == "price":
            running, queued = blocker["running"], blocker["queued"]
            blocker_key = f"cap:{running}:{queued}"
            if total := running + queued:
                blocker_text = f"前面有 {total} 项资金决定正在执行或排队"
        elif blocker:
            blocker_key = ",".join(f"{key}:{count}" for key, count in blocker.items())
            state = "正在执行或排队" if run["kind"] == "diagnostic" else "正在执行"
            blocker_text = "、".join(f"当前有{label}{state}" for key, label in (
                ("research", "正式研究"), ("scan", "披露扫描"), ("batch", "候选初筛")
            ) if blocker.get(key))
    return render(request, "run.html", session, run=run, ahead=ahead, elapsed=_elapsed(run),
                  blocker_text=blocker_text, blocker_key=blocker_key,
                  diagnostics=service.run_view(conn, run_id=run_id)["diagnostics"]
                  if run["kind"] in ("research", "diagnostic") and run["status"] == "failed" else None,
                  feedback_retry=service.feedback_retry_payload(run) is not None,
                  retry=service.retry_view(run),
                  mode=service.mode_view(run["request"]), holdings_actions=_holdings_actions(request),
                  request_id=uuid.uuid4().hex)


@pages.post('/runs/{run_id}/retry')
def retry_run(request: Request, run_id: int, csrf: str = Form('')):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    if not csrf_ok(session, csrf, request):
        return message(request, session, '页面已过期', '请返回任务页面重新提交。', 403)
    if refused := _holdings_refusal(request, session, service.run_input_mode(conn, run_id)):
        return refused
    try:
        next_run = service.retry_run(conn, run_id)
    except service.RequestError as exc:
        return message(request, session, '无法重试', str(exc), exc.status)
    return RedirectResponse(f'/runs/{next_run}', status_code=303)


@pages.post('/runs/{run_id}/retry-feedback')
def retry_feedback(request: Request, run_id: int, csrf: str = Form('')):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    if not csrf_ok(session, csrf, request):
        return message(request, session, '页面已过期', '请返回核查任务重新提交。', 403)
    if refused := _holdings_refusal(request, session, service.run_input_mode(conn, run_id)):
        return refused
    try:
        next_run = service.retry_feedback(conn, run_id)
    except service.RequestError as exc:
        return message(request, session, '无法重试核查', str(exc), exc.status)
    return RedirectResponse(f'/runs/{next_run}', status_code=303)


def _elapsed(run) -> int | None:
    if not run["started_at"]:
        return None
    end = datetime.fromisoformat(run["finished_at"]) if run["finished_at"] else datetime.now(db.SHANGHAI)
    return int((end - datetime.fromisoformat(run["started_at"])).total_seconds())


@pages.get("/reports/{report_id}")
def report_page(request: Request, report_id: int):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    row = reading.report(conn, report_id)
    if row is None:
        return not_found(request, session)
    run = reading.report_run(conn, row["run_id"])
    if not service.ready(run["status"], row["passed"]):
        return message(request, session, "报告尚未就绪", "报告尚未就绪或状态不一致", 409)
    latest = reading.latest_reports(conn, codes=[row['code']], include_checkpoint=False) if run['kind'] == 'research' else []
    newer_report = latest[0] if latest and latest[0]['id'] > report_id else None
    body = report_body.load(row["body"])
    feedback = (json.loads(run["request"] or "{}") or {}).get("feedback")
    feedback_label = ""
    if feedback:
        section, _, index = feedback["location"].partition("[")
        feedback_label = {"summary": "一句话结论", "answer": "问题回答", "risks": "风险与反证",
                          "business": "业务", "financial": "财务", "methods": "研究方法",
                          "checkpoints": "下期检查点", "prior_status": "旧议程状态"}[section]
        if index:
            feedback_label += f"第 {int(index[:-1]) + 1} 条"
    evidence = reading.evidence_context(body, row['coverage'])
    comparison = reading.compare_with_parent(conn, row, body, run)
    rows = {r["id"]: r for r in body["table"]}
    fin = [r for r in body["table"] if r["id"].startswith("T.")]
    return render(request, "report.html", session, report=row, body=body, evidence=evidence, purpose=run["kind"], newer_report=newer_report,
                  source_view=report_source_view(body, (json.loads(run["material"] or "{}") or {}).get("data")),
                  figures=charts.financial_charts(body, fin), vitals=charts.vitals(body, fin),
                  peer_snapshots=reading.peer_snapshots(body) if row['passed'] else [],
                  feedback_retry=service.feedback_retry_payload(run) is not None,
                  retry=service.retry_view(run),
                  feedback=feedback, feedback_label=feedback_label, comparison=comparison,
                  replay_of=body.get("replay_of") or run["replay_of"], mode=service.mode_view(run["request"]),
                  holdings_actions=_holdings_actions(request),
                  rows=rows, request_id=uuid.uuid4().hex,
                  market=[r for r in body["table"] if r["id"].startswith("M.")],
                  fin=fin, price=reading.latest_price(conn, row["code"]),
                  prior_agenda=reading.prior_agenda(conn, body) if row['passed'] else [],
                  followups=reading.followups(conn, row['code'], report_id))


@pages.post("/reports/{report_id}/feedback")
def submit_feedback(request: Request, report_id: int, location: str = Form(""), text: str = Form(""),
                    request_id: str = Form(""), csrf: str = Form("")):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    if not csrf_ok(session, csrf, request):
        return message(request, session, "页面已过期", "请返回报告重新提交。", 403)
    if refused := _holdings_refusal(request, session, service.report_input_mode(conn, report_id)):
        return refused
    try:
        result = service.request_feedback(conn, "web-owner", report_id, request_id, location, text)
    except service.RequestError as exc:
        return message(request, session, "无法提交核查请求", str(exc), exc.status)
    return RedirectResponse(result["path"], status_code=303)


@pages.get('/subscriptions')
def subscription_detail(request: Request):
    from a_share_research import scans
    return _owner_read(request, None, scans.subscriptions)


@pages.get('/scans/weekly')
def weekly_scan_detail(request: Request):
    from a_share_research import scans
    return _owner_read(request, None, scans.weekly)


@pages.get('/scans/{scan_id}')
def scan_detail(request: Request, scan_id: int):
    from a_share_research import scans
    return _owner_read(request, None, scans.view, scan_id)


@pages.get("/stock/{code}")
def stock_page(request: Request, code: str, report: int | None = None):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    try:
        code = stock_codes.normalize_key(code)
    except ValueError:
        return not_found(request, session, "公司代码不存在。")
    from a_share_research import scans
    selected = None
    with db.transaction(conn, immediate=False):
        reports = reading.stock_reports(conn, code, summaries=True)
        scan_history = scans.ScanHistory(conn)
        overview = _overview().company_overview(conn, code, history=scan_history)
        if reports:
            # Formal research heads the page; a feedback check or replay leads only when nothing else exists.
            # Holdings-aware research is listed, but never heads the page or lends it a card or vitals.
            ordered = sorted((r for r in reports if r["input_mode"] == "blind"),
                             key=lambda r: (bool(r["replay_of"]), bool(r["feedback_text"])))
            head = ordered[0] if ordered else None
            selected = next((r for r in reports if r['id'] == report), None) if report is not None else head
            if report is None or selected is not None:
                # The newest non-replay report with an operating series lends its vitals to the company page,
                # falling back to the newest non-replay report's saved T.* financial table when no series exists.
                loaded = {}

                def full(row):
                    if row['id'] not in loaded:
                        record = reading.report(conn, row['id'])
                        loaded[row['id']] = (record, report_body.load(record['body']))
                    return loaded[row['id']]

                latest = next(((r, v) for r in ordered if r['operating_series']
                               and (v := charts.vitals({'series': json.loads(r['operating_series'])}))), None)
                if latest is None:
                    for r in ordered:
                        b = full(r)[1]
                        t = [x for x in (b.get("table") or []) if isinstance(x, dict) and str(x.get("id", "")).startswith("T.")]
                        if v := charts.vitals(b, t):
                            latest = (r, v)
                            break
                latest = latest or (None, None)
                card = None
                if head is not None:
                    before = (next((r for r in ordered if r["passed"] and not r["replay_of"]), None)
                              if not head["passed"] else None)
                    card = reading.card(head, full(head)[1], before, checks=service.card_checks(conn, head["id"])) | {
                        "check_failure": scan_history.checks.get((code, head["id"])),
                        "coverage": head["coverage"],
                        "created_at": head["created_at"]}
                price = reading.latest_price(conn, code)
                comp = reading.comparison(conn, full(selected)[0]) if selected is not None else None
    if not reports:
        return render(request, "message.html", session, 404, title="还没有研究过这家公司", text=code,
                      company_overview=overview)
    if report is not None and selected is None:
        return not_found(request, session, "这份报告不属于当前公司。")
    return render(request, "stock.html", session, reports=reports, code=code, request_id=uuid.uuid4().hex, card=card,
                  company_overview=overview,
                  due=company_data.due_report(datetime.now(db.SHANGHAI).date()),
                  vitals=latest[1], vitals_report=latest[0],
                  price=price, comparison=comp,
                  selected=selected,
                  track=charts.verdict_track([r for r in reports if r["input_mode"] == "blind"]))


@pages.post("/price")
def start_price(request: Request, code: str = Form(""), request_id: str = Form(""), csrf: str = Form("")):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    if not csrf_ok(session, csrf, request):
        return message(request, session, "页面已过期", "请返回首页重新提交。", 403)
    try:
        # The page shares one request ID between its price and research forms.
        receipt = service.request_price(conn, "web-owner", f"price:{request_id}", code)
    except service.RequestError as exc:
        return message(request, session, "无法生成价格参考", str(exc), exc.status)
    return RedirectResponse(receipt["path"], status_code=303)


@pages.get("/methods/{slug}")
def method_page(request: Request, slug: str):
    if not (session := current_session(request)):
        return login_required()
    from a_share_research.research_tools import method_cards, method_cards_dir

    card = next((item for item in method_cards(method_cards_dir()) if item["card"] == slug), None)
    if card is None:
        return not_found(request, session, "没有找到这张方法卡。")
    return render(request, "method.html", session, card=card)


# ---------- candidate batches ----------

def _filter_candidates(rows: list[dict], filt: str, sort: str) -> list[dict]:
    if filt == "unheld":
        rows = [r for r in rows if not r["held"]]
    elif filt == "below":
        rows = [r for r in rows if r["distance"] is not None and r["distance"] <= 0]
    if sort == "distance":
        rows = sorted(rows, key=lambda r: (r["distance"] is None, r["distance"] if r["distance"] is not None else 0, r["code"]))
    return rows


@pages.get("/candidates")
def candidate_library(request: Request, filter: str = "all", sort: str = "default"):
    if not (session := current_session(request)):
        return login_required()
    from a_share_research import candidates
    filt = filter if filter in ("all", "unheld", "below") else "all"
    sort_by = sort if sort in ("default", "distance") else "default"
    data = candidates.library(_page_conn(request))
    all_rows = data["visible"] + data["rest"]
    counts = {
        "all": len(all_rows),
        "unheld": sum(1 for r in all_rows if not r["held"]),
        "below": sum(1 for r in all_rows if r["distance"] is not None and r["distance"] <= 0),
    }
    data["visible"] = _filter_candidates(data["visible"], filt, sort_by)
    data["rest"] = _filter_candidates(data["rest"], filt, sort_by)
    return render(request, "candidates.html", session, **data, active_filter=filt, active_sort=sort_by, counts=counts)


@pages.get("/batches")
def batches_page(request: Request):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    rows = reading.batch_list(conn)
    return render(request, "batches.html", session, batches=[batches.load(r) for r in rows])


@pages.get("/batches/{batch_id}")
def batch_page(request: Request, batch_id: int):
    conn = _page_conn(request)
    if not (session := current_session(request)):
        return login_required()
    row = reading.batch(conn, batch_id)
    if row is None:
        return not_found(request, session)
    batch = batches.load(row)
    annual = batch["rule"]["version"] == batches.ANNUAL_VERSION
    dual = "small" in batch["rule"]
    # Frozen rows keep the ids of failed runs that were later deleted; show their error without a dead link.
    linked = [r for r in (batch["q20"] or []) + (batch.get("s10") or []) if r.get("run_id")]
    existing = reading.existing_run_ids(conn, [r["run_id"] for r in linked])
    for r in linked:
        if r["run_id"] not in existing:
            r["run_id"] = None
    results = batches.returns(batch)
    names = {r["code"]: r["name"] for r in (batch["q20"] or []) + (batch.get("s10") or [])}
    pool_batches = [(batch, "", "大市值组 · Q20" if annual else "大市值组 · Q20 / Q5", "总市值 ≥100 亿元，近 20 日日均成交额 ≥1 亿元。", "机械前五", "前五")]
    if dual:
        small = dict(batch, q20=batch.get("s10") or [], q5=batch.get("sq3") or [],
                     l5=batch.get("sl3"), selection=batch.get("small_selection"),
                     universe=(batch.get("universe") or {}).get("small"),
                     rule=dict(batch["rule"], **batch["rule"]["small"]))
        pool_batches.append((small, "small-", "小市值组 · S10" if annual else "小市值组 · S10 / SQ3",
                             "30 亿元 ≤ 总市值 <100 亿元，近 20 日日均成交额 ≥3000 万元。", "机械前三", "前三"))
    pools = []
    for item, prefix, label, description, mechanical_label, mechanical_short in pool_batches:
        pool_draft = ((item.get("selection") or {}).get("draft") or {})
        pools.append({"batch": item, "prefix": prefix,
                      "label": label, "description": description,
                      "mechanical_label": mechanical_label, "mechanical_short": mechanical_short,
                      "draft": pool_draft,
                      "overview": charts.batch_overview(item), "sparks": charts.candidate_sparks(item.get("q20") or []),
                      "market_strip": charts.market_strip(item)})
    return render(request, "batch.html", session, batch=batch, pools=pools, annual=annual,
                  mechanical=batch["rule"]["version"] in batches.MECHANICAL_VERSIONS, results=results, names=names, performance=charts.batch_returns(batch, results, names),
                  frozen_by=batches.FROZEN_BY,
                  cyclical_industries=batch["rule"].get("cyclical_industries", batches.NEW_RULE["cyclical_industries"]))


def create_app(database: Path | None = None, *, gate: Gate | None = None,
               settings_override: Settings | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings_override
    app.state.page_conn = ThreadLocalConnectionProxy(database) if database is not None else None
    database = (database or db.DATA / "app.db").resolve()
    gate = gate or Gate()
    app.state.gate = gate
    app.state.database = database

    @contextmanager
    def connection(mode):
        try:
            opened = _open_web_database(database, read_only=(mode == "ro"))
        except RuntimeError as exc:
            raise sqlite3.OperationalError(str(exc)) from exc
        with closing(opened):
            opened.execute("PRAGMA busy_timeout=15000")
            yield opened

    app.state.connection = connection

    @contextmanager
    def context(principal: api_keys.Principal, name=None):
        from a_share_research.tools.registry import Context, TOOLS, ToolError, authorize_tool

        tool = TOOLS.get(name)
        try:
            with gate.acquire(limited=False):
                write = tool is not None and tool.access == "write"
                with connection("rw" if write else "ro") as opened:
                    ctx = Context(opened, database, principal, nonblocking_schedule_lock=True)
                    if tool is not None:
                        authorize_tool(ctx, tool)
                    with gate.slot() if tool and (write or tool.collects) else nullcontext():
                        yield ctx
        except sqlite3.Error:
            logging.getLogger(__name__).exception("Tool database unavailable")
            account_tool = tool is not None and tool.name.startswith("account_")
            raise ToolError("service_failure" if account_tool else "unavailable",
                            "工具数据库不可用；未返回成功回执，可用原请求重试", 503) from None

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "account-shadow"}

    @app.get("/ready")
    def ready():
        result = dict(status="not-ready", mode="account-shadow", schema_version=None,
                      database_ready=False, **gate.status())
        expected = {"api_keys", "runs", "reports", "prices", "batches", "scan_requests", "scheduled_runs",
                    *db.ACCOUNT_TABLES, *db.V25_TABLES, "account_books", "account_batches", "account_journal",
                    "account_voids", "account_observations", "account_analysis_history", "account_position_books",
                    "account_projection_ids", "policy_v0_profiles", "policy_v0_account_openings", "policy_versions",
                    "policy_activations", "policy_evaluations", "capital_recommendations", "capital_decision_tasks",
                    "capital_simulations"}
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as probe:
                probe.execute("BEGIN")
                result["schema_version"] = probe.execute("PRAGMA user_version").fetchone()[0]
                tables = {r[0] for r in probe.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                if (result["schema_version"] != len(db.MIGRATIONS) or not expected <= tables
                        or probe.execute("PRAGMA journal_mode").fetchone()[0] != "wal"):
                    return JSONResponse(result, status_code=503)
                probe.execute("SELECT account_id,cycle_id FROM account_analysis_history LIMIT 0")
                probe.execute("SELECT capture_context,capture_context_hash FROM policy_evaluations LIMIT 0")
                probe.execute("SELECT role,kind,client,revoked_at,token_hash FROM api_keys LIMIT 0")
                api_keys.assert_no_active_research_keys(probe)
        except (sqlite3.Error, RuntimeError):
            return JSONResponse(result, status_code=503)
        return result | {"status": "ready", "database_ready": True}

    app.middleware("http")(guard)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(pages)
    resource = (settings_override or settings).base_url + "/mcp"
    app.include_router(mcp_router(resource, connection, context, gate))
    return app


# Keep probes available before migration, while refusing legacy research credentials at startup.
def _check_startup_grants(database: Path):
    if database.is_file():
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as probe:
                api_keys.assert_no_active_research_keys(probe)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Could not inspect startup grants; check /ready", exc_info=True)


_check_startup_grants(db.DATA / "app.db")
# uvicorn configures only its own loggers; send the one-line MCP call audit to stderr (docker logs).
_call_log = logging.getLogger("a_share_research.tools.remote_mcp.calls")
_call_log.setLevel(logging.INFO)
_call_handler = logging.StreamHandler()
_call_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
_call_log.addHandler(_call_handler)
app = create_app()
