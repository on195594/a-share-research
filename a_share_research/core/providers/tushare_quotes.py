from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, timedelta

import pandas as pd

from a_share_research.core import boards
from a_share_research.core.market_data import SOURCE_STALE, MarketDataResult
from a_share_research.core.providers.tushare_common import (
    FrameResult, TushareProviderBase, compact_date, date_range, invalid_argument_result, parse_date, schema_failure_result,
)
from a_share_research.core.stock_codes import to_tushare_security_code

DAILY_SOURCE = "tushare.daily"
INDEX_DAILY_SOURCE = "tushare.index_daily"
SUSPEND_SOURCE = "tushare.suspend_d"
TRADE_CAL_SOURCE = "tushare.trade_cal"
TUSHARE_VOLUME_UNIT = "hand"


class TushareMarketDataProvider(TushareProviderBase):
    """Tushare Pro implementation of the market-data provider boundary."""

    def fetch_close_price(self, code: str, target_date: str) -> MarketDataResult[float]:
        """Close on or before target_date, within the preceding 10 calendar days."""
        try:
            target = parse_date(target_date)
            start = target - timedelta(days=10)
        except (ValueError, OverflowError) as exc:
            return invalid_argument_result(DAILY_SOURCE, exc)
        result = self._fetch_daily(code, start, target, "close_price")
        if result.value is None:
            return replace(result, value=None, status="failed")
        assert not result.value.empty
        row = result.value.iloc[-1]
        freshness = (target - parse_date(str(row["date"]))).days
        return replace(result, value=float(row["close"]), status="ok" if freshness == 0 else "degraded",
                       fallback_source=None, error_code=None, error_message=None, freshness_days=freshness,
                       fallback_reason=None if freshness == 0 else "NEAREST_AVAILABLE_PRICE")

    def fetch_daily_bars(self, code: str, start_date: str, end_date: str) -> FrameResult:
        """Unadjusted daily bars; suspended days have no row."""
        try:
            start, end = date_range(start_date, end_date)
        except (ValueError, OverflowError) as exc:
            return invalid_argument_result(DAILY_SOURCE, exc)
        return self._fetch_daily(code, start, end, "daily_bars")

    def fetch_suspended_days(self, code: str, start_date: str, end_date: str) -> FrameResult:
        """Whole-day suspensions as `trade_date` rows (YYYYMMDD); an empty frame means none."""
        try:
            ts_code = to_tushare_security_code(code)
            start, end = date_range(start_date, end_date)
        except (ValueError, OverflowError) as exc:
            return invalid_argument_result(SUSPEND_SOURCE, exc)
        return self._request_frame(
            SUSPEND_SOURCE, "suspend_d",
            {"ts_code": ts_code, "start_date": compact_date(start), "end_date": compact_date(end),
             "suspend_type": "S", "fields": "trade_date,suspend_type,suspend_timing"},
            {"trade_date", "suspend_type", "suspend_timing"},
            allow_empty=True, normalize=_whole_day_suspensions,
        )

    def fetch_trading_calendar(self, start_date: str, end_date: str) -> FrameResult:
        """Shanghai Stock Exchange calendar, including closed days for coverage validation."""
        try:
            start, end = date_range(start_date, end_date)
        except (ValueError, OverflowError) as exc:
            return invalid_argument_result(TRADE_CAL_SOURCE, exc)
        return self._request_frame(
            TRADE_CAL_SOURCE, "trade_cal",
            {"exchange": "SSE", "start_date": compact_date(start), "end_date": compact_date(end),
             "fields": "cal_date,is_open"},
            {"cal_date", "is_open"}, normalize=lambda raw: _trading_calendar(raw, start, end),
        )

    def fetch_index_bars(self, symbol: str, start_date: str, end_date: str) -> FrameResult:
        """Index closing points only; total-return indices need not have OHLC/volume."""
        try:
            ts_code = to_tushare_index_code(symbol)
            start, end = date_range(start_date, end_date)
        except ValueError as exc:
            return invalid_argument_result(INDEX_DAILY_SOURCE, exc)
        return self._request_frame(
            INDEX_DAILY_SOURCE, "index_daily",
            {"ts_code": ts_code, "start_date": compact_date(start), "end_date": compact_date(end),
             "fields": "trade_date,close"},
            {"trade_date", "close"}, normalize=lambda raw: _normalize_requested_bars(raw, "index_bars", start, end),
        )

    def _fetch_daily(self, code: str, start: date, end: date, purpose: str) -> FrameResult:
        try:
            ts_code = to_tushare_security_code(code)
        except ValueError as exc:
            return invalid_argument_result(DAILY_SOURCE, exc)
        return self._request_frame(
            DAILY_SOURCE,
            "fund_daily" if boards.exchange_fund(code) else "daily",
            {"ts_code": ts_code, "start_date": compact_date(start), "end_date": compact_date(end),
             "fields": "ts_code,trade_date,open,high,low,close,vol,amount"},
            {"trade_date", "open", "high", "low", "close"},
            normalize=lambda raw: _normalize_requested_bars(raw, purpose, start, end),
        )


