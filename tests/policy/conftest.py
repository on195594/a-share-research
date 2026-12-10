import json
from pathlib import Path

import pytest


@pytest.fixture
def five_holdings():
    return json.loads((Path(__file__).parent / "fixtures/monitor/five-holding-snapshot.json").read_text())
