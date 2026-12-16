"""Sina real-time quote parsing and batch retrieval."""

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from a_share_research.core.market_data import ProviderTransportError
from a_share_research.core.providers.http_common import (
    DEFAULT_TIMEOUT,
    check_status,
    make_client,
    request_with_retry,
    transport_errors,
)

logger = logging.getLogger(__name__)
_CLIENT = make_client(headers={"Referer": "https://finance.sina.com.cn"}, timeout=DEFAULT_TIMEOUT)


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
    if code.startswith(("5", "6")):  # Shanghai stocks and funds
        return "sh"
    return "bj" if code.startswith(("4", "8", "920")) else "sz"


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


def sina_suspended(fields: list[str]) -> bool | None:
    # Field 32, verified against suspend_d: a Shanghai halt can quote a positive previous close.
    return {"00": False, "03": True}.get(fields[32]) if len(fields) > 32 else None


def quote_from_fields(fields: list[str], *, halted_today: bool = False) -> PriceQuote | None:
    suspended = True if halted_today else sina_suspended(fields)
    previous = positive_field(fields, 2)
    price = positive_field(fields, 3)
    if price is None:
        # A Shenzhen halt can quote zero. A pre-open zero is not a trade or a halt.
        if not suspended or previous is None:
            return None
        price = previous
    day, clock = fields[30:32] if len(fields) >= 32 else (None, None)
    return PriceQuote(price, day or None, clock or None, source="sina", previous_close=previous,
                      suspended=suspended, trading_status=None if suspended is None else
                      ("suspended" if suspended else "trading"))


SINA_BATCH_SIZE = 800  # symbols per hq.sinajs.cn request


def fetch_sina_lines(codes: list[str], workers: int = 1) -> dict[str, str]:
    """Raw quote lines by code; a failed request leaves its symbols out."""
    def fetch(batch: list[str]) -> dict[str, str]:
        try:
            with transport_errors("Sina quotes"):
                response = request_with_retry(
                    _CLIENT,
                    "GET",
                    f"https://hq.sinajs.cn/list={','.join(sina_query_prefix(code) + code for code in batch)}",
                    timeout=DEFAULT_TIMEOUT,
                    max_attempts=2,
                )
                check_status(response)
                text = response.content.decode("gbk", errors="replace")
        except ProviderTransportError as exc:
            logger.warning("Batch fetch current prices failed for %d symbols: %s", len(batch), exc)
            return {}
        wanted = set(batch)
        return {parsed[0]: line for line in text.split("\n") if (parsed := sina_fields(line, wanted)) is not None}

    batches = [codes[start : start + SINA_BATCH_SIZE] for start in range(0, len(codes), SINA_BATCH_SIZE)]
    lines: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for found in pool.map(fetch, batches):
            lines.update(found)
    return lines


def fetch_current_price_quotes(codes: list[str]) -> dict[str, PriceQuote | None]:
    """Keep the status and timestamp with the price, including for industry and capital consumers."""
    result: dict[str, PriceQuote | None] = dict.fromkeys(codes)
    for code, line in fetch_sina_lines(codes).items():
        parsed = sina_fields(line, {code})
        if parsed is not None:
            result[code] = quote_from_fields(parsed[1])
    return result
