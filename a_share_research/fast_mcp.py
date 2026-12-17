"""One private MCP connection per fast task. Only the declared model tools reach Pi."""
import anyio
from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import MCPError

from a_share_research import gate

CONTEXT_URI = 'fast://task/context'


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
