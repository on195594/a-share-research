"""MCP OAuth 2.1 authorization server: the official SDK handlers over the SQLite grants, plus owner consent."""

import hmac
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      OAuthAuthorizationServerProvider, RefreshToken, TokenError)
from mcp.server.auth.routes import cors_middleware, create_auth_routes
from mcp.shared.auth import OAuthClientInformationFull, OAuthMetadata, OAuthToken, ProtectedResourceMetadata
from pydantic import AnyHttpUrl
from starlette.concurrency import run_in_threadpool
from starlette.routing import Route

from a_share_research import db, oauth_store


CODE_SECONDS = 300
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 86400
CONSENT_SECONDS = 600
# Registered clients already hold these endpoint URLs; keep them rather than the SDK's root paths.
PATHS = {"/authorize": "/oauth/authorize", "/token": "/oauth/token"}
CONSENT_PATH = "/oauth/consent"


def github_user_id(*, client_id: str, client_secret: str, code: str, redirect_uri: str) -> str:
    """Exchange the single-use GitHub code and resolve its authenticated account."""
    from a_share_research.core.providers import github_oauth

    token = github_oauth.exchange_code(client_id=client_id, client_secret=client_secret, code=code,
                                       redirect_uri=redirect_uri)
    return str(github_oauth.fetch_user(token)["id"])


