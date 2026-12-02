from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

MODULES = (
    "framework_catalog",
    "market_quotes",
    "position_ledger",
    "paths",
    "domain",
    "db",
    "commands_holdings",
    "commands_monitor",
)


def test_runtime_modules_import_from_package() -> None:
    for module in MODULES:
        importlib.import_module(f"a_share_research.policy.v0.{module}")


def test_domain_routing_is_independent_of_checklist_import_order() -> None:
    root = Path(__file__).resolve().parents[2]
    script = (
        "import sys; from a_share_research.policy.v0 import domain; "
        "assert 'a_share_research.policy.v0.checklist' not in sys.modules; "
        "assert domain.infer_framework('煤炭开采') == ('C资源', True); "
        "assert domain.get_stop_loss_pct('F科技') == (0.80, 0.72)"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
