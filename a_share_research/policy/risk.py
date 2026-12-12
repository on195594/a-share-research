"""Account policy parameters, stop-risk attribution, budget and liquidity decisions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
import re
from typing import Any, Mapping

from a_share_research.account.reconciliation import money
from a_share_research.core import boards

CST = timezone(timedelta(hours=8))

DECISION_FIELDS = frozenset({"drawdown_halt_amount", "slippage_bps"})


class RiskPolicyError(ValueError):
    """Selected policy or explicit risk parameters cannot be used safely."""


@dataclass(frozen=True)
class RiskParameters:
    portfolio_value: Decimal | None
    risk_policy: dict[str, Any]
    account_scope: str | None = None
    portfolio_value_as_of: str | None = None
    off_account_strategy_cash: Decimal = Decimal(0)

    def denominator_evidence(self) -> dict[str, Any]:
        has_value = self.portfolio_value is not None
        scope_known = has_value and self.account_scope is not None
        as_of_known = has_value and self.portfolio_value_as_of is not None
        components = None
        if has_value:
            off_account = money(self.off_account_strategy_cash)
            components = dict(account_value=money(self.portfolio_value) - off_account, off_account_strategy_cash=off_account)
        return dict(account_scope=self.account_scope, portfolio_value_as_of=self.portfolio_value_as_of,
                    denominator_scope_status="provided" if scope_known else "unknown",
                    denominator_freshness_status="as_of_provided" if as_of_known else "unknown",
                    denominator_requires_review=not (scope_known and as_of_known), denominator_components=components)


def _limit(value: object, field: str) -> None:
    if not positive_number(value) or value > 100:
        raise RiskPolicyError(f"{field} must be a finite number in (0, 100]")


def validate_decision_parameters(parameters: dict) -> None:
    """A policy for fund decisions must specify both execution parameters."""
    present = DECISION_FIELDS.intersection(parameters)
    if present and present != DECISION_FIELDS:
        raise RiskPolicyError(f"missing fund decision parameters: {', '.join(sorted(DECISION_FIELDS - present))}")
    for field in present:
        value = parameters[field]
        if not finite_number(value) or value < 0:
            raise RiskPolicyError(f"{field} must be a finite nonnegative number")
        if field == "slippage_bps" and value >= 10000:
            raise RiskPolicyError("slippage_bps must be below 10000 for a positive sale price")


def untradable_boards(value: object) -> list[str]:
    """Validate a policy's boards the account cannot trade."""
    if (not isinstance(value, list) or any(item not in boards.RESTRICTABLE for item in value)
            or len(set(value)) != len(value)):
        raise RiskPolicyError(f"untradable_boards must be a list of distinct values from {', '.join(boards.RESTRICTABLE)}")
    return list(value)


def loads_json(raw: str) -> dict:
    """Decode a defer evidence object with unique keys and exact, finite prices."""
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise RiskPolicyError("duplicate JSON key in defer evidence")
            obj[key] = value
        return obj

    value = json.loads(raw, object_pairs_hook=unique_object, parse_float=money, parse_constant=money)
    if not isinstance(value, dict):
        raise RiskPolicyError("defer evidence must be a JSON object")
    return value


def _timestamp(value: object, field: str) -> datetime:
    stamp = _parse_time(value, default_tz=None)
    if stamp is not None and stamp.utcoffset() is not None:
        return stamp
    raise RiskPolicyError(f"parameters.{field} must be a timezone-aware ISO timestamp")


def policy_window_status(parameters: dict, now: datetime) -> str | None:
    if "effective_from" not in parameters and parameters.get("source") != "policy_file":
        return None
    start = _timestamp(parameters.get("effective_from"), "effective_from")
    confirmed = _timestamp(parameters.get("confirmed_at"), "confirmed_at")
    end = parameters.get("effective_to")
    if end is not None:
        end = _timestamp(end, "effective_to")
        if end < start:
            raise RiskPolicyError("invalid policy period")
    if now < start or now < confirmed:
        return "not_effective"
    if end is not None and now > end:
        return "expired"
    return None


_LIMIT_FIELDS = {"max_position_risk_pct", "max_portfolio_risk_pct"}
_NUMERIC_FIELDS = _LIMIT_FIELDS | DECISION_FIELDS | {"drawdown_observation_target_pct", "off_account_strategy_cash",
                                                     "main_entry_ratio"}
_META_FIELDS = {"status", "account_scope", "currency", "effective_from", "effective_to", "confirmed_at", "confirmation_ref"}
_UNAPPLIED = "not_applied_account_scope_required"


