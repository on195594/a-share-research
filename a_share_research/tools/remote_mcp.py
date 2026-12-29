"""Stateless, authenticated MCP transport for the tools registry."""
import json
import logging
import os
import sqlite3
import threading
import time
import tomllib
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import APIRouter
from mcp import types
from mcp.server import Server
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from pydantic import AnyHttpUrl, ValidationError
from starlette.authentication import AuthenticationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from a_share_research import api_keys, db, gate, oauth_store
from a_share_research.tools import validation_message
from a_share_research.tools.control import ControlError, Gate

# Space for a 20 MiB evidence object, base64 encoding and the request envelope.
MAX_BODY_SIZE = 28 * 1024 * 1024
_THREADPOOL_JSON_BYTES = 64 * 1024


class BodyTooLarge(ValueError):
    def __init__(self):
        super().__init__('请求体超过 28 MiB，请缩小后重试')


async def read_body(request: Request) -> bytes:
    length = request.headers.get('content-length', '')
    if length.isascii() and length.isdecimal() and int(length) > MAX_BODY_SIZE:
        raise BodyTooLarge()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_SIZE:
            raise BodyTooLarge()
        body.extend(chunk)
    return bytes(body)


def parse_object(body: bytes) -> dict:
    try:
        value = gate.loads_strict(body)
    except RecursionError:
        raise ValueError('JSON 嵌套过深') from None
    if not isinstance(value, dict):
        raise ValueError('请求须为 JSON 对象')
    return value

if TYPE_CHECKING:
    from a_share_research.tools.registry import Tool

logger = logging.getLogger(__name__)
# One line per tool call: host routing and recurring argument errors are otherwise unmeasurable.
call_log = logging.getLogger(__name__ + '.calls')
_LOG_LOCK = threading.Lock()
_BUSY = '写入或采集名额已满，请稍后用原请求重试'


def _append_call_log(log_dir: Path, record: dict) -> None:
    """Append one JSONL audit line under a Shanghai YYYY-MM filename without affecting tool results."""
    stamp = db.now()
    line = (json.dumps({'at': stamp, **record}, ensure_ascii=False) + '\n').encode('utf-8')
    path = log_dir / f'{stamp[:7]}.jsonl'
    try:
        with _LOG_LOCK:
            log_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(log_dir, 0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, line)
            finally:
                os.close(fd)
    except Exception:
        logger.warning('Failed to append MCP call log to %s', log_dir, exc_info=True)


PAGE_URL = {'type': 'string', 'format': 'uri', 'description': '可直接打开的网页链接（站点地址 + path）'}


def with_page_urls(value, origin: str):
    """Give every web path in a result its absolute link, so no caller composes URLs."""
    if isinstance(value, list):
        return [with_page_urls(item, origin) for item in value]
    if not isinstance(value, dict):
        return value
    out = {key: with_page_urls(item, origin) for key, item in value.items()}
    if isinstance(path := value.get('path'), str) and path.startswith('/'):
        out['page_url'] = origin + path
    return out


