def test_market_data_exports_every_error_code() -> None:
    from typing import get_args

    from a_share_research.core import market_data

    codes = set(get_args(market_data.MarketDataErrorCode))
    assert codes <= set(market_data.__all__)
    assert all(getattr(market_data, code) == code for code in codes)


def test_now_is_timezone_aware_shanghai() -> None:
    from datetime import datetime, timedelta

    from a_share_research.core.market_data import now

    parsed = datetime.fromisoformat(now())
    assert parsed.utcoffset() == timedelta(hours=8)
