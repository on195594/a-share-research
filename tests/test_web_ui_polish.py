"""Deterministic checks for P0-P2 web UI/UX polish."""
from decimal import Decimal
from markupsafe import Markup

from a_share_research import template_filters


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


def test_base_template_wraps_meta_refresh_in_noscript(web):
    html = web.templates.get_template("base.html").render(
        refresh=4, refresh_key="running|gather|0|", csrf="", asset_version="test"
    )
    assert '<noscript><meta http-equiv="refresh" content="4"></noscript>' in html
    assert 'data-refresh="4"' in html
