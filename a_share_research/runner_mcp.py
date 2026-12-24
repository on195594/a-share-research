"""Shared MCP protocol primitives and stdio transport for worker-owned pi runner sessions."""

from collections.abc import Callable, Iterable, Mapping
import io
import json
from typing import Any, IO, Literal, Protocol, get_args

import anyio
from mcp import types
from mcp.server.stdio import stdio_server

ErrorKind = Literal[
    "timeout",
    "provider_error",
    "pi_runtime",
    "incomplete:length",
    "incomplete",
    "empty_output",
    "invalid_output",
]


def object_schema(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(fields),
        "required": list(fields),
        "additionalProperties": False,
    }


def tool(name: str, description: str, fields: Mapping[str, Any]) -> types.Tool:
    return types.Tool(name=name, description=description, input_schema=object_schema(fields))


RECORD_CALL_META_FIELDS: dict[str, Any] = {
    "usage": {"type": ["object", "null"]},
    "seconds": {"type": "number", "minimum": 0},
    "error_kind": {"enum": [None, *get_args(ErrorKind)]},
    "identity": {"type": "object"},
    "stop_reason": {"type": ["string", "null"]},
}


def record_call_tool(stages: Iterable[str]) -> types.Tool:
    return tool(
        "record_call",
        "runner-only：记录一次实际模型请求用量元数据；仅供 runner 使用。",
        {"step": {"enum": list(stages)}, **RECORD_CALL_META_FIELDS},
    )


def receipt(value: Any, *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
        structured_content=value,
        is_error=error,
    )


class StdioSession(Protocol):
    async def serve(self, read_stream: Any, write_stream: Any) -> Any: ...


def _is_only_broken_pipe(exc: BaseException) -> bool:
    if isinstance(exc, BrokenPipeError):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return all(_is_only_broken_pipe(item) for item in exc.exceptions)
    return False


async def serve_stdio(
    session: StdioSession,
    child_stdout: IO[bytes],
    child_stdin: IO[bytes],
    *,
    terminate: Callable[[], None],
) -> None:
    """Serve a Popen child's binary pipes. EOF from the child ends the session."""
    failure: BaseException | None = None
    completed = False
    try:
        with (
            io.TextIOWrapper(child_stdout, encoding="utf-8") as rd,
            io.TextIOWrapper(child_stdin, encoding="utf-8", line_buffering=True) as wr,
        ):
            async with stdio_server(stdin=anyio.wrap_file(rd), stdout=anyio.wrap_file(wr)) as streams:
                try:
                    await session.serve(*streams)
                    completed = True
                except BaseException as exc:
                    if isinstance(exc, anyio.get_cancelled_exc_class()):
                        # A failed pipe task cancels the session; its group carries the actual error.
                        raise
                    failure = exc
                    # Release the SDK's blocking pipe reader on failure or worker deadline.
                    terminate()
    except (BrokenPipeError, ExceptionGroup) as exc:
        if not (completed and failure is None and _is_only_broken_pipe(exc)):
            raise
    finally:
        # Killing the peer can also break an SDK shutdown write. Preserve the run's actual cause.
        if failure is not None:
            raise failure from None