def redirect_origin(uri: str) -> str:
    """Return a literal CSP origin for an exact registered web callback."""
    error = ValueError("回调须为完整 HTTPS 地址，不含用户信息、通配域名或片段。本机回调可使用 HTTP。")
    if not uri or not uri.isascii() or re.search(r"[\s\x00-\x1f\x7f\\#]", uri):
        raise error
    try:
        url = urlsplit(uri)
        port = url.port
    except ValueError:
        raise error from None
    host = url.hostname
    if not host or url.username is not None or not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?", url.netloc):
        raise error
    if url.scheme != "https" and not (url.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
        raise error
    if {"code", "state", "error"} & parse_qs(url.query, keep_blank_values=True).keys():
        raise ValueError("回调地址的查询参数请留出 code、state 和 error，供授权结果使用。")
    hostname = f"[{host}]" if ":" in host else host
    return f"{url.scheme}://{hostname}" + (f":{port}" if port is not None else "")


def sign_ticket(purpose: str, secret: str, ttl_seconds: int, *, binding: str = "", payload: str = "") -> str:
    body = f"{int(time.time()) + ttl_seconds}.{secrets.token_urlsafe(16)}.{payload}"
    mac = hmac.digest(secret.encode(), f"{purpose}\x00{binding}\x00{body}".encode(), "sha256").hex()
    return f"{mac}.{body}"


def verify_ticket(ticket: str, purpose: str, secret: str, *, binding: str = "") -> str | None:
    mac, sep, body = ticket.partition(".")
    if not sep:
        return None
    expected = hmac.digest(secret.encode(), f"{purpose}\x00{binding}\x00{body}".encode(), "sha256").hex()
    if not hmac.compare_digest(mac.encode(), expected.encode()):
        return None
    parts = body.split(".", 2)
    if len(parts) != 3:
        return None
    expiry, nonce, payload = parts
    if not expiry.isdigit() or not nonce or int(expiry) <= time.time():
        return None
    return payload


@dataclass(frozen=True)
class Authorization:
    """An authorization request the SDK has validated, carried through owner sign-in and consent."""
    client_id: str
    redirect_uri: str
    resource: str
    code_challenge: str
    state: str | None

    def query(self) -> str:
        return urlencode({key: value for key, value in vars(self).items() if value is not None})

    @classmethod
    def parse(cls, query: str):
        params = parse_qs(query)
        return cls(*(params[key][0] for key in ("client_id", "redirect_uri", "resource", "code_challenge")),
                   params.get("state", [None])[0])

    def consent_url(self, secret: str) -> str:
        ticket = sign_ticket("authorize", secret, CONSENT_SECONDS, payload=self.query())
        return CONSENT_PATH + "?" + urlencode({"request": ticket})


def approve(conn: sqlite3.Connection, auth: Authorization, ticket: str, secret: str) -> str:
    # A retry of the same signed consent returns the same code and cannot revive it.
    code = hmac.digest(secret.encode(), b"authorization-code:" + ticket.encode(), "sha256").hex()
    with db.transaction(conn):
        if not oauth_store.code_exists(conn, code):
            grant_id = oauth_store.client_grant(conn, auth.client_id) or oauth_store.create_grant(conn, auth.client_id)
            oauth_store.save_code(conn, code, grant_id=grant_id, client_id=auth.client_id, resource=auth.resource,
                                  redirect_uri=auth.redirect_uri, code_challenge=auth.code_challenge,
                                  expires_at=time.time() + CODE_SECONDS)
    return code


class Client(OAuthClientInformationFull):
    """A public client the owner registered on /connections."""

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        # This server defines no scopes; every grant has the fixed assistant role.
        return None


def _granted(tokens: OAuthToken | None) -> OAuthToken:
    # Raised outside the transaction: the SDK's frozen exceptions cannot pass through a context manager.
    if tokens is None:
        raise TokenError("invalid_grant", "grant is invalid, expired, revoked or already used")
    return tokens


class Provider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """The SDK provider over the existing grant, code and token tables; registration and revocation stay unrouted."""

    def __init__(self, connection, base_url: str, secret: str):
        self.connection = connection
        self.base_url = base_url
        self.resource = base_url + "/mcp"
        self.secret = secret

    async def _run(self, mode: str, work, *args):
        def run():
            with self.connection(mode) as conn:
                if mode == "ro":
                    return work(conn, *args)
                with db.transaction(conn):
                    return work(conn, *args)
        return await run_in_threadpool(run)

    async def get_client(self, client_id: str) -> Client | None:
        client = await self._run("ro", oauth_store.get_client, client_id)
        if client is None:
            return None
        return Client(client_id=client_id, client_name=client["name"], redirect_uris=client["redirect_uris"],
                      token_endpoint_auth_method="none")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not params.redirect_uri_provided_explicitly:
            raise AuthorizeError("invalid_request", "缺少 redirect_uri。")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "请提供有效的 S256 PKCE challenge。")
        if params.resource != self.resource:
            raise AuthorizeError("invalid_target", "resource 必须是本站的 MCP 地址。")
        auth = Authorization(client.client_id, str(params.redirect_uri), self.resource, params.code_challenge, params.state)
        return self.base_url + auth.consent_url(self.secret)

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        row = await self._run("ro", oauth_store.live_code, authorization_code, client.client_id)
        if row is None or row["resource"] != self.resource:
            return None
        return AuthorizationCode(code=authorization_code, scopes=[], expires_at=row["expires_at"], client_id=client.client_id,
                                 code_challenge=row["code_challenge"], redirect_uri=row["redirect_uri"],
                                 redirect_uri_provided_explicitly=True, resource=row["resource"])

    def _issue(self, conn: sqlite3.Connection, grant_id: int | None) -> OAuthToken | None:
        if grant_id is None:
            return None
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        oauth_store.save_token(conn, access, grant_id=grant_id, kind="access", resource=self.resource,
                               expires_at=now + ACCESS_SECONDS)
        oauth_store.save_token(conn, refresh, grant_id=grant_id, kind="refresh", resource=self.resource,
                               expires_at=now + REFRESH_SECONDS)
        return OAuthToken(access_token=access, expires_in=ACCESS_SECONDS, refresh_token=refresh)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        return _granted(await self._run("rw", lambda conn: self._issue(
            conn, oauth_store.consume_code(conn, authorization_code.code))))

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = await self._run("ro", oauth_store.live_token, refresh_token, "refresh")
        if row is None or row["resource"] != self.resource:
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=[],
                            expires_at=int(row["expires_at"]), resource=row["resource"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        # Rotation: the presented refresh token is spent; a concurrent second use finds it revoked.
        return _granted(await self._run("rw", lambda conn: self._issue(
            conn, oauth_store.consume_refresh(conn, refresh_token.token))))


def routes(provider: Provider) -> list[Route]:
    base = provider.base_url
    # No revocation endpoint: SDK 2.3.0 requires client_secret in RFC 7009 requests, which public clients omit.
    sdk = create_auth_routes(provider, AnyHttpUrl(base))
    metadata = OAuthMetadata(
        issuer=base, response_types_supported=["code"], grant_types_supported=["authorization_code", "refresh_token"],
        code_challenge_methods_supported=["S256"], token_endpoint_auth_methods_supported=["none"],
        authorization_endpoint=base + PATHS["/authorize"], token_endpoint=base + PATHS["/token"])
    resource = ProtectedResourceMetadata(resource=provider.resource, authorization_servers=[base])
    return [
        Route("/.well-known/oauth-authorization-server", cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
              methods=["GET", "OPTIONS"]),
        Route("/.well-known/oauth-protected-resource/mcp",
              cors_middleware(ProtectedResourceMetadataHandler(resource).handle, ["GET", "OPTIONS"]), methods=["GET", "OPTIONS"]),
        *(Route(PATHS[route.path], route.endpoint, methods=route.methods) for route in sdk if route.path in PATHS),
    ]
