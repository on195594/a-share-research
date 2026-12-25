"""A-share board by code. Pure; whether an account may trade a board is a risk-policy fact."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, ROUND_HALF_UP

# Boards an account can lack permission for; the main boards (including ChiNext) are not modelled.
RESTRICTABLE = ("STAR", "BSE")
LABELS = {"STAR": "科创板", "BSE": "北交所", "MAIN": "主板/创业板"}


def board(code: str) -> str:
    if code.startswith("688"):
        return "STAR"
    if code.startswith(("4", "8", "920")):
        return "BSE"
    return "MAIN"


# Every order this system writes is whole 100-share lots at or above the board minimum; STAR/BSE would also
# accept odd steps above the minimum, which is deliberately not used so one rule serves sizing, rulings and prompts.
LOT = 100


def exchange_fund(code: str) -> bool:
    """Exchange-traded fund codes: Shanghai 51/56/58 and Shenzhen 159 (no A-share stock uses these)."""
    return code.startswith(("51", "56", "58", "159"))


def minimum(code: str) -> int:
    return 200 if board(code) == "STAR" else LOT


def tick(code: str) -> Decimal:
    return Decimal("0.001") if exchange_fund(code) else Decimal("0.01")


def daily_limits(code: str, close: Decimal) -> tuple[Decimal, Decimal]:
    """Next session's lowest and highest order price, absent an ex-date. ST names are not told apart."""
    if board(code) == "BSE":
        band = Decimal("0.3")
    else:
        band = Decimal("0.2") if code.startswith(("688", "300", "301", "588")) else Decimal("0.1")
    low, high = (((close * (1 + sign * band)) / tick(code)).quantize(Decimal(1), ROUND_HALF_UP) * tick(code)
                 for sign in (-1, 1))
    return low, high


def whole_lots(code: str, shares: int) -> int:
    """Largest whole-lot quantity not above `shares` that meets the board minimum, or 0."""
    rounded = shares // LOT * LOT
    return rounded if rounded >= minimum(code) else 0


def advisable(code: str, untradable: Iterable[str] | None) -> bool:
    """Whether buy/add advice may name `code` under a policy's `untradable_boards` (None/absent = all)."""
    return board(code) not in (untradable or ())
