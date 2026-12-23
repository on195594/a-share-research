"""Explicit framework routing and portfolio metadata."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True)
class FrameworkRouting:
    portfolio_label: str
    industry_keywords: tuple[str, ...]
    stop_loss_pct: tuple[Decimal, Decimal] | None
    # Industries that take this framework's stop width only; valuation exits, Tier steps and C/D
    # accumulation stay on A通用 (owner decision 2026-12-05).
    stop_only_keywords: tuple[str, ...] = ()


FRAMEWORK_ROUTING = {
    "A": FrameworkRouting("A通用", (), None),
    "B": FrameworkRouting("B银行", ("银行",), (Decimal("0.88"), Decimal("0.82"))),
    "C": FrameworkRouting(
        "C资源",
        # Tushare stock_basic files metals and steel by product (铝, 黄金, 特种钢); SW level 1 says 有色金属/钢铁.
        ("煤炭", "石油", "天然气", "有色金属", "铜", "铝", "铅锌", "黄金", "小金属", "钢铁", "普钢", "特种钢", "采矿"),
        (Decimal("0.82"), Decimal("0.75")),
        # Chemicals, building materials, paper, livestock feed and chemical drugs are full Tushare labels: a
        # bare 化工 would also catch 化工机械 and 日用化工. 2022-2026 weekly drawdowns put these closer to C than
        # to A (evidence: industry-stop-hits-20261205).
        ("焦炭加工", "钢加工", "矿物制品", "化工原料", "农药化肥", "化纤", "染料涂料", "塑料", "橡胶",
         "水泥", "玻璃", "陶瓷", "其他建材", "造纸", "农业综合", "饲料", "渔业", "化学制药"),
    ),
    "D": FrameworkRouting(
        "D公用",
        # Tushare files toll roads under 路桥 and gas utilities under 供气供热.
        ("水电", "水力发电", "电网", "水务", "燃气", "供气供热", "高速", "路桥", "港口", "铁路", "机场", "公用事业"),
        (Decimal("0.88"), Decimal("0.82")),
    ),
    "E": FrameworkRouting("E消费", ("白酒", "消费", "食品", "零售", "饮料", "乳制品", "啤酒", "红黄酒", "中成药", "家用电器"), None),
    "F": FrameworkRouting(
        "F科技",
        ("互联网", "软件", "科技", "半导体", "游戏", "通信"),
        (Decimal("0.8"), Decimal("0.72")),
        # Electronics, power equipment, innovative pharma and devices, aerospace/defense (Tushare 航空) and
        # equipment makers swing like the original tech labels; 化学制药 swings like C, 中成药 keeps A width. Every caller passes
        # the stock_basic label, so no bare 电子: it would also catch any future label merely containing it.
        ("元器件", "IT设备", "电器仪表", "电气设备", "航空", "生物制药", "医疗保健", "专用机械", "机械基件",
         "机床制造", "汽车配件"),
    ),
}

# (daily_basic column, window in years) of the percentile read by each framework's valuation exit and Tier 2.
# The third item is the valuation exit's sell line: a holding above it is reported for review (F's exit also
# needs revenue growth below 15%).
VALUATION_PERCENTILES: dict[str, tuple[Literal["pe_ttm", "pb", "ps_ttm"], int, int]] = {
    "A通用": ("pe_ttm", 5, 85), "B银行": ("pb", 10, 70), "F科技": ("ps_ttm", 5, 80)}

_UNSUPPORTED_FINANCIAL_KEYWORDS = ("保险", "券商", "证券")
DEFAULT_STOP_LOSS_PCT = (Decimal("0.85"), Decimal("0.8"))
FRAMEWORK_ALIASES = {alias: routing.portfolio_label for code, routing in FRAMEWORK_ROUTING.items()
                     for alias in (code, routing.portfolio_label)}


def is_unsupported_financial_industry(industry: str | None) -> bool:
    return bool(industry and any(keyword in industry for keyword in _UNSUPPORTED_FINANCIAL_KEYWORDS))


def infer_framework(industry: str | None) -> tuple[str, bool]:
    if not industry or "未知" in industry or is_unsupported_financial_industry(industry):
        return "A通用", False
    for routing in FRAMEWORK_ROUTING.values():
        if any(keyword in industry for keyword in routing.industry_keywords + routing.stop_only_keywords):
            return routing.portfolio_label, True
    return "A通用", True


def valuation_framework(framework: str | None, industry: str | None) -> str | None:
    """The framework whose valuation exits, Tier steps and C/D accumulation apply to a holding."""
    label = FRAMEWORK_ALIASES.get(framework or "")
    for routing in FRAMEWORK_ROUTING.values():
        if routing.portfolio_label == label and industry and any(
            keyword in industry for keyword in routing.stop_only_keywords
        ):
            return "A通用"
    return label


def get_stop_loss_pct(framework: str) -> tuple[Decimal, Decimal]:
    for routing in FRAMEWORK_ROUTING.values():
        if routing.portfolio_label == framework and routing.stop_loss_pct is not None:
            return routing.stop_loss_pct
    return DEFAULT_STOP_LOSS_PCT