def snapshot_parameters(parameters: dict) -> dict:
    """Decode exact amounts from a monitor snapshot, including its decimal-string JSON form."""
    return {key: money(value) if key in _NUMERIC_FIELDS and value is not None else value
            for key, value in parameters.items()}


def validate_parameters(parameters: dict) -> None:
    required = _LIMIT_FIELDS | {"policy_id", "source", "field_sources"}
    allowed = _META_FIELDS | _NUMERIC_FIELDS | required | {"untradable_boards"}
    if not isinstance(parameters, dict) or not required <= parameters.keys() <= allowed:
        raise RiskPolicyError("parameters must contain the effective risk policy fields only")
    if not isinstance(parameters["policy_id"], str) or not parameters["policy_id"].strip():
        raise RiskPolicyError("parameters.policy_id must be a nonempty string")
    source = parameters["source"]
    if source not in ("policy_file", _UNAPPLIED):
        raise RiskPolicyError("parameters.source is unsupported")
    unapplied = source == _UNAPPLIED
    if unapplied and parameters.get("status") != _UNAPPLIED or not unapplied and "status" in parameters:
        raise RiskPolicyError("parameters.status conflicts with source")
    for key in _LIMIT_FIELDS:
        if unapplied:
            if parameters[key] is not None:
                raise RiskPolicyError("unapplied policy cannot provide effective risk limits")
        else:
            _limit(parameters[key], key)
    by_field = parameters["field_sources"]
    if (not isinstance(by_field, dict) or not _LIMIT_FIELDS <= by_field.keys() <= _NUMERIC_FIELDS | {"untradable_boards"}
            or any(provenance not in ("policy_file", _UNAPPLIED) for provenance in by_field.values())):
        raise RiskPolicyError("parameters.field_sources is invalid")
    if any(by_field[key] != source for key in _LIMIT_FIELDS):
        raise RiskPolicyError("risk limit provenance conflicts with application status")
    validate_decision_parameters(parameters)
    if "main_entry_ratio" in parameters and not positive_number(parameters["main_entry_ratio"]):
        raise RiskPolicyError("main_entry_ratio must be a finite positive number")
    if "drawdown_observation_target_pct" in parameters:
        _limit(parameters["drawdown_observation_target_pct"], "drawdown_observation_target_pct")
    if "off_account_strategy_cash" in parameters:
        cash = parameters["off_account_strategy_cash"]
        if not finite_number(cash) or cash < 0:
            raise RiskPolicyError("off_account_strategy_cash must be finite and nonnegative")
    if "untradable_boards" in parameters:
        untradable_boards(parameters["untradable_boards"])
    if not unapplied or "account_scope" in parameters:
        for key in ("account_scope", "confirmation_ref"):
            if not isinstance(parameters.get(key), str) or not parameters[key].strip():
                raise RiskPolicyError(f"parameters.{key} must be nonempty")
        if parameters.get("currency") != "CNY":
            raise RiskPolicyError("parameters.currency must be CNY")
        start = _timestamp(parameters.get("effective_from"), "effective_from")
        _timestamp(parameters.get("confirmed_at"), "confirmed_at")
        end = parameters.get("effective_to")
        if end is not None and _timestamp(end, "effective_to") <= start:
            raise RiskPolicyError("parameters.effective_to must follow effective_from")


def finite_number(value: object) -> bool:
    if isinstance(value, Decimal):
        return value.is_finite()
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def positive_number(value: object) -> bool:
    return finite_number(value) and value > 0


def _number(value: object) -> Decimal | None:
    return money(value) if finite_number(value) else None


def valid_shares(value: object) -> bool:
    return type(value) is int and value > 0


def valid_quote(quote, today: str) -> bool:
    return bool(quote and positive_number(quote.price) and quote.quote_date == today
                and _parse_time(quote.quote_as_of) is not None
                and isinstance(quote.source, str) and quote.source.strip() and not quote.conflicted)


def drawdown_halted(pool_drawdown: Decimal, parameters: dict) -> bool:
    return pool_drawdown >= money(parameters["drawdown_halt_amount"])


def stop_risk_per_share(price: Decimal, stop: Decimal) -> Decimal:
    return max(price - stop, Decimal(0))