def _whole_day_suspensions(result: FrameResult) -> FrameResult:
    try:
        frame = result.value
        # Only blank timing marks a full-day halt.
        full_day = frame["suspend_timing"].isna() | frame["suspend_timing"].eq("")
        selected = frame.loc[frame["suspend_type"].eq("S") & full_day].copy()
        selected["trade_date"] = selected["trade_date"].map(lambda value: compact_date(str(value)))
    except (TypeError, ValueError) as exc:
        return schema_failure_result(result, exc)
    return replace(result, value=selected, row_count=len(selected))


def _trading_calendar(result: FrameResult, start: date, end: date) -> FrameResult:
    try:
        frame = result.value
        frame["cal_date"] = frame["cal_date"].map(lambda value: parse_date(str(value)))
        frame["is_open"] = frame["is_open"].map(str)
        count = (end - start).days + 1
        if (len(frame) != count or frame["cal_date"].nunique() != count
                or not frame["cal_date"].map(lambda day: start <= day <= end).all()
                or not frame["is_open"].isin({"0", "1"}).all()):
            raise ValueError("invalid or incomplete SSE calendar range")
    except (TypeError, ValueError) as exc:
        return schema_failure_result(result, exc)
    return replace(result, value=frame)


def to_tushare_index_code(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if "." in normalized:
        code, exchange = normalized.rsplit(".", 1)
        if exchange in {"SH", "SZ", "CSI"} and len(code) == 6 and (
            code.isdigit() or (exchange == "CSI" and code[0] == "H" and code[1:].isdigit())
        ):
            return normalized
        raise ValueError(f"unsupported index symbol: {symbol}")
    if normalized in {"000300", "SH000300"}:
        return "000300.SH"
    if len(normalized) == 6 and normalized.isdigit():
        suffix = "SH" if normalized.startswith("0") else "SZ"
        return f"{normalized}.{suffix}"
    raise ValueError(f"unsupported index symbol: {symbol}")


def _normalize_requested_bars(raw: FrameResult, purpose: str, start: date, end: date) -> FrameResult:
    normalized = raw.value.rename(columns={"trade_date": "date", "vol": "volume"}).copy()
    columns = ("date", "close") if purpose == "index_bars" else ("date", "open", "high", "low", "close", "volume")
    keep = [col for col in columns if col in normalized]
    try:
        normalized["date"] = normalized["date"].map(lambda value: parse_date(str(value)).isoformat())
        for col in keep[1:]:  # The required date column is always first.
            normalized[col] = pd.to_numeric(normalized[col], errors="raise")
            invalid = normalized[col].map(
                lambda value: not math.isfinite(float(value)) or value < 0 or (col != "volume" and value == 0)
            )
            if invalid.any():
                raise ValueError(f"invalid {col} value")
        if normalized["date"].duplicated().any():
            raise ValueError("duplicate observation date")
        if purpose != "index_bars":
            inconsistent = (
                (normalized["low"] > normalized["high"])
                | ~normalized["open"].between(normalized["low"], normalized["high"])
                | ~normalized["close"].between(normalized["low"], normalized["high"])
            )
            if inconsistent.any():
                raise ValueError("inconsistent OHLC values")
    except Exception as exc:
        return schema_failure_result(raw, exc)
    frame = normalized[keep].sort_values("date", ignore_index=True)
    source_as_of = str(frame["date"].max())
    result = replace(raw, value=frame, adjusted="none", volume_unit="unknown" if purpose == "index_bars" else TUSHARE_VOLUME_UNIT,
                     freshness_days=max(0, (end - date.fromisoformat(source_as_of)).days),
                     source_as_of=source_as_of, row_count=len(frame))
    if result.value["date"].min() < start.isoformat() or source_as_of > end.isoformat():
        return replace(result, value=None, status="failed", error_code=SOURCE_STALE,
                       error_message="source observation is outside requested date range")
    return result
