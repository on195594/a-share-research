"""Batch C storage, sequencing and accounting using captured screening/report/market rows."""
import json
from pathlib import Path

import pytest

from a_share_research import batches, charts, screening
from support.templates import ENV

DATA = Path(__file__).parent / "data"
PRICES = json.loads((DATA / 'screen-prices.json').read_text())
MARKET = json.loads((DATA / 'screen-entry-market.json').read_text())
V13_RULE = batches.NEW_RULE | {'version': 'screen-v1.3'}
V12_RULE = batches.NEW_RULE | {'version': 'screen-v1.2',
                              'small': batches.NEW_RULE['small'] | {'mechanical_per_industry': 2}}


@pytest.mark.parametrize('rule', [V12_RULE, V13_RULE], ids=['v12', 'v13'])
def test_small_simulation_shares_entry_prices_fees_and_cash_accounting(rule):
    codes = list(PRICES['entry']['prices'])
    batch = {'rule': rule, 'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'q20': [{'code': c} for c in codes[:2]], 'q5': codes[:2], 'l5': {'codes': codes[:2]},
             'sq3': codes[2:3], 'sl3': {'codes': codes[2:3]}}
    assert screening.entry_codes(batch) == codes[:3]
    result = batches.returns(batch)['values']
    expected = batches.group_return(PRICES['entry'], PRICES['mark'], codes[2:3], 3, batches.RULE['cost'])
    assert result['SQ3'] == result['SL3'] == expected
    empty = batches.returns(batch | {'sq3': [], 'sl3': {'codes': []}})['values']
    assert empty['SQ3'] == empty['SL3'] == pytest.approx(-batches.RULE['cost'])
    legacy = batches.returns(batch | {'rule': batches.RULE})['values']
    assert 'SQ3' not in legacy and 'SL3' not in legacy
    assert all(result[g] == legacy[g] for g in ('Q20', 'Q5', 'L5'))


