from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from a_share_research.core.providers.tushare_fundamentals import (
    TushareFundamentalsProvider,
)


class _FakeProClient:
    def __init__(self, df: pd.DataFrame):
        self._df = df

    def stock_basic(self, exchange, list_status, fields):
        return self._df


def _sample_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts_code": ["600036.SH", "002594.SZ"],
            "industry": ["银行", "汽车整车"],
        }
    )


def test_fetch_industry_map_uses_cache_within_ttl(tmp_path):
    cache_path = tmp_path / "cache.json"
    _write_industry_cache(cache_path, {"600036": "银行"}, time.time())
    provider = TushareFundamentalsProvider(
        token="fake-token", cache_path=cache_path, ttl_seconds=3600
    )
    result = provider.fetch_industry_map()
    assert result.status == "ok"
    assert result.value == {"600036": "银行"}
    assert result.source_as_of is None


@pytest.mark.parametrize("unusable", ["stale", "corrupt"])
def test_fetch_industry_map_refreshes_unusable_cache(tmp_path, unusable):
    cache_path = tmp_path / "cache.json"
    if unusable == "corrupt":
        cache_path.write_text("{")
    else:
        _write_industry_cache(cache_path, {"600036": "银行"}, time.time() - 999999)
    provider = TushareFundamentalsProvider(
        token="fake-token",
        cache_path=cache_path,
        ttl_seconds=3600,
        client=_FakeProClient(_sample_df()),
    )
    result = provider.fetch_industry_map()
    assert result.value == {"600036": "银行", "002594": "汽车整车"}


def test_fetch_industry_map_drops_nan_industries_and_normalizes_values(tmp_path):
    provider = TushareFundamentalsProvider(
        token="fake-token",
        cache_path=tmp_path / "cache.json",
        client=_FakeProClient(
            pd.DataFrame(
                {
                    "ts_code": ["600036.SH", "002594.SZ", "000001.SZ", "300750.SZ"],
                    "industry": [" 银行 ", float("nan"), None, 123],
                }
            )
        ),
    )

    result = provider.fetch_industry_map()

    assert result.status == "ok"
    assert result.value == {"600036": "银行", "300750": "123"}


def _write_industry_cache(
    path: Path,
    industry_map: object,
    fetched_at_epoch: int | float,
) -> None:
    fetched_at = datetime.fromtimestamp(fetched_at_epoch).isoformat()
    path.write_text(
        json.dumps(
            {
                "industry_map": industry_map,
                "fetched_at": fetched_at,
            }
        )
    )


@pytest.mark.parametrize("age, error_code", [(7200, "CACHE_STALE"), (-60, "CACHE_MISSING")])
def test_read_cached_industry_map_rejects_stale_or_future_timestamp(
    tmp_path, age, error_code
):
    cache_path = tmp_path / "cache.json"
    _write_industry_cache(cache_path, {"600036": "银行"}, time.time() - age)
    provider = TushareFundamentalsProvider(cache_path=cache_path, ttl_seconds=3600)

    result = provider.read_cached_industry_map()

    assert result.status == "failed"
    assert result.error_code == error_code
    assert result.value is None
