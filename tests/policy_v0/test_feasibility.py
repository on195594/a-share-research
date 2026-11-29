"""Feasibility decisions for a fictional structured account."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json

import pytest

from a_share_research.policy import evaluation
from a_share_research.policy.v0 import risk_policy
from a_share_research.policy.v0.portfolio_scenario import Holding, Leg, adjudicate


@pytest.fixture
def frozen(tmp_path):
    holdings = {
        "600981": Holding(900, 900, Decimal("17.50"), "A"),
        "000981": Holding(800, 800, Decimal("22.75"), "A"),
        "601982": Holding(1200, 1200, Decimal("7"), "A"),
        "002982": Holding(600, 600, Decimal("18"), "A"),
        "603983": Holding(500, 500, Decimal("18"), "A"),
        "001983": Holding(400, 400, Decimal("26.50"), "A"),
    }
    closes = {
        "600981": Decimal("25"), "000981": Decimal("23.75"), "601982": Decimal("10"),
        "002982": Decimal("20"), "603983": Decimal("24"), "001983": Decimal("30"),
        "688984": Decimal("42"), "605984": Decimal("16"),
    }
    parameters = dict(
        schema_version=1, policy_id="fixture-policy", account_scope="fixture-account", currency="CNY",
        effective_from="2026-01-01T00:00:00+08:00", confirmed_at="2026-01-01T00:00:00+08:00",
        confirmation_ref="fixture", max_position_risk_pct=6, max_portfolio_risk_pct=18,
        max_trial_principal=20000, drawdown_halt_amount=15000, slippage_bps=10, untradable_boards=["STAR"],
    )
    policy_file = tmp_path / "risk-policy.json"
    policy_file.touch(mode=0o600)
    policy_file.write_text(json.dumps(parameters))
    policy = risk_policy.resolve_risk_parameters(
        policy_file=str(policy_file), account_scope="fixture-account", portfolio_value=91000,
        now=datetime.fromisoformat("2026-06-01T00:00:00+08:00"),
    )
    evaluation.validate_parameters(policy.risk_policy)
    return dict(holdings=holdings, closes=closes, cash=Decimal("1500"), total_assets=Decimal("91000"),
                risk_policy=policy.risk_policy, trial_principal=Decimal(0), pool_drawdown=Decimal(0))


def test_minimum_reduction_and_partial_sale(frozen):
    first = adjudicate(**frozen, legs=[Leg("sell", "600981", 100)])
    assert first["reductions"] == {"600981": {"required_shares": 200, "executable_shares": 200}}
    sale = first["legs"][0]
    assert sale["status"] == "executable" and sale["position_stop_risk_pct"] > 6
    restored = adjudicate(**frozen, legs=[Leg("sell", "600981", 200)])["legs"][0]
    assert restored["position_stop_risk_pct"] == pytest.approx(5250 / 90987.45 * 100)
    assert restored["position_stop_risk_pct"] <= 6


def test_rotation_uses_net_proceeds_and_reports_in_execution_order(frozen):
    # At close, 800 shares fit the gross proceeds plus cash. They exceed net spendable cash.
    sale = Leg("sell", "600981", 700)
    result = adjudicate(**frozen, legs=[Leg("buy", "000981", 700), sale])
    sold, bought = result["legs"]
    assert [(r["index"], r["status"]) for r in result["legs"]] == [(1, "executable"), (0, "executable")]
    assert sold["cash_delta"] == 17468.59 and bought["cash_delta"] == -16646.80
    assert result["cash_after"] == 2321.79
    # At frozen closes the only asset change is both sides' slippage and fees.
    assert result["total_assets_after"] == 90946.79
    assert frozen["cash"] + 700 * frozen["closes"]["600981"] >= 800 * frozen["closes"]["000981"]
    rejected = adjudicate(**frozen, legs=[Leg("buy", "000981", 800), sale])["legs"][1]
    assert (rejected["reason_code"], rejected["executed_shares"]) == ("insufficient_cash", 0)
    assert rejected["cash_after"] == sold["cash_after"] and "55.60" in rejected["detail"]


def test_t_plus_one_limits_relief_and_cannot_fund_a_purchase(frozen):
    # Only change the frozen sellable quantity to represent unsettled shares.
    holding = frozen["holdings"]["600981"]
    frozen["holdings"]["600981"] = replace(holding, sellable_shares=100)
    result = adjudicate(**frozen, legs=[Leg("sell", "600981", 200), Leg("buy", "000981", 100)])
    assert result["reductions"]["600981"] == {"required_shares": 200, "executable_shares": 100}
    assert [r["reason_code"] for r in result["legs"]] == ["insufficient_sellable", "insufficient_cash"]
    assert result["cash_after"] == 1500
    repeated = adjudicate(**frozen, legs=[Leg("sell", "600981", 100)] * 2)
    assert [r["executed_shares"] for r in repeated["legs"]] == [100, 0]


def test_board_and_lot_rules_on_frozen_candidates(frozen):
    result = adjudicate(**frozen, legs=[Leg("sell", "600981", 900), Leg("buy", "688984", 200, "F"),
                                       Leg("buy", "605984", 99, "A"), Leg("buy", "605984", 199, "A")])
    sale, star, small, rounded = result["legs"]
    # A full exit crosses the turnover at which proportional commission exceeds the minimum.
    assert sale["cash_delta"] == 22460.42
    assert star["reason_code"] == "untradable_board" and "科创板" in star["detail"]
    assert small["reason_code"] == "below_lot"
    assert (rounded["status"], rounded["executed_shares"], rounded["reason_code"]) == ("adjusted", 100, "rounded_to_lot")
    assert rounded["position_stop_risk_pct"] > 0


def test_drawdown_at_threshold_blocks_only_the_buy(frozen):
    frozen["pool_drawdown"] = Decimal("15000")
    result = adjudicate(**frozen, legs=[Leg("buy", "605984", 100, "A"), Leg("sell", "600981", 200)])
    sale, buy = result["legs"]
    assert sale["status"] == "executable" and buy["reason_code"] == "drawdown_halt"
    assert buy["executed_shares"] == 0 and "15000" in buy["detail"]


@pytest.mark.parametrize(("opening_principal", "last_status"), [("15235.20", "executable"), ("15235.21", "rejected")])
def test_two_buy_legs_at_trial_cap_and_one_cent_over(frozen, opening_principal, last_status):
    # Each 100-share buy commits 2,382.40 including costs. Sale proceeds do not release trial basis.
    frozen["trial_principal"] = Decimal(opening_principal)
    result = adjudicate(**frozen, legs=[Leg("sell", "600981", 200), Leg("buy", "000981", 100), Leg("buy", "000981", 100)])
    _, first, last = result["legs"]
    assert first["status"] == "executable" and last["status"] == last_status
    if last_status == "executable":
        assert result["trial_principal_after"] == 20000
    else:
        assert last["reason_code"] == "trial_principal_limit" and last["cash_after"] == first["cash_after"]
        assert result["trial_principal_after"] == 17617.61


@pytest.mark.parametrize(("legs", "reason"), [
    ([Leg("buy", "601982", 100)], "position_risk_limit"),  # An existing breach on another stock.
    ([Leg("sell", "600981", 200), Leg("buy", "600981", 200)], "position_risk_limit"),
    ([Leg("sell", "600981", 200), Leg("sell", "000981", 600), Leg("buy", "002982", 800)], "portfolio_risk_limit"),
])
def test_buy_requires_both_post_trade_risk_limits(frozen, legs, reason):
    result = adjudicate(**frozen, legs=legs)
    last = result["legs"][-1]
    assert last["reason_code"] == reason and last["executed_shares"] == 0
    assert "上限" in last["detail"]


def test_suspended_holding_retains_risk_at_last_valid_close(frozen):
    # The frozen close of 25 is the last valid close before suspension.
    frozen["holdings"]["600981"] = replace(frozen["holdings"]["600981"], sellable_shares=0)
    result = adjudicate(**frozen, legs=[Leg("sell", "600981", 100)])
    sale = result["legs"][0]
    assert (sale["reason_code"], sale["executed_shares"]) == ("insufficient_sellable", 0)
    assert sale["position_stop_risk_pct"] == pytest.approx(6750 / 91000 * 100)
    assert result["total_stop_risk_pct"] == pytest.approx(16750 / 91000 * 100)
