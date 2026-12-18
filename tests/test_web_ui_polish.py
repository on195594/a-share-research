"""Deterministic checks for P0-P2 web UI/UX polish."""
from decimal import Decimal
from bs4 import BeautifulSoup
from markupsafe import Markup

from a_share_research import template_filters
from tests.support.templates import render


def test_analysis_tables_keep_column_alignment_without_inline_styles():
    body = "| 指标 | 方向 | 数值 |\n| :--- | :---: | ---: |\n| 营收 | **增长** | 12 |"
    table = BeautifulSoup(template_filters.analysis_markdown(body), "html.parser").table
    assert not table.select("[style]")
    assert table.strong.text == "增长"
    for row in table.select("tr"):
        assert [cell["data-align"] for cell in row.select("th, td")] == ["left", "center", "right"]


def test_highlight_terms_escapes_html_and_marks_matches():
    rendered = template_filters.highlight_terms("经营<script>现金流</script>改善，现金流充裕", "现金流 改善")
    assert isinstance(rendered, Markup)
    assert "<script>" not in str(rendered)
    assert "&lt;script&gt;" in str(rendered)
    assert '<mark class="hit-mark">现金流</mark>' in str(rendered)
    assert '<mark class="hit-mark">改善</mark>' in str(rendered)


def test_highlight_terms_handles_empty_query():
    rendered = template_filters.highlight_terms("<b>原样转义</b>", "")
    assert str(rendered) == "&lt;b&gt;原样转义&lt;/b&gt;"


def test_highlight_terms_never_splits_html_entities():
    rendered = str(template_filters.highlight_terms("A&B <x> 现金流", "amp lt"))
    assert rendered == "A&amp;B &lt;x&gt; 现金流"
    # A term that is itself markup-significant is matched as text and escaped inside the mark.
    assert str(template_filters.highlight_terms("R&D 投入", "r&d")) == '<mark class="hit-mark">R&amp;D</mark> 投入'


def test_base_template_keeps_meta_refresh_and_applies_theme_before_paint(web):
    html = web.templates.get_template("base.html").render(
        refresh=4, refresh_key="running|gather|0|", csrf="", asset_version="test"
    )
    # The refresh must survive a script that fails to load; app.js cancels it with window.stop().
    assert '<meta http-equiv="refresh" content="4">' in html and "<noscript>" not in html
    assert 'data-refresh="4"' in html
    theme = '<script src="/static/theme.js?v=test"></script>'
    assert theme in html and html.index(theme) < html.index('<script src="/static/app.js?v=test" defer>')


def test_home_separates_missing_monitor_from_unvalued_portfolio():
    gap = '暂无绑定账户的已保存监控评估'
    view = dict(account=None, holdings=[], policy=None, attention=None, gaps=[gap])
    html = render('home.html', view=view)
    assert gap in html and '暂无待处理事项' not in html and '总资产' not in html
    figures = dict(total_assets=None, cash=None, cash_pct=None, stop_risk_pct=None)
    policy = dict(current=True, path='/policy/evaluations/1', as_of='2026-12-07T15:00:00+08:00', figures=figures)
    view.update(policy=policy, gaps=[], attention=dict(urgent=[], review=[], watch=[]))
    html = render('home.html', view=view)
    assert '缺少总资产估值' in html and '现金占比' not in html
    view['attention'].update(urgent=[dict(who='华东医药', text='跌破止损线')], review=[dict(who='新乳业', text='需要复核')],
                             watch=[dict(who='观察公司', text='持续观察')])
    figures.update(total_assets=Decimal('1234567.8'), stock_value=976567.8, stock_pct=79.1, cash=258000, cash_pct=20.9,
                   stop_risk_pct=Decimal('3.25'), stop_risk_limit_pct=18, stop_risk=40123)
    html = render('home.html', view=view)
    assert html.index('总资产') < html.index('跌破止损线') < html.index('需要复核') < html.index('资金决定')
    assert html.index('<details class="watch-list">') < html.index('持续观察') < html.index('</details>')
    assert html.count('评估于') == 1 and html.count('1,234,568<small>元</small>') == 1
    assert '仓位 79.1%' in html and '3.2<small>%</small>' in html and '评估于 2026-12-07 15:00' in html
    figures.update(cash=None, cash_pct=None, stop_risk=None, stop_risk_limit_pct=None)
    legacy = render('home.html', view=view)
    assert '现金余额</dt><dd>未记录' in legacy and '现金占比' not in legacy and '上限' not in legacy


def test_medium_width_layout_and_signed_excess_on_portfolio_subpages():
    nav_html = render(
        "nav.html",
        error=None,
        start="",
        end="",
        scores={"rows": []},
        view={
            "as_of": "2026-12-07",
            "benchmark": "中证800",
            "basis": "按单位净值计",
            "gaps": [],
            "days": [{"date": "2026-12-07", "total_assets": "100000.00", "flow": "0", "nav": "1.0500", "benchmark": "5000.00"}],
            "periods": [
                {"label": "开户以来", "start": "2026-01-01", "end": "2026-12-07",
                 "account_return": Decimal("0.05"), "benchmark_return": Decimal("0.02"), "excess_percentage_points": Decimal("3.00")},
                {"label": "近3月", "start": "2026-09-07", "end": "2026-12-07",
                 "account_return": Decimal("0.03"), "benchmark_return": Decimal("0.01"), "excess_percentage_points": Decimal("2.00")},
                {"label": "近1月", "start": "2026-11-07", "end": "2026-12-07",
                 "account_return": Decimal("-0.01"), "benchmark_return": Decimal("0.01"), "excess_percentage_points": Decimal("-2.00")},
            ],
        },
    )
    assert '<body class="page-medium">' in nav_html
    assert '<td class="num pos">+2.00</td>' in nav_html
    assert '<td class="num flag">-2.00</td>' in nav_html
