"""Risk review thresholds and persisted evidence invariants."""
from decimal import Decimal
from pathlib import Path

import pytest

from a_share_research.policy.models import MonitorSnapshot
from policy.helpers import snapshot, stock


ROOT = Path(__file__).resolve().parents[2] / "a_share_research/policy/guide"


def _snapshot(*, count=1, shares=100, **overrides):
    cycles = [stock(f"600{i:03d}", shares, **overrides) for i in range(count)]
    return snapshot(cycles, ledger_cash=100000 - count * shares * 100).model_dump()


@pytest.mark.parametrize(
    "count,shares,status,codes",
    [
        (1, 101, "over_budget", {"600000"}),  # A01
        (5, 100, "over_budget", {None}),  # A02
        (4, 100, "within_budget", set()),  # A03: exactly 2% per name, 8% total
        (1, 99, "within_budget", set()),  # A04
    ],
)
def test_budget_controls_review(count, shares, status, codes):
    payload = _snapshot(count=count, shares=shares)
    assert payload["account"]["risk_budget_status"] == status
    assert {item["code"] for item in payload["escalations"]} == codes
    assert payload["review_status"] == ("review_required" if codes else "cleared")
    assert payload["action_status"] == ("review_candidate" if codes else "no_action")
    assert payload["stop_reason"] == (None if codes else "clean_fast_gate")
    assert payload["requires_user_confirmation"] is False
    assert payload["manifest"]["writes"] is False
    for item in payload["escalations"]:
        assert item["reason_code"] == "risk_budget_exceeded"
        assert item["denominator"] == 100000
        assert item["denominator_source"] == "ledger_cash_and_quotes"
        assert item["ratio_pct"] > item["limit_pct"]


def test_budget_does_not_compare_rounded_percentages():
    result = _snapshot(stop_loss_20=Decimal("79.999999"))
    assert f"{result['holdings'][0]['stop_risk_pct']:.2f}" == "2.00"
    assert result["account"]["risk_budget_status"] == "over_budget"


def test_known_partial_risk_exceeds_portfolio_budget():
    cycles = [stock(f"600{i:03d}") for i in range(6)]
    from a_share_research.policy.domain import PriceQuote
    complete = {p.cycle.code: PriceQuote(price=100, quote_date="2026-11-02", quote_time="15:00:00",
                previous_close=100, source="fixture", industry_change_pct=0) for p in cycles}
    result = snapshot(cycles, quotes=complete | {"600005": None}, valuation_quotes=complete, ledger_cash=40000)
    assert result.account.total_stop_risk is result.account.total_stop_risk_pct is None
    assert result.account.known_stop_risk_lower_bound == 10000
    assert result.account.risk_budget_status == "over_budget"
    assert [e.code for e in result.escalations if e.reason_code == "risk_budget_exceeded"] == [None]


@pytest.mark.parametrize(
    "field,value",
    [
        ("review_status", "cleared"),
        ("action_status", "no_action"),
        ("stop_reason", "clean_fast_gate"),
    ],
)
def test_contract_rejects_over_budget_clean_combinations(
    field, value
):
    payload = _snapshot(shares=101)
    payload[field] = value
    if field == "stop_reason":
        payload["manifest"][field] = value
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


@pytest.mark.parametrize("field,patch", [
    ("account", {}),
    ("account", {"risk_policy": None}),
    ("account", {"risk_budget_status": None}),
    ("account", {"total_stop_risk": None}),
    ("account", {"portfolio_value": True}),
    ("quote_coverage", {"active": 2, "priced": 2}),
])
def test_contract_requires_current_safety_evidence(field, patch):
    payload = _snapshot()
    payload[field] = payload[field] | patch if patch else {}
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


@pytest.mark.parametrize("duplicate", [False, True])
def test_over_budget_requires_one_escalation(duplicate):
    payload = _snapshot(shares=101)
    payload["escalations"] *= 2 if duplicate else 0
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


@pytest.mark.parametrize("field,bad", [
    ("market_value", None), ("stop_risk", True),
    ("stop_risk_pct", "0"), ("portfolio_weight_pct", -1),
])
def test_clean_contract_rejects_invalid_holding_risk(field, bad):
    payload = _snapshot()
    payload["holdings"][0][field] = bad
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


@pytest.mark.parametrize("field,bad", [
    ("status", "stale"), ("price", 0), ("source", ""), ("as_of", "invalid"),
])
def test_clean_contract_requires_usable_quote_evidence(field, bad):
    payload = _snapshot()
    payload["holdings"][0]["quote"][field] = bad
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


def test_omitted_stop_reason_cannot_bypass_clean_evidence():
    payload = _snapshot()
    payload["stop_reason"] = payload["manifest"]["stop_reason"] = None
    payload["holdings"][0]["quote"] = {}
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


@pytest.mark.parametrize("code,missing", [("600000", "lower_bound"), (None, "holding_risk")])
def test_over_budget_requires_evidence_not_only_detail(code, missing):
    payload = _snapshot(shares=101)
    payload["escalations"][0]["code"] = code
    payload["account"].update(total_stop_risk=None, total_stop_risk_pct=None)
    if missing == "lower_bound":
        payload["account"]["known_stop_risk_lower_bound"] = None
    else:
        payload["holdings"][0].update(stop_risk=None, stop_risk_pct=None)
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(payload)


def test_portfolio_escalation_routes_only_to_existing_reference(
):
    payload = _snapshot(count=5)
    skill = (ROOT / "a-stock-monitor/SKILL.md").read_text()
    rows = [
        line
        for line in skill.splitlines()
        if line.startswith("|") and "risk_budget_exceeded" in line
    ]
    assert len(rows) == 1
    assert "references/portfolio-risk.md" in rows[0]
    reference = ROOT / "a-stock-monitor/references/portfolio-risk.md"
    # Deterministic route replay: one injected snapshot + one reference, no tools/network/model.
    assert [(item["code"], item["reason_code"]) for item in payload["escalations"]] == [
        (None, "risk_budget_exceeded")
    ]
    assert payload["action_status"] == "review_candidate"
    assert reference.exists()
