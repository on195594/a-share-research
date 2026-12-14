"""Feasibility decisions for a fictional structured account."""
from dataclasses import replace
from decimal import Decimal

import pytest

from a_share_research.policy import risk
from a_share_research.policy.portfolio_scenario import Holding, Leg, adjudicate


@pytest.fixture
def frozen():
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
    policy = dict(
        policy_id="fixture-policy", source="policy_file", account_scope="fixture-account", currency="CNY",
        effective_from="2026-01-01T00:00:00+08:00", effective_to=None,
        confirmed_at="2026-01-01T00:00:00+08:00", confirmation_ref="fixture",
        max_position_risk_pct=6.0, max_portfolio_risk_pct=18.0,
        drawdown_halt_amount=15000.0, slippage_bps=10.0, untradable_boards=["STAR"],
        field_sources={
            "max_position_risk_pct": "policy_file", "max_portfolio_risk_pct": "policy_file",
            "drawdown_halt_amount": "policy_file", "slippage_bps": "policy_file",
            "untradable_boards": "policy_file",
        },
    )
    risk.validate_parameters(policy)
    return dict(holdings=holdings, closes=closes, cash=Decimal("1500"), total_assets=Decimal("91000"),
                risk_policy=policy, pool_drawdown=Decimal(0))


def test_minimum_reduction_and_partial_sale(frozen):
    first = adjudicate(**frozen, legs=[Leg("sell", "600981", 100)])
    assert first["reductions"] == {"600981": {"required_shares": 200, "executable_shares": 200}}
    sale = first["legs"][0]
    assert sale["status"] == "executable" and sale["position_stop_risk_pct"] > 6
    restored = adjudicate(**frozen, legs=[Leg("sell", "600981", 200)])["legs"][0]
    assert restored["position_stop_risk_pct"] == pytest.approx(5250 / Decimal("90987.45") * 100)
    assert restored["position_stop_risk_pct"] <= 6


def test_rotation_uses_net_proceeds_and_reports_in_execution_order(frozen):
    # At close, 800 shares fit the gross proceeds plus cash. They exceed net spendable cash.
    sale = Leg("sell", "600981", 700)
    result = adjudicate(**frozen, legs=[Leg("buy", "000981", 700), sale])
    sold, bought = result["legs"]
    assert [(r["index"], r["status"]) for r in result["legs"]] == [(1, "executable"), (0, "executable")]
    assert sold["cash_delta"] == Decimal("17468.59") and bought["cash_delta"] == Decimal("-16646.80")
    assert result["cash_after"] == Decimal("2321.79")
    # At frozen closes the only asset change is both sides' slippage and fees.
    assert result["total_assets_after"] == Decimal("90946.79")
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
    assert sale["cash_delta"] == Decimal("22460.42")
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


def test_keep_does_not_force_sell_even_when_over_budget_and_drawdown_halted(frozen):
    frozen["pool_drawdown"] = Decimal("15000")
    result = adjudicate(**frozen, legs=[])
    assert result["legs"] == []
    assert result["cash_after"] == 1500
    assert result["total_assets_after"] == 91000
    assert result["reductions"] == {"600981": {"required_shares": 200, "executable_shares": 200}}


def test_swap_buys_are_bounded_by_cash_and_risk_only(frozen):
    # The owner retired the trial-principal cap on 2026-12-01: sale proceeds fund any number of buy legs.
    result = adjudicate(**frozen, legs=[Leg("sell", "600981", 200), Leg("buy", "000981", 100), Leg("buy", "000981", 100)])
    assert [leg["status"] for leg in result["legs"]] == ["executable"] * 3
    assert "trial_principal_after" not in result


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
    assert sale["position_stop_risk_pct"] == pytest.approx(6750 / Decimal(91000) * 100)
    assert result["total_stop_risk_pct"] == pytest.approx(16750 / Decimal(91000) * 100)


def test_off_account_strategy_cash_enlarges_risk_denominator_but_is_not_buyable(frozen):
    # Reviewer example: 100k in account (80k stock + 20k cash), 100k off-account, 8000 stop risk -> 4% (under 6% budget).
    policy = frozen["risk_policy"] | dict(off_account_strategy_cash=100000.0)
    policy["field_sources"] = frozen["risk_policy"]["field_sources"] | {"off_account_strategy_cash": "policy_file"}
    risk.validate_parameters(policy)
    holdings = {"600981": Holding(4000, 4000, Decimal("18"), "A")}
    closes = {"600981": Decimal("20"), "605984": Decimal("20")}

    idle = adjudicate(holdings, closes, [], cash=Decimal("20000"), total_assets=Decimal("100000"),
                      risk_policy=policy, pool_drawdown=Decimal(0))
    assert idle["reductions"] == {}
    assert idle["total_assets_after"] == Decimal("100000.0")
    assert idle["total_stop_risk_pct"] == pytest.approx(4.0)

    # Off-account cash is denominator only: buying > 20k in-account cash is still rejected as insufficient_cash.
    over_cash = adjudicate(holdings, closes, [Leg("buy", "605984", 1500, "A")], cash=Decimal("20000"),
                           total_assets=Decimal("100000"), risk_policy=policy, pool_drawdown=Decimal(0))
    assert over_cash["legs"][0]["reason_code"] == "insufficient_cash"
    assert over_cash["legs"][0]["total_stop_risk_pct"] == pytest.approx(4.0)

    # A breach above 6% of 200k (12,000) computes reductions against the 200k denominator, not 100k.
    breached = {"600981": Holding(4000, 4000, Decimal("16.50"), "A")}  # 14,000 stop risk -> 7% of 200k
    reduced = adjudicate(breached, closes, [], cash=Decimal("20000"), total_assets=Decimal("100000"),
                         risk_policy=policy, pool_drawdown=Decimal(0))
    assert reduced["reductions"] == {"600981": {"required_shares": 600, "executable_shares": 600}}
    assert reduced["total_stop_risk_pct"] == pytest.approx(7.0)


def test_adjudicate_plan_matches_shared_settlement_and_dict_view(frozen):
    from a_share_research.core import trading_costs
    from a_share_research.policy.portfolio_scenario import adjudicate_plan

    holdings = frozen["holdings"] | {"515800": Holding(5000, 5000, None, None)}
    closes = frozen["closes"] | {"515800": Decimal("1.106")}
    legs = [Leg("sell", "515800", 2000), Leg("sell", "600981", 200), Leg("buy", "605984", 100, "A"),
            Leg("buy", "688984", 200, "F")]
    plan = adjudicate_plan(holdings, closes, legs, cash=frozen["cash"], total_assets=frozen["total_assets"],
                           risk_policy=frozen["risk_policy"], pool_drawdown=frozen["pool_drawdown"])
    as_dict = adjudicate(holdings, closes, legs, cash=frozen["cash"], total_assets=frozen["total_assets"],
                         risk_policy=frozen["risk_policy"], pool_drawdown=frozen["pool_drawdown"])
    assert plan.to_dict() == as_dict
    slippage = Decimal(str(frozen["risk_policy"]["slippage_bps"]))
    for ruled in plan.legs:
        if ruled.executed_shares:
            assert ruled.settlement is not None
            expected = trading_costs.settle(ruled.side, ruled.code, ruled.executed_shares, closes[ruled.code], slippage)
            assert ruled.settlement == expected
            assert ruled.cash_delta == expected.cash_delta
            assert expected.fees + expected.slippage_yuan == expected.known_cost
            if ruled.code == "515800":
                assert expected.transfer_fee == Decimal(0) and expected.stamp_tax == Decimal(0)
        else:
            assert ruled.settlement is None