def calculate_position_risk(shares: int | None, current_price: Decimal | None,
                            stop_loss_20: Decimal | None, portfolio_value: Decimal | None,
                            reference_cost: Decimal | None = None, *, benchmark: bool = False) -> dict:
    price = money(current_price) if positive_number(current_price) and valid_shares(shares) else None
    stop = money(stop_loss_20) if positive_number(stop_loss_20) else None
    denominator = money(portfolio_value) if positive_number(portfolio_value) else None
    value = price * shares if price is not None else None
    risk = stop_risk_per_share(price, stop) * shares if price is not None and stop is not None else None
    gain = (stop_risk_per_share(price, max(money(reference_cost), stop)) * shares
            if risk is not None and positive_number(reference_cost) else None)
    if benchmark and value is not None:
        risk = gain = Decimal(0)
    return {
        "market_value": value,
        "portfolio_weight_pct": value / denominator * 100 if value is not None and denominator else None,
        "stop_risk": risk,
        "stop_risk_pct": risk / denominator * 100 if risk is not None and denominator else None,
        "stop_risk_unrealized_gain": gain,
    }


def assess(positions: list[dict], portfolio_value: Decimal | None, limits: dict, *,
           account_scope: str | None = None, denominator_source: str = "ledger") -> dict:
    """A proven lower-bound breach survives a missing holding price or stop."""
    amounts = [_number(item["stop_risk"]) for item in positions]
    gains = [_number(item.get("stop_risk_unrealized_gain")) for item in positions]
    lower_bound = sum((amount for amount in amounts if amount is not None), Decimal(0))
    total = None if None in amounts else lower_bound
    denominator = money(portfolio_value) if positive_number(portfolio_value) else None
    ratio = total / denominator * 100 if total is not None and denominator else None
    breaches = []
    if denominator:
        def check(code, amount, gain, field):
            if amount is None:
                return
            limit = money(limits[field])
            pct = amount / denominator * 100
            if pct > limit:
                breaches.append(dict(reason_code="risk_budget_exceeded", code=code, amount=amount,
                                     principal=amount - gain if gain is not None else None,
                                     unrealized_gain=gain, ratio_pct=pct, limit_pct=limit,
                                     denominator=denominator, denominator_source=denominator_source,
                                     account_scope=account_scope))

        for item, amount, gain in zip(positions, amounts, gains):
            check(item["code"], amount, gain, "max_position_risk_pct")
        combined_gain = None if None in gains else sum(gains, Decimal(0))
        check(None, lower_bound, combined_gain, "max_portfolio_risk_pct")
    return dict(total_stop_risk=total, total_stop_risk_pct=ratio, known_stop_risk_lower_bound=lower_bound,
                risk_budget_status="over_budget" if breaches else "within_budget" if ratio is not None else None,
                breaches=breaches)


OFFICIAL_SOURCE_MARKERS = ("official", "exchange", "sse", "szse", "bse", "csrc", "证监会", "交易所", "公司公告", "年报", "审计")
_UNTRUSTED_SOURCE_MARKERS = ("news", "search", "media", "雪球", "东方财富", "新闻")
# Market snapshots this system computes against TuShare's published exchange limit
# prices, admitted by exact source list so a free-form label cannot borrow them.
# Only the published close may be final; a live Sina count holds for 120 seconds.
COMPUTED_SNAPSHOT_SOURCES = {
    ("tushare.stk_limit", "tushare.daily"): True,
    ("tushare.stk_limit", "sina.hq"): False,
}
LIQUIDITY_SHOCK_LIMIT_DOWNS = 500
# A live snapshot is fetched after the ledger moment, within the 25-second capture deadline.
_CAPTURE_LAG_SECONDS = 30


def _sources(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _official(sources: list[str]) -> bool:
    lowered = " ".join(sources).lower()
    return (not any(marker in lowered for marker in _UNTRUSTED_SOURCE_MARKERS)
            and any(marker in lowered for marker in OFFICIAL_SOURCE_MARKERS))


def _parse_time(value: Any, *, default_tz=CST) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=default_tz)


def _defer_start(value: Any, now: datetime) -> datetime | None:
    # fromisoformat fills missing hours/minutes with zeros, which can release the 24-hour hold early.
    if not isinstance(value, str) or not re.search(r"[Tt ]\d{2}:?\d{2}", value):
        return None
    started = _parse_time(value)
    return started if started is not None and started <= now else None


