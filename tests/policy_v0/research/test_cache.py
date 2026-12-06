"""Framework routing, BSE quote prefix and trading hours tests."""

from datetime import datetime

import pytest

from a_share_research.policy.v0 import domain, market_quotes

# ── 框架推断：confident 标志区分真实判断与数据缺失兜底 ─────────────────────────


@pytest.mark.parametrize("industry", [None, "", "未知", "未知（新浪fallback）"])
def test_infer_framework_unknown_industry_not_confident(industry):
    """industry 缺失/未知时，confident 必须为 False，跟真实判断区分开"""
    framework, confident = domain.infer_framework(industry)
    assert framework == "A通用"
    assert confident is False


@pytest.mark.parametrize("industry", ["半导体", "软件服务", "互联网平台"])
def test_product_and_platform_technology_still_route_to_f(industry):
    framework, confident = domain.infer_framework(industry)
    assert framework == "F科技"
    assert confident is True


def test_bse_920_uses_the_beijing_quote_prefix():
    assert [market_quotes.sina_query_prefix(c) for c in ("920189", "430570", "872925", "600036", "000001", "300750")] == ["bj", "bj", "bj", "sh", "sz", "sz"]


def test_exchange_funds_use_their_exchange_quote_prefix():
    # Verified 2026-12-05: hq.sinajs.cn returns the 515800 line only for sh515800, nothing for sz515800.
    assert [market_quotes.sina_query_prefix(c) for c in ("515800", "588000", "159915")] == ["sh", "sh", "sz"]


def test_is_a_share_trading_hours_boundaries():
    """A股交易时段边界：开盘前/开盘/午休/收盘/收盘后/周末"""

    def thu(h, m):
        return datetime(2026, 7, 2, h, m)  # 2026-07-02 是周四

    assert domain.is_a_share_trading_hours(thu(9, 29)) is False
    assert domain.is_a_share_trading_hours(thu(9, 30)) is True
    assert domain.is_a_share_trading_hours(thu(11, 30)) is True
    assert domain.is_a_share_trading_hours(thu(12, 0)) is False
    assert domain.is_a_share_trading_hours(thu(13, 0)) is True
    assert domain.is_a_share_trading_hours(thu(15, 0)) is True
    assert domain.is_a_share_trading_hours(thu(15, 1)) is False
    assert domain.is_a_share_trading_hours(datetime(2026, 7, 4, 10, 0)) is False  # 周六


@pytest.mark.parametrize(
    "keywords,framework,confident",
    [
        (("保险", "券商"), "A通用", False),
        (("银行",), "B银行", True),
        # Real Tushare stock_basic labels too: 000612 铝, 600961 铅锌, 300139 黄金, 000657 小金属, 603995 特种钢.
        (("煤炭", "煤炭开采", "石油", "天然气", "有色金属", "钢铁", "采矿", "铝", "铅锌", "黄金", "小金属", "普钢", "特种钢"), "C资源", True),
        (("水电", "电网", "水务", "燃气", "高速", "公用事业"), "D公用", True),
        (("白酒", "消费", "食品", "零售", "饮料"), "E消费", True),
        (("互联网", "软件", "科技", "游戏", "通信"), "F科技", True),
        # Tushare stock_basic labels routed by 2022-2026 weekly drawdown depth (industry-stop-hits-20261205).
        (("化工原料", "农药化肥", "化纤", "染料涂料", "塑料", "橡胶", "水泥", "玻璃", "陶瓷", "其他建材", "矿物制品",
          "造纸", "焦炭加工", "钢加工", "农业综合", "饲料", "渔业", "化学制药"), "C资源", True),
        (("供气供热", "路桥", "港口", "铁路", "机场"), "D公用", True),
        (("乳制品", "啤酒", "红黄酒", "中成药", "家用电器"), "E消费", True),
        (("元器件", "IT设备", "电器仪表", "电气设备", "航空", "生物制药", "医疗保健", "专用机械", "机械基件", "机床制造",
          "汽车配件"), "F科技", True),
        # Lookalikes of the routed labels that stay general: chemicals machinery, cosmetics, drug distribution, shipping.
        (("化工机械", "日用化工", "医药商业", "水运", "空运", "公路", "火力发电", "新型电力", "电器连锁",
          "种植业", "汽车整车", "工程机械", "船舶"), "A通用", True),
    ],
)
def test_infer_framework_exhaustive_keyword_coverage(keywords, framework, confident):
    for keyword in keywords:
        assert domain.infer_framework(keyword) == (framework, confident), keyword


def test_infer_framework_zijin_mining_actual_sample_maps_to_c():
    """紫金矿业(601899)经 fetcher 实测返回 industry='铜'，必须路由 C资源。"""
    framework, confident = domain.infer_framework("铜")
    assert framework == "C资源"
    assert confident is True
    assert domain.get_stop_loss_pct("C资源") == (0.82, 0.75)


def test_infer_framework_changjiang_dianli_real_holding_maps_to_d():
    """长江电力(600900)真实持仓的industry字段实际值是'水力发电'，必须能匹配到
    D公用框架——这是2026-06-24发现的真实bug：原D公用关键词只有'水电'，不是
    '水力发电'的连续子串，导致静默落到A通用默认止损系数（应该是12%/18%更紧，
    被静默算成15%/20%），且confident=True看起来像判断对了，实际是错的。"""
    framework, confident = domain.infer_framework("水力发电")
    assert framework == "D公用"
    assert confident is True
    assert domain.get_stop_loss_pct("D公用") == (0.88, 0.82)


@pytest.mark.parametrize(
    "framework,expected",
    [
        ("B银行", (0.88, 0.82)),
        ("C资源", (0.82, 0.75)),
        ("D公用", (0.88, 0.82)),
        ("F科技", (0.80, 0.72)),
        ("A通用", (0.85, 0.80)),
        ("E消费", (0.85, 0.80)),
    ],
)
def test_get_stop_loss_pct_all_six_frameworks(framework, expected):
    """穷举全部6个框架（4个有专属止损系数+2个走默认值），逐一核对
    get_stop_loss_pct()改读显式routing catalog前后输出完全一致。"""
    assert domain.get_stop_loss_pct(framework) == expected


@pytest.mark.parametrize("framework,industry,expected", [
    ("C资源", "化工原料", "A通用"), ("C", "水泥", "A通用"), ("C资源", "化学制药", "A通用"), ("F科技", "电气设备", "A通用"),
    ("C资源", "铜", "C资源"), ("F科技", "软件服务", "F科技"), ("E消费", "乳制品", "E消费"),
    ("D公用", "路桥", "D公用"), ("F科技", None, "F科技"), (None, "化工原料", None),
])
def test_valuation_framework_keeps_stop_only_industries_on_a(framework, industry, expected):
    assert domain.valuation_framework(framework, industry) == expected
