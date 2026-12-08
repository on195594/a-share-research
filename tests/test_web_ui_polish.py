"""Deterministic checks for P0-P2 web UI/UX polish."""
from decimal import Decimal
from markupsafe import Markup

from a_share_research import template_filters
from tests.support.templates import render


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


def test_filter_candidates_filters_and_sorts_deterministically(web):
    rows = [
        {"code": "600519", "held": True, "distance": Decimal("0.05")},
        {"code": "000333", "held": False, "distance": Decimal("-0.04")},
        {"code": "002050", "held": False, "distance": Decimal("0.02")},
        {"code": "601899", "held": False, "distance": None},
    ]
    unheld = web._filter_candidates(rows, "unheld", "default")
    assert [r["code"] for r in unheld] == ["000333", "002050", "601899"]

    below = web._filter_candidates(rows, "below", "default")
    assert [r["code"] for r in below] == ["000333"]

    sorted_rows = web._filter_candidates(rows, "all", "distance")
    assert [r["code"] for r in sorted_rows] == ["000333", "002050", "600519", "601899"]


def test_base_template_keeps_meta_refresh_and_applies_theme_before_paint(web):
    html = web.templates.get_template("base.html").render(
        refresh=4, refresh_key="running|gather|0|", csrf="", asset_version="test"
    )
    # The refresh must survive a script that fails to load; app.js cancels it with window.stop().
    assert '<meta http-equiv="refresh" content="4">' in html and "<noscript>" not in html
    assert 'data-refresh="4"' in html
    theme = '<script src="/static/theme.js?v=test"></script>'
    assert theme in html and html.index(theme) < html.index('<script src="/static/app.js?v=test" defer>')


def test_home_rail_skips_figures_the_evaluation_could_not_value():
    alerts = {'urgent': [], 'review': [], 'watch': [], 'path': '/policy/evaluations/1', 'as_of': '2026-12-07T15:00:00+08:00',
              'figures': {'total_assets': None, 'cash': None, 'cash_pct': None, 'stop_risk_pct': None}}
    base = dict(pending=[], pending_more=False, companies=[], active=[], batch=None)
    assert 'rail-portfolio-title' not in render('home.html', alerts=alerts, **base)
    alerts['figures'] |= {'total_assets': Decimal('1234567.8'), 'stop_risk_pct': Decimal('3.25')}
    html = render('home.html', alerts=alerts, **base)
    assert '1,234,568<small>元</small>' in html and '3.2<small>%</small>' in html and '评估于 2026-12-07 15:00' in html


def test_stylesheet_preserves_full_card_thesis_touch_targets_and_control_contrast():
    from pathlib import Path
    import re
    css = Path(__file__).resolve().parents[1].joinpath("a_share_research/static/app.css").read_text()
    # Home summary cards must never line-clamp .card-thesis (full sentence stays visible; .card-keys aligns bottom).
    assert ".cards .card-thesis" not in css
    assert ".cards .card-keys { margin-top: auto; }" in css
    # Interactive controls (.cite-toggle, .btn-compact, .filter-group) must meet the >=44px touch target floor.
    for selector in (r"\.cite-toggle\s*\{[^}]*\}", r"\.btn-compact\s*\{[^}]*\}", r"\.filter-group a,\s*\.filter-group button\s*\{[^}]*\}"):
        block = re.search(selector, css)
        assert block and "min-height: 44px;" in block.group(0), selector
    # Non-text control borders/pips meet >=3:1 contrast on both light (#F4F6F8) and dark (#0E141B / #151F2B) surfaces.
    assert "--control: #7E8E9F;" in css and "--control: #607791;" in css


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
