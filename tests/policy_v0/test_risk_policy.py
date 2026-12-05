"""Domain tests for risk attribution, untradable boards, decision parameters, and denominator evidence."""

import pytest

from a_share_research.policy.v0 import commands_holdings, risk_budget, risk_policy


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
    risk = commands_holdings.calculate_position_risk(
        800, price, 20.665, 75911.02, reference_cost
    )
    assert risk["stop_risk"] == pytest.approx(800 * max(price - 20.665, 0))
    assert risk["stop_risk_unrealized_gain"] == (
        None if gain is None else pytest.approx(gain)
    )


def test_breach_detail_reports_drivers_and_unknown_attribution():
    limits = risk_budget.policy(6, 18)
    positions = [
        {"code": "600900", "stop_risk": 6996.0, "stop_risk_unrealized_gain": 3366.88},
        {"code": "603606", "stop_risk": 8000.0, "stop_risk_unrealized_gain": None},
    ]
    breaches = risk_budget.assess(
        positions, 75911.02, limits, denominator_source="cli+policy_file"
    )["breaches"]
    detail = {item["code"]: item["detail"] for item in breaches}
    assert "principal=3629.12 CNY; unrealized_gain=3366.88 CNY" in detail["600900"]
    assert "denominator_source=cli+policy_file" in detail["600900"]
    assert "principal=unknown; unrealized_gain=unknown" in detail[None]


def test_portfolio_attribution_is_unknown_when_any_position_split_is_unknown():
    positions = [
        {"code": "600900", "stop_risk": 9000.0, "stop_risk_unrealized_gain": 3000.0},
        {"code": "603606", "stop_risk": None, "stop_risk_unrealized_gain": None},
    ]
    breaches = risk_budget.assess(positions, 100000, risk_budget.policy(10, 8))[
        "breaches"
    ]
    assert [item["code"] for item in breaches] == [None]
    assert "principal=unknown; unrealized_gain=unknown" in breaches[0]["detail"]


def test_untradable_boards_and_decision_parameter_validation():
    assert risk_policy.untradable_boards(["STAR", "BSE"]) == ["STAR", "BSE"]
    risk_policy.validate_decision_parameters({"drawdown_halt_amount": 15000, "slippage_bps": 10})
    with pytest.raises(risk_policy.RiskPolicyError, match="missing fund decision parameters"):
        risk_policy.validate_decision_parameters({"drawdown_halt_amount": 15000})
    with pytest.raises(risk_policy.RiskPolicyError, match="slippage_bps"):
        risk_policy.validate_decision_parameters({"drawdown_halt_amount": 15000, "slippage_bps": 10000})


@pytest.mark.parametrize("bad", ["STAR", ["CHINEXT"], ["STAR", "STAR"]])
def test_invalid_untradable_boards_fail_closed(bad):
    with pytest.raises(risk_policy.RiskPolicyError, match="untradable_boards"):
        risk_policy.untradable_boards(bad)


def test_benchmark_sleeve_has_zero_stop_risk_without_a_stop_line():
    from a_share_research.policy.v0.domain import BENCHMARK

    risk = commands_holdings.calculate_position_risk(10000, 1.106, None, 100000, 1.1, code=BENCHMARK)
    assert (risk["market_value"], risk["stop_risk"], risk["stop_risk_pct"], risk["stop_risk_unrealized_gain"]) == (
        pytest.approx(11060), 0, 0, 0)
    assert commands_holdings.calculate_position_risk(100, 30.0, None, 100000, code="600900")["stop_risk"] is None
