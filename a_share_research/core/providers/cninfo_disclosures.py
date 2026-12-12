"""CNINFO stock directory, announcement search and official PDF downloads."""

from __future__ import annotations

import time
from typing import Any

import httpx

from a_share_research.core.market_data import ProviderTransportError
from a_share_research.core.providers.http_common import (
    RETRY_BACKOFFS,
    RETRY_STATUS_CODES,
    check_status,
    make_client,
    request_with_retry,
    transport_errors,
)

CNINFO = "https://www.cninfo.com.cn/new"
PDF_BASE = "https://static.cninfo.com.cn/"
MAX_PDF_BYTES = 64 * 1024 * 1024

# The announcement search is an idempotent POST, so it can be retried like the GETs.
_CLIENT = make_client(
    headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.cninfo.com.cn/"},
    timeout=30.0,
)


def fetch_stock_list() -> dict[str, dict]:
    with transport_errors("巨潮公司目录"):
        response = request_with_retry(_CLIENT, "GET", f"{CNINFO}/data/szse_stock.json", timeout=30.0)
        check_status(response)
        try:
            data = response.json()
        except ValueError:
            raise ProviderTransportError("巨潮公司目录返回格式异常") from None
    rows = data.get("stockList") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ProviderTransportError("巨潮公司目录返回格式异常")
    stocks = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ProviderTransportError("巨潮公司目录返回格式异常")
        if row.get("category") == "A股":
            if not isinstance(row.get("code"), str) or not row["code"]:
                raise ProviderTransportError("巨潮公司目录缺少股票代码")
            stocks[row["code"]] = row
    return stocks


def query_announcements(
    *, since: str, until: str, stock: str, query: str, category: str,
    page_size: int, max_pages: int, session: Any | None = None,
) -> tuple[list[dict], bool]:
    """Fetch the bounded CNINFO result set and report whether more pages exist."""
    http = _CLIENT if session is None else session
    rows: list[dict] = []
    has_more = False
    for page in range(1, max_pages + 1):
        with transport_errors("巨潮公告目录"):
            response = request_with_retry(
                http,
                "POST",
                f"{CNINFO}/hisAnnouncement/query",
                timeout=30.0,
                data={
                    "stock": stock, "tabName": "fulltext", "pageSize": str(page_size), "pageNum": str(page),
                    "column": "", "plate": "", "searchkey": query, "secid": "", "category": category,
                    "seDate": f"{since}~{until}", "sortName": "", "sortType": "", "isHLtitle": "false",
                },
            )
            check_status(response)
            data = response.json()
        if not isinstance(data, dict) or "announcements" not in data:
            raise ValueError("巨潮公告目录返回格式异常")
        items = data["announcements"]
        # CNINFO returns null for a search with no results.
        if items is not None:
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise ValueError("巨潮公告目录返回格式异常")
            rows.extend(items)
        has_more = bool(data.get("hasMore"))
        if not has_more:
            break
    return rows, has_more


def download_pdf(url: str, *, max_bytes: int = MAX_PDF_BYTES) -> bytes:
    """Read at most max_bytes of PDF content from the official attachment host."""
    if not url.startswith(PDF_BASE):
        raise ValueError("巨潮公告附件地址无效")
    if max_bytes <= 0:
        raise ValueError("PDF 下载字节上限须为正数")
    too_large = f"巨潮公告附件超过 {max_bytes} 字节上限"
    timeout = httpx.Timeout(120.0, connect=10.0)
    with transport_errors("巨潮公告附件"):
        for attempt in range(3):
            payload = bytearray()
            retry = False
            try:
                with _CLIENT.stream("GET", url, timeout=timeout) as response:
                    if 300 <= response.status_code < 400:
                        raise ProviderTransportError(f"巨潮公告附件返回重定向 HTTP {response.status_code}")
                    if response.status_code in RETRY_STATUS_CODES and attempt < 2:
                        retry = True
                    else:
                        check_status(response)
                        try:
                            length = int(response.headers.get("Content-Length", "0"))
                        except ValueError:
                            length = 0  # The stream itself is bounded even when this hint is unusable.
                        if length > max_bytes:
                            raise ValueError(too_large)
                        for chunk in response.iter_bytes(chunk_size=64 * 1024):
                            if len(payload) + len(chunk) > max_bytes:
                                raise ValueError(too_large)
                            payload.extend(chunk)
                if not retry:
                    break
            except httpx.TransportError:
                if attempt >= 2:
                    raise
            # Backoff before retrying transient 5xx or transport errors.
            time.sleep(RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)])
    if not payload.startswith(b"%PDF"):
        raise ValueError("巨潮公告附件不是 PDF")
    return bytes(payload)
