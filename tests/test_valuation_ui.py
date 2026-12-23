"""Render A1 from the captured report table and computed results; no model or provider calls."""
from copy import deepcopy

from a_share_research import valuation
from support.templates import render
from support.valuation import BODY, RECORD, ROWS, assumptions


def page(body, *, passed=True):
    return render('report.html', report=RECORD | {'passed': passed}, body=body,
                  rows={r['id']: r for r in body['table']}, fin=[], market=[],
                  comparison={'old': None}, retry={'label': '重试原研究问题', 'note': ''})


def calculated():
    body = deepcopy(BODY)
    body['valuation'] = assumptions()
    body['valuation_calc'] = valuation.compute(
        body['valuation'], body['table'], body['market_date'],
        consensus=valuation.consensus(ROWS, [2026, 2027, 2028], body['market_date']))
    return body


def test_scenario_report_renders_computed_rates():
    body = calculated()
    html = page(body)
    calc = body['valuation_calc']
    for name, scenario in calc['scenarios'].items():
        assert name in html and f'{scenario["annual_return"] * 100:.2f}%' in html
    assert f'{calc["implied"]["profit"]:.2f} 亿元' in html
    assert '所采集卖方预测，不作测算输入' in html


def test_old_and_unreviewed_reports_do_not_show_scenario_results():
    assert 'id="valuation"' not in page(BODY)
    body = calculated()
    body['facts'] = {}
    html = page(body, passed=False)
    assert 'id="valuation"' not in html and 'href="#valuation"' not in html


def test_v2_shadow_and_research_stance_render_with_program_price():
    from a_share_research import research
    body = calculated()
    calc = body['valuation_calc']
    body['stance'] = {'action': '等价格', 'text': '期望回报尚未达到门槛。',
                      'cites': [{'ref': 'T.op_cash', 'period': '2026-06-30'}]}
    body['stance_calc'] = research.stance_calc(body['stance'], calc, body['market_date'])
    html = page(body)
    assert '等价格' in html
    assert f'{calc["v2"]["support_below"]:.2f}' in html
    assert body['stance_calc']['valid_until'] in html
    old = calculated()
    old['valuation_calc'].pop('v2')
    assert '研究立场' not in page(old)


def test_page_renders_without_500_on_adversarial_stance_data():
    body = calculated()
    # Injected dirty values that previously triggered 500 or display bugs
    for close, hurdle in [(0, 0), (0, -3.2), (-1, 0), (29.25, -5.0)]:
        body["stance"] = {"action": "等价格", "text": "等价格", "cites": []}
        body["stance_calc"] = {"action": "等价格", "price": hurdle, "valid_until": "2027-01-01"}
        body["valuation_calc"]["close"] = close
        body["valuation_calc"]["v2"]["support_below"] = hurdle
        html = page(body)
        assert "研究立场：<strong>等价格</strong>" in html
        # Should never render price comparison snapshot when prices are zero or negative
        assert "stance-snapshot" not in html
