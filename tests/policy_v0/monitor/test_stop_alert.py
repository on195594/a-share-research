"""Intraday stop-line alerts from canonical holding stops, deduplicated per day."""

import pytest

from a_share_research.policy.v0.commands_holdings import new_stop_alerts, stop_level

# 000963 stops after the 2026-09-17 dividend adjustment.
STOP1, STOP2 = 24.824, 23.364


@pytest.mark.parametrize(
    ("price", "level"),
    [(26.21, None), (25.50, "near"), (24.824, "stop1"), (23.0, "stop2")],
)
def test_stop_level_uses_canonical_lines(price, level):
    assert stop_level(price, STOP1, STOP2) == level


def test_alerts_once_per_day_per_worsening_level():
    alerts, state = new_stop_alerts({"000963": "near"}, {}, "2026-10-22")
    assert alerts == [("000963", "near")]
    assert new_stop_alerts({"000963": "near"}, state, "2026-10-22")[0] == []
    alerts, state = new_stop_alerts({"000963": "stop1"}, state, "2026-10-22")
    assert alerts == [("000963", "stop1")]
    assert new_stop_alerts({"000963": "near"}, state, "2026-10-22")[0] == []
    assert new_stop_alerts({"000963": "stop1"}, state, "2026-10-23")[0] == [("000963", "stop1")]