@pytest.mark.parametrize('version', ['screen-v1.4', 'screen-v1.5'])
def test_all_s10_members_enter_and_score_even_outside_sq3(version):
    # Pool membership is an inline batch fixture; every simulated price is from the captured session.
    codes = list(PRICES['entry']['prices'])
    rows = [{'code': code} for code in codes]
    batch = {'rule': batches.NEW_RULE | {'version': version}, 'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'q20': rows[:1], 'q5': codes[:1], 's10': rows[1:], 'sq3': codes[1:2]}
    assert screening.entry_codes(batch) == codes
    values = batches.returns(batch)['values']
    assert values['S10'] == batches.group_return(PRICES['entry'], PRICES['mark'], codes[1:], len(codes) - 1, 0.002)
    assert values['SQ3'] == batches.group_return(PRICES['entry'], PRICES['mark'], codes[1:2], 3, 0.002)


@pytest.mark.parametrize('seats', [3, 5])
def test_empty_group_with_seats_is_cash(seats):
    assert batches.group_return(PRICES['entry'], PRICES['mark'], [], seats, batches.RULE['cost']) == pytest.approx(-0.002)
    assert batches.group_return(PRICES['entry'], PRICES['mark'], [], seats, 0) == 0
    assert batches.group_return(PRICES['entry'], PRICES['mark'], [], 0, batches.RULE['cost']) is None


@pytest.mark.parametrize('rule', [batches.RULE, V12_RULE, V13_RULE], ids=['v11', 'v12', 'v13'])
@pytest.mark.parametrize('status', batches.ENTERED)
def test_cash_returns_render_while_missing_marks_and_zero_seats_stay_uncomputed(rule, status):
    batch = {'id': 1, 'status': status, 'created_at': '2026-09-18', 'rule': rule,
             'entry': PRICES['entry'], 'marks': {'latest': PRICES['mark']},
             'q20': [], 'q5': [], 'l5': {'codes': []}, 'sq3': [], 'sl3': {'codes': []}}
    results = batches.returns(batch)
    groups = ['L5', 'Q5'] + (['SQ3', 'SL3'] if 'small' in rule else [])
    assert all(results['values'][g] == pytest.approx(-rule['cost']) for g in groups)
    assert results['values']['Q20'] is None
    performance = charts.batch_returns(batch, results, {})
    assert performance['groups']['rows'][0]['text'] == '-0.20%'
    assert performance['groups']['rows'][2]['text'] == '—'
    assert '未计算' in performance['groups']['rows'][2]['tip']
    # Both legacy and dual-pool pages consume the same saved horizon result and pct macro.
    batch['marks']['horizons'] = {'6m': results}
    template = 'batch_v12.html' if 'small' in rule else 'batch.html'
    html = ENV.get_template(template).render(batch=batch, results=results, performance=performance,
                                             pools=[], names={}, frozen_by={})
    if status == 'closed':
        assert '模拟结束：全部期限收益已记录。' in html
        assert '约 30 分钟后自动重试' not in html
    assert '<td class="num">-0.20%</td>' in html
    assert '<td class="num">—</td>' in html
    for missing in ({'entry': None}, {'marks': {}}, {'marks': {'latest': None}}):
        assert batches.returns(batch | missing) is None
        assert charts.batch_returns(batch | missing, None, {}) is None


def test_csi1000_mapping_and_shared_total_return_entry_derivation():
    assert screening.PRICE_INDEX['H00852.CSI'] == '000852.SH'
    assert 'H00852.CSI' in batches.NEW_RULE['benchmarks']
    assert 'H00852.CSI' not in batches.RULE['benchmarks']
    # The same entry arithmetic is validated on captured CSI800/300 rows. No CSI1000
    # response is available offline; do not relabel another index's prices as CSI1000.
    for code in batches.RULE['benchmarks']:
        total = MARKET['index_daily'][code][0]
        price = MARKET['index_daily'][screening.PRICE_INDEX[code]][0]
        assert screening.benchmark_entry_point(total['pre_close'], price['open'], price['pre_close']) == (
            total['pre_close'] * price['open'] / price['pre_close'])


# --- Batch Small Pool Reading Tests ---

def _render_two_pools(small_rows):
    captured = json.loads((DATA / 'batch-candidate-matrix.json').read_text())
    batch = {'id': 1, 'status': 'tracking', 'entry': PRICES['entry'], 'created_at': '2026-12-01', 'as_of': '20261023',
             'rule': {'version': 'screen-v1.2', 'picks': 5, 'picks_per_industry': 2},
             'q20': captured['rows'], 'q5': captured['q5'], 'l5': None, 'universe': None,
             'selection': {'draft': {'picks': []}}, 's10': small_rows, 'coverage': {}}
    small = dict(batch, q20=small_rows, q5=[], selection={'draft': {'picks': []}},
                 rule=dict(batch['rule'], picks=3, picks_per_industry=1))
    pools = []
    for item, prefix, label in [(batch, '', '大市值组'), (small, 'small-', '小市值组')]:
        pools.append({'batch': item, 'prefix': prefix, 'label': label,
                      'description': '', 'mechanical_label': '机械前三' if prefix else '机械前五',
                      'mechanical_short': '前三' if prefix else '前五',
                      'draft': {}, 'overview': charts.batch_overview(item),
                      'sparks': {}, 'market_strip': None})
    return ENV.get_template('batch_v12.html').render(
        batch=batch, pools=pools, names={r['code']: r['name'] for r in captured['rows']},
        results=None, performance=None, csrf='', frozen_by={})


def test_failed_task_remains_linked_without_report():
    captured = json.loads((DATA / 'batch-candidate-matrix.json').read_text())
    row = dict(captured['rows'][0], research_status='failed', report_id=None, verdict=None,
               run_id=987, research_error='失败状态变体')
    html = _render_two_pools([row])
    small_matrix = html.split('id="small-candidates"', 1)[1].split('</table>', 1)[0]
    assert 'href="/runs/987"' in small_matrix
