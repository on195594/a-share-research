"""Sina real-time quote parsing and batch retrieval."""

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import requests

from a_share_research.core.market_data import ProviderTransportError
from a_share_research.core.providers.http_common import DEFAULT_TIMEOUT, transport_errors

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PriceQuote:
    """一条实时行情及交易所返回的日期、时间。"""

    price: float
    quote_date: str | None
    quote_time: str | None
    source: str | None = None
    suspended: bool | None = None
    limit_down_locked: bool | None = None
    trading_status: str | None = None
    previous_close: float | None = None
    industry_change_pct: float | None = None
    industry_source: str | None = None
    industry_as_of: str | None = None
    conflicted: bool = False

    @property
    def quote_as_of(self) -> str | None:
        if not self.quote_date or not self.quote_time:
            return None
        return f"{self.quote_date}T{self.quote_time}"


def sina_query_prefix(code: str) -> str:
    return (
        "sh"
        if code.startswith(("5", "6"))  # Shanghai stocks and funds
        else ("bj" if code.startswith(("4", "8", "920")) else "sz")
    )


def sina_fields(line: str, codes: set[str]) -> tuple[str, list[str]] | None:
    line = line.strip()
    idx = line.find("hq_str_")
    eq_idx = line.find("=")
    if idx == -1 or eq_idx == -1:
        return None
    code = line[idx + 7 : eq_idx][-6:]
    start = line.find('"') + 1
    end = line.rfind('"')
    if code not in codes or start <= 0 or end <= start:
        return None
    return code, line[start:end].split(",")


def positive_field(fields: list[str], index: int) -> float | None:
    try:
        value = float(fields[index])
    except (IndexError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def parse_sina_quote_line(
    line: str,
    codes: set[str],
) -> tuple[str, float, str | None, str | None, float | None] | None:
    """Parse one Sina quote line into code, price and quote timestamp."""
    parsed = sina_fields(line, codes)
    if parsed is None:
        return None
    code, fields = parsed
    if len(fields) < 4:
        return None
    try:
        price = float(fields[3])
    except ValueError:
        return None
    # Sina reports 0.000 before the first trade of the day (and for halted symbols); that is no quote.
    if not (math.isfinite(price) and price > 0):
        return None
    try:
        previous_close = float(fields[2]) if fields[2] else None
    except ValueError:
        previous_close = None
    if len(fields) >= 32:
        quote_date = fields[30] or None
        quote_time = fields[31] or None
    else:
        quote_date = quote_time = None
    return code, price, quote_date, quote_time, previous_close


SINA_BATCH_SIZE = 800  # symbols per hq.sinajs.cn request


def fetch_sina_lines(codes: list[str], workers: int = 1) -> dict[str, str]:
    """Raw quote lines by code; a failed request leaves its symbols out."""
    def fetch(batch: list[str]) -> dict[str, str]:
        try:
            with transport_errors("Sina quotes"):
                response = requests.get(
                    f"https://hq.sinajs.cn/list={','.join(sina_query_prefix(code) + code for code in batch)}",
                    headers={"Referer": "https://finance.sina.com.cn"},
                    timeout=DEFAULT_TIMEOUT,
                )
                response.raise_for_status()
                response.encoding = "gbk"
        except ProviderTransportError as exc:
            logger.warning("Batch fetch current prices failed for %d symbols: %s", len(batch), exc)
            return {}
        wanted = set(batch)
        return {
            parsed[0]: line
            for line in response.text.split("\n")
            if (parsed := sina_fields(line, wanted)) is not None
        }

    batches = [codes[start : start + SINA_BATCH_SIZE] for start in range(0, len(codes), SINA_BATCH_SIZE)]
    lines: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for found in pool.map(fetch, batches):
            lines.update(found)
    return lines


def fetch_sina_batch_quotes(
    codes: list[str],
) -> dict[str, tuple[float, str | None, str | None, float | None] | None]:
    """Fetch quotes in requests of at most ``SINA_BATCH_SIZE`` symbols; failed symbols map to ``None``."""
    result: dict[str, tuple[float, str | None, str | None, float | None] | None] = {
        code: None for code in codes
    }
    for code, line in fetch_sina_lines(codes).items():
        parsed = parse_sina_quote_line(line, {code})
        if parsed is not None:
            result[code] = parsed[1:]
    return result


def fetch_current_price_quotes(codes: list[str]) -> dict[str, PriceQuote | None]:
    """Fetch a batch of quotes with source timestamps and previous closes."""
    return {
        code: (
            PriceQuote(
                price=raw[0],
                quote_date=raw[1],
                quote_time=raw[2],
                source="sina",
                previous_close=raw[3],
            )
            if raw is not None
            else None
        )
        for code, raw in fetch_sina_batch_quotes(codes).items()
    }
