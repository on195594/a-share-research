from __future__ import annotations

import pytest

from a_share_research.policy.v0 import paths


def test_invalid_config_permissions_fail_closed(tmp_path) -> None:
    config = tmp_path / "parameters.json"
    config.write_text("{}\n", encoding="utf-8")
    config.chmod(0o644)
    with pytest.raises(RuntimeError, match="0600"):
        paths.read_private_config(config)
