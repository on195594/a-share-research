"""Domain tests for risk attribution, untradable boards, decision parameters, and denominator evidence."""

import pytest

from decimal import Decimal
from a_share_research.policy import risk


@pytest.mark.parametrize(
    "price,reference_cost,gain",
    [
        (29.41, 25.2014, 3366.88),
        (29.41, None, None),
        (20.665, 25.2014, 0.0),
        (19.0, 25.2014, 0.0),
    ],
)
def test_stop_risk_splits_into_principal_and_unrealized_gain(
    price, reference_cost, gain
):
    result = risk.calculate_position_risk(
        800, price, 20.665, 75911.02, reference_cost
    )
    assert result["stop_risk"] == 800 * max(Decimal(str(price)) - Decimal("20.665"), 0)
    assert result["stop_risk_unrealized_gain"] == (
        None if gain is None else Decimal(str(gain))
    )


def test_breach_detail_reports_drivers_and_unknown_attribution():
    limits = dict(max_position_risk_pct=6, max_portfolio_risk_pct=18)
    positions = [
        {"code": "600900", "stop_risk": 6996.0, "stop_risk_unrealized_gain": 3366.88},
        {"code": "603606", "stop_risk": 8000.0, "stop_risk_unrealized_gain": None},
    ]
    breaches = risk.assess(
        positions, 75911.02, limits, denominator_source="ledger_cash_and_quotes"
    )["breaches"]
    by_code = {item["code"]: item for item in breaches}
    assert by_code["600900"]["principal"] == Decimal("3629.12")
    assert by_code["600900"]["unrealized_gain"] == Decimal("3366.88")
    assert by_code["600900"]["denominator_source"] == "ledger_cash_and_quotes"
    assert by_code[None]["principal"] is by_code[None]["unrealized_gain"] is None


def test_portfolio_attribution_is_unknown_when_any_position_split_is_unknown():
    positions = [
        {"code": "600900", "stop_risk": 9000.0, "stop_risk_unrealized_gain": 3000.0},
        {"code": "603606", "stop_risk": None, "stop_risk_unrealized_gain": None},
    ]
    breaches = risk.assess(positions, 100000, dict(max_position_risk_pct=10, max_portfolio_risk_pct=8))[
        "breaches"
    ]
    assert [item["code"] for item in breaches] == [None]
    assert breaches[0]["principal"] is breaches[0]["unrealized_gain"] is None


def test_untradable_boards_and_decision_parameter_validation():
    assert risk.untradable_boards(["STAR", "BSE"]) == ["STAR", "BSE"]
    risk.validate_decision_parameters({"drawdown_halt_amount": 15000, "slippage_bps": 10})
    with pytest.raises(risk.RiskPolicyError, match="missing fund decision parameters"):
        risk.validate_decision_parameters({"drawdown_halt_amount": 15000})
    with pytest.raises(risk.RiskPolicyError, match="slippage_bps"):
        risk.validate_decision_parameters({"drawdown_halt_amount": 15000, "slippage_bps": 10000})


@pytest.mark.parametrize("bad", ["STAR", ["CHINEXT"], ["STAR", "STAR"]])
def test_invalid_untradable_boards_fail_closed(bad):
    with pytest.raises(risk.RiskPolicyError, match="untradable_boards"):
        risk.untradable_boards(bad)
