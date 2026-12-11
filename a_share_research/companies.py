"""Public company identities and disclosure deadlines; no market-provider dependencies."""

import re
import threading
from datetime import date, datetime
from zoneinfo import ZoneInfo

from a_share_research.core import stock_codes

SHANGHAI = ZoneInfo("Asia/Shanghai")
_STOCK_LIST_LOCK = threading.Lock()
_STOCK_LIST_CACHE: tuple[str, dict[str, dict]] | None = None


class SourceError(Exception):
    pass


def stock_list() -> dict[str, dict]:
    """Fetch the listed A-share directory once per Shanghai day."""
    global _STOCK_LIST_CACHE
    from a_share_research.core.providers import cninfo_disclosures

    today = datetime.now(SHANGHAI).date().isoformat()
    with _STOCK_LIST_LOCK:
        if _STOCK_LIST_CACHE is not None and _STOCK_LIST_CACHE[0] == today:
            return _STOCK_LIST_CACHE[1]
        fetched = cninfo_disclosures.fetch_stock_list()
        _STOCK_LIST_CACHE = (today, fetched)
        return fetched


def company(code: str) -> dict:
    """cninfo identity for a 6-digit code: {code, zwjc (short name), orgId, ...}."""
    try:
        key = stock_codes.normalize_key(code)
    except ValueError as exc:
        raise SourceError(f"{code} is not a listed A share on cninfo") from exc
    found = stock_list().get(key)
    if not found:
        raise SourceError(f"{code} is not a listed A share on cninfo")
    return found


def resolve(query: str) -> tuple[dict | None, list[dict]]:
    """A 6-digit code or a (partial) short name -> the company, or candidates when ambiguous."""
    stocks = stock_list()
    if query in stocks:
        return stocks[query], []
    matches = [s for s in stocks.values() if query and query in s["zwjc"].replace(" ", "")]
    exact = [s for s in matches if s["zwjc"].replace(" ", "") == query]
    if len(exact) == 1 or len(matches) == 1:
        return (exact or matches)[0], []
    return None, matches[:10]


def due_report(today: date) -> tuple[str, str]:
    """The latest periodic report whose statutory deadline has passed: (period end, name)."""
    return max((f"{year}-{end}", f"{year} 年{name}") for year in (today.year - 1, today.year)
               for end, name, later, deadline in PERIODIC
               if today > date.fromisoformat(f"{year + later}-{deadline}"))


# shortcut: name-only, misses e.g. 中国平安/东方财富; the worker's TuShare comp_type check still catches those.
FINANCIAL_NAME = re.compile(r"银行|证券|保险|人寿|期货|信托")


# Periodic reports: period end, name, deadline year offset, statutory deadline.
PERIODIC = [("03-31", "一季报", 0, "04-30"), ("06-30", "半年报", 0, "08-31"),
            ("09-30", "三季报", 0, "10-31"), ("12-31", "年报", 1, "04-30")]
