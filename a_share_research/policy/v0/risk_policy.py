"""Resolve one effective read-only risk policy; never create or confirm a file."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from a_share_research import gate
from a_share_research.core import boards
from a_share_research.policy.v0 import risk_budget


DECISION_FIELDS = frozenset({"drawdown_halt_amount", "slippage_bps"})


class RiskPolicyError(ValueError):
    """Selected policy or explicit risk parameters cannot be used safely."""


@dataclass(frozen=True)
class RiskParameters:
    portfolio_value: float | None
    risk_policy: dict[str, Any]
    account_scope: str | None = None
    portfolio_value_as_of: str | None = None
    off_account_strategy_cash: float = 0.0
    account_scope_required: bool = False
    portfolio_value_source: str = "cli"
    portfolio_value_recorded_at: str | None = None

    def denominator_evidence(self) -> dict[str, Any]:
        has_value = self.portfolio_value is not None
        scope_known = has_value and self.account_scope is not None
        as_of_known = has_value and self.portfolio_value_as_of is not None
        evidence = {
            "account_scope": self.account_scope,
            "portfolio_value_as_of": self.portfolio_value_as_of,
            "denominator_scope_status": "provided" if scope_known else "unknown",
            "denominator_freshness_status": "as_of_provided"
            if as_of_known
            else "unknown",
            "denominator_requires_review": self.account_scope_required
            or not (scope_known and as_of_known),
            "denominator_components": {
                "account_value": self.portfolio_value - self.off_account_strategy_cash,
                "off_account_strategy_cash": self.off_account_strategy_cash,
            }
            if has_value
            else None,
        }
        if self.portfolio_value_source == "account_snapshot":
            evidence["portfolio_value_source"] = self.portfolio_value_source
            evidence["portfolio_value_recorded_at"] = self.portfolio_value_recorded_at
        return evidence

    def denominator_source(self) -> str | None:
        if self.portfolio_value is None:
            return None
        return self.portfolio_value_source + (
            "+policy_file" if self.off_account_strategy_cash else ""
        )


def _nonempty(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RiskPolicyError(f"{field} must be a non-empty string")
    return value.strip()


def _timestamp(value: object, field: str) -> datetime:
    try:
        result = datetime.fromisoformat(_nonempty(value, field))
    except ValueError as exc:
        raise RiskPolicyError(f"{field} must be an ISO-8601 timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise RiskPolicyError(f"{field} must be timezone-aware")
    return result


def _limit(value: object, field: str) -> float:
    if not risk_budget.positive_number(value) or value > 100:
        raise RiskPolicyError(f"{field} must be a finite number in (0, 100]")
    return float(value)


def validate_decision_parameters(parameters: dict) -> None:
    """A policy for fund decisions must specify both execution parameters."""
    present = DECISION_FIELDS.intersection(parameters)
    if present and present != DECISION_FIELDS:
        raise RiskPolicyError(f"missing fund decision parameters: {', '.join(sorted(DECISION_FIELDS - present))}")
    for field in present:
        value = parameters[field]
        if not risk_budget.finite_number(value) or value < 0:
            raise RiskPolicyError(f"{field} must be a finite nonnegative number")
        if field == "slippage_bps" and value >= 10000:
            raise RiskPolicyError("slippage_bps must be below 10000 for a positive sale price")


def loads_json(raw: str | bytes):
    try:
        return gate.loads_strict(raw)
    except gate.DuplicateJSONKey:
        raise RiskPolicyError("duplicate JSON key in risk policy") from None
    except gate.NonFiniteJSONNumber:
        raise RiskPolicyError("risk policy JSON numbers must be finite") from None


def untradable_boards(value: object) -> list[str]:
    """Validate a policy's boards the account cannot trade (docs/specs/2026-11-04-untradable-boards-spec.md)."""
    if (
        not isinstance(value, list)
        or any(item not in boards.RESTRICTABLE for item in value)
        or len(set(value)) != len(value)
    ):
        raise RiskPolicyError(
            f"untradable_boards must be a list of distinct values from {', '.join(boards.RESTRICTABLE)}"
        )
    return list(value)
