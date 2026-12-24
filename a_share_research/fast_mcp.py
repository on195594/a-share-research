"""One private MCP connection per fast task. Only the declared model tools reach Pi."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Protocol

import anyio
from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import MCPError

from a_share_research import gate

if TYPE_CHECKING:
    from a_share_research.model_profile import ActiveProfile, Stage

CONTEXT_URI = 'fast://task/context'


class ContextSession(Protocol):
    """The session fields every fast task context is built from."""
    task_id: int
    stage: Stage
    active_profile: ActiveProfile
    deadline: float  # time.monotonic() clock
    system_prompt: str


def context(session: ContextSession, *, budget: str, max_attempts: int, submit: str | None, prompt: str) -> dict:
    """The worker and runner both resolve the stage through the same frozen profile."""
    return dict(task_id=session.task_id, step=session.stage, profile_sha256=session.active_profile.sha256,
                budget=budget, max_attempts=max_attempts, submit=submit,
                remaining_ms=max(0, int((session.deadline - time.monotonic()) * 1000)),
                system_prompt=session.system_prompt, prompt=prompt)


async def serve(session, read_stream, write_stream, *, visible, internal):
    resource = types.Resource(uri=CONTEXT_URI, name='task_context', mime_type='application/json')
    tools = [tool for tool, _ in (*visible, *internal)]
    handlers = {tool.name: handler for tool, handler in (*visible, *internal)}

    async def list_resources(ctx, params):
        return types.ListResourcesResult(resources=[resource])

    async def read_resource(ctx, params):
        if str(params.uri) != CONTEXT_URI:
            raise MCPError(types.INVALID_PARAMS, '未知任务上下文')
        context = session._context() | {'tools': [tool.name for tool, _ in visible]}
        return types.ReadResourceResult(contents=[types.TextResourceContents(
            uri=resource.uri, mime_type=resource.mime_type, text=gate.canonical(context))])

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params):
        try:
            handler = handlers.get(params.name)
            if handler is None:
                raise MCPError(types.INVALID_PARAMS, '未知任务工具')
            return handler(params.arguments)
        except Exception as exc:
            session.failure = exc
            scope.cancel()
            await anyio.sleep_forever()

    server = Server('a-share-fast', on_list_tools=list_tools, on_call_tool=call_tool,
                    on_list_resources=list_resources, on_read_resource=read_resource)
    with anyio.CancelScope() as scope:
        await server.run(read_stream, write_stream, server.create_initialization_options())
    if session.failure is not None:
        raise session.failure
