"""Shared, credential-scoped tools behind one registry."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from a_share_research.core.json_schema import validation_message as validation_message

if TYPE_CHECKING:
    from a_share_research.account.ledger import LedgerError
    from a_share_research.api_keys import Principal
    from a_share_research.policy.registry import PolicyError
    from a_share_research.research_queries import RequestError


@dataclass(frozen=True)
class Context:
    """Database and credential for one tool invocation."""

    connection: sqlite3.Connection
    database: Path
    principal: Principal
    nonblocking_schedule_lock: bool = False


class ToolError(Exception):
    """Error code and HTTP status shared by tool transports."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def domain_error(exc: RequestError | LedgerError | PolicyError) -> ToolError:
    """Translate a domain failure into its public tool error code."""
    code = {400: 'invalid_arguments', 403: 'forbidden', 404: 'not_found', 409: 'conflict',
            410: 'not_found', 422: 'invalid_arguments', 503: 'unavailable', 504: 'timeout'}.get(exc.status, 'service_failure')
    if exc.status == 409 and getattr(exc, 'code', None) == 'policy_activation_changed':
        code = 'policy_activation_changed'
    return ToolError(code, str(exc), exc.status)