def page_url_schema(schema):
    """Declare page_url next to every declared path; values come from with_page_urls."""
    if isinstance(schema, list):
        return [page_url_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {key: page_url_schema(item) for key, item in schema.items()}
    if isinstance(props := out.get('properties'), dict) and 'path' in props:
        out['properties'] = props | {'page_url': PAGE_URL}
    return out


@cache
def _describe(tool: "Tool") -> types.Tool:
    spec = tool.describe()
    return types.Tool(name=tool.name, description=spec['description'],
                      input_schema=spec['input_schema'], output_schema=page_url_schema(spec['output_schema']),
                      meta={'win.keyi.stock/registry': {key: spec[key] for key in ('version', 'collects', 'errors')}},
                      annotations=types.ToolAnnotations(read_only_hint=spec['access'] == 'read',
                                                        destructive_hint=tool.destructive,
                                                        idempotent_hint=spec['idempotent']))


def _result(value: dict, *, error: bool = False) -> tuple[types.CallToolResult, int]:
    text = json.dumps(value, ensure_ascii=False)
    result = types.CallToolResult(content=[types.TextContent(type='text', text=text)],
                                  structured_content=None if error else value, is_error=error)
    return result, len(text.encode('utf-8'))


class McpAccessToken(AccessToken):
    principal: api_keys.Principal


class TokenVerifier:
    """Accept assistant PATs and OAuth access tokens; the bearer backend checks the resource binding."""

    def __init__(self, resource, connection, gate):
        self.resource = resource
        self.connection = connection
        self.gate = gate

    def lookup(self, token: str) -> McpAccessToken | None:
        with self.connection('ro') as conn:
            principal = api_keys.authenticate(conn, token)
            if principal is not None:
                return None if principal.role == 'owner' else McpAccessToken(
                    token=token, client_id=f'key:{principal.key_id}', scopes=[], resource=self.resource,
                    principal=principal)
            row = oauth_store.live_token(conn, token, 'access')
            if row is None:
                return None
            # The v25 grant constraint fixes the OAuth role to assistant.
            return McpAccessToken(token=token, client_id=row['client_id'], scopes=[],
                                  expires_at=int(row['expires_at']), resource=row['resource'],
                                  principal=api_keys.Principal(row['grant_id'], 'assistant'))

    async def verify_token(self, token: str) -> McpAccessToken | None:
        try:
            with self.gate.acquire(limited=False):
                return await run_in_threadpool(self.lookup, token)
        except sqlite3.Error:
            logger.exception('MCP credential database unavailable')
            raise AuthenticationError('auth_unavailable') from None


def _auth_unavailable(conn, exc) -> JSONResponse:
    return JSONResponse({'error': {'code': 'auth_unavailable', 'message': '认证服务暂不可用，请稍后用原请求重试'}},
                        status_code=503)


def _principal(request: Request) -> api_keys.Principal:
    return request.user.access_token.principal


class _HostCheck:
    def __init__(self, app, origin, hosts):
        self.app = app
        self.hosts = hosts
        self.origins = {f'{urlsplit(origin).scheme}://{host}' for host in hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        hosts = request.headers.getlist('host')
        origins = request.headers.getlist('origin')
        if (len(hosts) != 1 or hosts[0].lower() not in self.hosts
                or (origins and (len(origins) != 1 or origins[0].lower() not in self.origins))):
            response = JSONResponse({'error': 'Host 或 Origin 与 MCP 公网地址不符'}, status_code=421)
            return await response(scope, receive, send)
        await self.app(scope, receive, send)


class _Transport:
    def __init__(self, manager):
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        if request.method != 'POST':
            # The legacy SDK GET handler would open a standalone SSE stream.
            response = JSONResponse({'error': '请使用 POST /mcp'}, status_code=405, headers={'Allow': 'POST'})
            return await response(scope, receive, send)

        try:
            body = await read_body(request)
            if len(body) > _THREADPOOL_JSON_BYTES:
                await run_in_threadpool(parse_object, body)
            else:
                parse_object(body)
        except ValueError as exc:
            response = JSONResponse({'jsonrpc': '2.0', 'id': None,
                                     'error': {'code': types.PARSE_ERROR, 'message': str(exc)}},
                                    status_code=413 if isinstance(exc, BodyTooLarge) else 400)
            return await response(scope, receive, send)

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            message = {'type': 'http.request', 'body': body, 'more_body': False}
            body = None
            return message

        await self.manager.handle_request(scope, replay, send)


def mcp_router(resource: str, connection, context, gate: Gate, *, log_dir: Path | None = None) -> APIRouter:
    target_log_dir = Path(log_dir) if log_dir is not None else db.DATA / 'mcp-calls'
    url = urlsplit(resource)
    if (url.scheme not in ('https', 'http') or not url.hostname or url.username is not None
            or url.path != '/mcp' or '?' in resource or '#' in resource):
        raise ValueError('MCP 资源地址须为完整的 http(s) /mcp 地址')
    host = f'[{url.hostname}]' if ':' in url.hostname else url.hostname
    default_port = 443 if url.scheme == 'https' else 80
    if url.port in (None, default_port):
        hosts = {host, f'{host}:{default_port}'}
    else:
        host = f'{host}:{url.port}'
        hosts = {host}
    origin = f'{url.scheme}://{host}'

    def listed(request: Request) -> types.ListToolsResult:
        from a_share_research.tools.registry import ToolError, visible_tools

        try:
            with context(_principal(request)):
                return types.ListToolsResult(tools=[_describe(tool) for tool in visible_tools()])
        except ToolError as exc:
            raise MCPError(types.INTERNAL_ERROR, str(exc)) from None

    async def list_tools(ctx, params):
        try:
            return await run_in_threadpool(listed, ctx.request)
        except MCPError:
            raise
        except Exception:
            logger.exception('Unexpected MCP tools/list failure')
            raise MCPError(types.INTERNAL_ERROR, '工具目录暂不可用，请稍后重试') from None

    def called(request: Request, name: str, arguments: dict) -> types.CallToolResult:
        from a_share_research.tools.registry import ToolError, UnknownTool, invoke

        started = time.monotonic()
        principal = _principal(request)

        def audit(code: str, text_bytes: int, detail: str = '') -> None:
            record = dict(
                key_id=principal.key_id, tool=name, code=code,
                ms=round((time.monotonic() - started) * 1000),
                bytes=text_bytes, detail=detail[:200])
            call_log.info('mcp_call %s', json.dumps(record, ensure_ascii=False))
            _append_call_log(target_log_dir, record)

        try:
            with context(principal, name, arguments) as ctx:
                result, text_bytes = _result(with_page_urls(invoke(ctx, name, arguments), origin))
            audit('ok', text_bytes)
            return result
        except UnknownTool:
            audit('unknown_tool', 0)
            raise MCPError(types.INVALID_PARAMS, 'name: 工具不存在，请用 tools/list 查询可用名称') from None
        except ControlError as exc:
            code, message = exc.code, _BUSY
        except ToolError as exc:
            code, message = exc.code, str(exc)
            if exc.status in (503, 504) and '重试' not in message:
                message += '。请稍后用原请求重试'
        except Exception:
            logger.exception('Unexpected MCP tool failure for %s', name)
            code, message = 'service_failure', '未取得成功回执，请先查询状态，再用原身份和原请求重试'
        result, text_bytes = _result({'error': {'code': code, 'message': message}}, error=True)
        audit(code, text_bytes, message)
        return result

    async def call_tool(ctx, params):
        return await run_in_threadpool(called, ctx.request, params.name, params.arguments or {})

    def input_schema(name):
        from a_share_research.tools.registry import TOOLS

        tool = TOOLS.get(name)
        return _describe(tool).input_schema if tool else None

    root = Path(__file__).resolve().parents[2]
    with (root / 'pyproject.toml').open('rb') as project:
        version = tomllib.load(project)['project']['version']
    server = Server('a-share', version=version,
        on_list_tools=list_tools, on_call_tool=call_tool,
        get_tool_input_schema=input_schema)

    async def protocol_request(ctx, call_next):
        # Business handlers enter the shared Gate in their synchronous connection scope.
        try:
            if ctx.method in ('tools/list', 'tools/call'):
                return await call_next(ctx)
            with gate.acquire(limited=False):
                return await call_next(ctx)
        except ValidationError as exc:
            raise MCPError(types.INVALID_PARAMS, validation_message(exc.errors(include_input=False))) from None
        except MCPError:
            raise
        except Exception:
            logger.exception('Unexpected MCP protocol failure for %s', ctx.method)
            raise MCPError(types.INTERNAL_ERROR, '协议请求暂时无法完成，请稍后重试') from None

    server.middleware.append(protocol_request)
    manager = StreamableHTTPSessionManager(
        server, stateless=True, json_response=True, max_request_body_size=MAX_BODY_SIZE)
    authenticated = AuthenticationMiddleware(
        RequireAuthMiddleware(_Transport(manager), [], build_resource_metadata_url(AnyHttpUrl(resource))),
        backend=BearerAuthBackend(TokenVerifier(resource, connection, gate), resource_server_url=AnyHttpUrl(resource)),
        on_error=_auth_unavailable)
    return APIRouter(routes=[Route('/mcp', _HostCheck(authenticated, origin, hosts))], lifespan=lambda app: manager.run())
