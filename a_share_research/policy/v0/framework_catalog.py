"""Explicit framework routing and portfolio metadata."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FrameworkRouting:
    key: str
    portfolio_label: str
    industry_keywords: tuple[str, ...]
    stop_loss_pct: tuple[float, float] | None
    # Industries that take this framework's stop width only; valuation exits, Tier steps and C/D
    # accumulation stay on A通用 (owner decision 2026-12-05).
    stop_only_keywords: tuple[str, ...] = ()


FRAMEWORK_ROUTING = {
    "A": FrameworkRouting("A", "A通用", (), None),
    "B": FrameworkRouting("B", "B银行", ("银行",), (0.88, 0.82)),
    "C": FrameworkRouting(
        "C",
        "C资源",
        # Tushare stock_basic files metals and steel by product (铝, 黄金, 特种钢); SW level 1 says 有色金属/钢铁.
        ("煤炭", "石油", "天然气", "有色金属", "铜", "铝", "铅锌", "黄金", "小金属", "钢铁", "普钢", "特种钢", "采矿"),
        (0.82, 0.75),
        # Chemicals, building materials, paper, livestock feed and chemical drugs are full Tushare labels: a
        # bare 化工 would also catch 化工机械 and 日用化工. 2022-2026 weekly drawdowns put these closer to C than
        # to A (evidence: industry-stop-hits-20261205).
        ("焦炭加工", "钢加工", "矿物制品", "化工原料", "农药化肥", "化纤", "染料涂料", "塑料", "橡胶",
         "水泥", "玻璃", "陶瓷", "其他建材", "造纸", "农业综合", "饲料", "渔业", "化学制药"),
    ),
    "D": FrameworkRouting(
        "D",
        "D公用",
        # Tushare files toll roads under 路桥 and gas utilities under 供气供热.
        ("水电", "水力发电", "电网", "水务", "燃气", "供气供热", "高速", "路桥", "港口", "铁路", "机场", "公用事业"),
        (0.88, 0.82),
    ),
    "E": FrameworkRouting("E", "E消费", ("白酒", "消费", "食品", "零售", "饮料", "乳制品", "啤酒", "红黄酒", "中成药", "家用电器"), None),
    "F": FrameworkRouting(
        "F",
        "F科技",
        ("互联网", "软件", "科技", "半导体", "游戏", "通信"),
        (0.80, 0.72),
        # Electronics, power equipment, innovative pharma and devices, aerospace/defense (Tushare 航空) and
        # equipment makers swing like the original tech labels; 化学制药 swings like C, 中成药 keeps A width. Every caller passes
        # the stock_basic label, so no bare 电子: it would also catch any future label merely containing it.
        ("元器件", "IT设备", "电器仪表", "电气设备", "航空", "生物制药", "医疗保健", "专用机械", "机械基件",
         "机床制造", "汽车配件"),
    ),
}
