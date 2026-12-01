"""Browser account operations share the MCP registry's accounting rules and capacity."""
import logging
from contextlib import contextmanager

from starlette.concurrency import run_in_threadpool

from a_share_research import api_keys
from a_share_research.tools.control import ControlError

logger = logging.getLogger(__name__)


def principal(conn) -> api_keys.Principal | None:
    actor = api_keys.web_proxy_principal(conn)
    if actor is None:
        return None
    from a_share_research.policy import account_view, registry as policies

    try:
        account_view.bound_account_id(conn)
    except policies.PolicyError:
        return None
    return actor


def require_principal(conn) -> api_keys.Principal:
    from a_share_research.tools.registry import ToolError

    actor = principal(conn)
    if actor is None:
        raise ToolError('forbidden', 'Web 账户未启用，请核对网页授权与账本绑定。', 403)
    return actor


@contextmanager
def connection(request, name, *, request_id=None):
    from a_share_research.tools.registry import TOOLS, ToolError

    state = request.app.state
    tool = TOOLS[name]
    writing = tool.access == 'write'
    try:
        with state.gate.acquire(limited=writing or tool.collects), state.connection('rw' if writing else 'ro') as conn:
            yield conn
    except ToolError:
        raise
    except ControlError as exc:
        raise ToolError(exc.code, '写入或采集名额已满，请稍后用原请求重试。', 503) from exc
    except Exception:
        logger.exception('Web account operation %s failed (request %s)', name, request_id)
        message = '未取得账户操作回执，请稍后用原请求重试。' if writing else '暂时无法读取账户数据，请稍后重试。'
        raise ToolError('service_failure', message, 503) from None


def _invoke(request, name, arguments, request_id):
    from a_share_research.tools import registry

    with connection(request, name, request_id=request_id) as conn:
        ctx = registry.Context(conn, request.app.state.database, require_principal(conn))
        return registry.invoke(ctx, name, arguments)['data']


async def invoke(request, name, arguments, *, request_id=None):
    return await run_in_threadpool(_invoke, request, name, arguments, request_id)
