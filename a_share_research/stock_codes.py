"""Parse stock codes and normalize company and TuShare identifiers."""

import re

from a_share_research.core import boards

KEY_PATTERN = r"^[0-9]{6}$"
CODE_RE = re.compile(r"^([0-9]{6})(?:\.(SH|SZ|BJ))?$")
KEY_RE = re.compile(KEY_PATTERN)
_INVALID_CODE = "股票代码必须为6位数字或带.SH/.SZ/.BJ后缀"


def parse_code(code: str) -> tuple[str, str | None]:
    """Return the six-digit key and optional explicit exchange suffix."""
    if not isinstance(code, str) or not code:
        raise ValueError(_INVALID_CODE)
    match = CODE_RE.fullmatch(code.strip())
    if match is None:
        raise ValueError(_INVALID_CODE)
    return match.group(1), match.group(2)


def normalize_key(code: str) -> str:
    """Return the six-digit company key."""
    return parse_code(code)[0]


def infer_ts_code(code: str) -> str:
    """Preserve an explicit suffix or infer one using the TuShare exchange rules."""
    key, suffix = parse_code(code)
    if suffix is not None:
        return f"{key}.{suffix}"
    return to_tushare_stock_code(key)


def to_tushare_security_code(code: str) -> str:
    """A stock's code, or an exchange-traded fund's: Shanghai 5xxxxx, Shenzhen 159xxx."""
    key = code.strip().upper()
    if len(key) == 6 and key.isdigit() and boards.exchange_fund(key):
        return f"{key}.SH" if key.startswith("5") else f"{key}.SZ"
    return to_tushare_stock_code(code)


def to_tushare_stock_code(code: str) -> str:
    normalized = code.strip().upper()
    if normalized.endswith((".SH", ".SZ", ".BJ")):
        return normalized
    if len(normalized) != 6 or not normalized.isdigit():
        raise ValueError(f"unsupported stock code: {code}")
    if normalized.startswith("6"):
        return f"{normalized}.SH"
    if normalized.startswith(("0", "3")):
        return f"{normalized}.SZ"
    if normalized.startswith(("4", "8", "92")):
        return f"{normalized}.BJ"
    raise ValueError(f"unsupported stock code: {code}")