def market_snapshot_status(snapshot: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """Validate P3 market snapshot freshness and coverage without fetching it."""
    snap = snapshot or {}
    def count_value(value):
        value = _number(value)
        return int(value) if value is not None and value >= 0 and value == value.to_integral_value() else None

    count = count_value(snap.get("limit_down_count"))
    universe = count_value(snap.get("universe", snap.get("eligible")))
    eligible = count_value(snap.get("eligible_count", snap.get("eligible")))
    unresolved = count_value(snap.get("unresolved_count"))
    # Unresolved stocks may still be limit-down. Their possible count must stay on one side of the line.
    coverage_valid = (universe is not None and universe > 0 and eligible is not None and eligible <= universe
                      and unresolved is not None and unresolved <= universe - eligible)
    sources = _sources(snap.get("sources", snap.get("source")))
    as_of = _parse_time(snap.get("as_of"))
    current = now if now.tzinfo else now.replace(tzinfo=CST)
    age = current - as_of if as_of else None
    final = bool(snap.get("is_final", snap.get("final")))
    computed = COMPUTED_SNAPSHOT_SOURCES.get(tuple(sources))
    trusted = (computed is not None and (computed or not final)) or _official(sources)
    same_day_final = final and as_of is not None and as_of.date() == current.date()
    live = not final and age is not None and timedelta(seconds=-_CAPTURE_LAG_SECONDS) <= age <= timedelta(seconds=120)
    usable_source = trusted and (same_day_final or live)
    lower_bound_confirmed = count is not None and count > LIQUIDITY_SHOCK_LIMIT_DOWNS and usable_source
    # Coverage is sufficient only when unresolved stocks cannot change the gate.
    complete = bool(count is not None and coverage_valid
                    and (count > LIQUIDITY_SHOCK_LIMIT_DOWNS or count + unresolved <= LIQUIDITY_SHOCK_LIMIT_DOWNS)
                    and snap.get("coverage", snap.get("coverage_status")) and snap.get("status", snap.get("snapshot_status"))
                    and usable_source)
    return dict(status="clear" if complete else "incomplete", complete=complete, lower_bound_confirmed=lower_bound_confirmed,
                limit_down_count=count, lower_bound=count, as_of=snap.get("as_of"), sources=sources,
                reason_code="market_snapshot_valid" if complete else "market_snapshot_incomplete")


def liquidity_shock_gate(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Pure P3 one-shot defer state machine for a second-stop candidate."""
    data: dict[str, Any] = dict(payload or {})
    if not data.get("stop_loss_triggered"):
        return dict(status="not_applicable", action_eligible=False, reason_code="stop_loss_20_not_triggered")
    quote = data.get("quote")
    if quote is None:
        quote = {}
    elif not isinstance(quote, Mapping):
        quote = {field: getattr(quote, field, None)
                 for field in ("price", "source", "suspended", "limit_down_locked", "trading_status")}
    price = _number(quote.get("price", data.get("price")))
    line = _number(data.get("stop_loss_20"))
    if price is None or line is None or line <= 0:
        return dict(status="incomplete", action_eligible=False, reason_code="quote_or_stop_line_missing")
    now = data.get("now")
    if not isinstance(now, datetime):
        raise ValueError("liquidity shock review requires the captured evaluation time")
    if now.tzinfo is None:
        now = now.replace(tzinfo=CST)
    market = market_snapshot_status(data.get("market_snapshot"), now)
    existing = data.get("existing_defer")
    if existing is None:
        existing, started = {}, now if market["lower_bound_confirmed"] else None
    else:
        # Only no history may start a defer or pass as a first breach. An outstanding defer, even with empty or
        # unreadable evidence, without a verifiable start can neither clear nor restart the 24-hour window.
        started = _defer_start(existing.get("defer_started_at"), now) if isinstance(existing, Mapping) else None
        if started is None:
            return dict(status="incomplete", action_eligible=False, reason_code="defer_start_invalid")
    result = {"action_eligible": False}
    if started is not None:
        original_line = existing.get("original_stop_loss_20")
        line = _number(original_line) or line
        original_price = existing.get("original_price")
        due = started + timedelta(hours=24)
        result = dict(status="deferred", action_eligible=False, reason_code="price_stop2_liquidity_defer",
                      defer_started_at=started.isoformat(), review_due=due.isoformat(),
                      original_price=price if original_price is None else original_price,
                      original_stop_loss_20=line if original_line is None else original_line,
                      market_snapshot=data.get("market_snapshot"))
        if now < due:
            return result
    elif not market["complete"]:
        return dict(status="incomplete", action_eligible=False, reason_code="market_snapshot_incomplete")

    prefix = "review_" if started is not None else ""
    status = quote.get("trading_status")
    if quote.get("suspended") is None or quote.get("limit_down_locked") is None or status is None or not quote.get("source"):
        return result | dict(status="incomplete", reason_code=prefix + "quote_tradability_missing")
    if quote.get("suspended") or quote.get("limit_down_locked") or str(status).lower() not in {"trading", "active", "可交易"}:
        return result | dict(status="untradeable", reason_code=prefix + "quote_untradeable")
    if started is not None:
        recovered = price > line
        return result | dict(status="clear", action_eligible=not recovered,
                             reason_code="stop_loss_20_recovered" if recovered else "stop_loss_20_reconfirmed")
    return dict(status="clear", action_eligible=True, reason_code="stop_loss_20_clear", price=price, stop_loss_20=line)
