"""Load the standalone offline judgment scoring script from scripts/."""

import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/judgment_scoring_offline.py"
_MODULE = None


def load():
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location("judgment_scoring_offline", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["judgment_scoring_offline"] = module
        spec.loader.exec_module(module)
        _MODULE = module
    return _MODULE
