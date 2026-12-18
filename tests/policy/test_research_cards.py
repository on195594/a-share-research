"""Research cards, cautions, opportunity digest, stance triggers, and opportunity cost tests."""
from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path

import pytest

from a_share_research.core.trading_costs import COMMISSION_RATE, STAMP_TAX_RATE
from a_share_research.policy import research_cards
from a_share_research.policy.models import MonitorSnapshot
from policy.helpers import snapshot, stock, validate_research

FIXTURES = Path(__file__).resolve().parent / 'fixtures/monitor'
CARDS_FIXTURE = FIXTURES / 'research-cards.json'
CAUTIONS_CAPTURED = json.loads((FIXTURES / 'research-cautions-20261105.json').read_text())
STANCE_FIXTURE = FIXTURES / 'research-card-stance.json'
OPPORTUNITY_FIXTURE = FIXTURES / 'opportunity-cards-20261102.json'
REFERENCE_FIXTURE = FIXTURES / 'reference-evidence-cards.json'

UNCHANGED = (
    'data_status', 'valuation_status', 'action_status', 'data_gaps',
    'stop_reason', 'requires_user_confirmation', 'account', 'holdings',
)
DIGEST_HOLDINGS = ['600900', '000963', '002050', '603606']
ASSUMPTION = '按冻结累计分红尚未支付测算，未核对实际剩余现金流；不代表已核实的换仓回报差。'


# --- Core research card projection & opportunity cost threshold ---


@pytest.fixture
def cards():
    response = json.loads(CARDS_FIXTURE.read_text())['response']
    for item in response['cards']:
        if value := item['current']['valuation']:
            value['neutral_return_without_dividends'] = value['annual_returns']['中性']
    return response


def card_by_code(cards, code):
    return next(item for item in cards['cards'] if item['code'] == code)


@pytest.fixture
def run_snapshot(cards):
    close = card_by_code(cards, '600900')['current']['last_close']
    holding = stock('600900', price=close)

    def run(*, with_research=True):
        research = {'status': 'ok', **cards} if with_research else {'status': 'not_configured'}
        return snapshot([holding], research=research).model_dump()

    return run


def prompts_of(payload, kind):
    return [item for item in payload['review_prompts'] if item['kind'] == kind]


def assert_gate_unchanged(baseline, actual, *, thesis_review=False):
    for field in UNCHANGED:
        if thesis_review and field in {'action_status', 'stop_reason'}:
            continue
        assert actual[field] == baseline[field], field
    if thesis_review:
        assert actual['stop_reason'] is None and actual['manifest']['stop_reason'] is None
        assert actual['action_status'] in {'review_candidate', 'trade_candidate'}
        return
    assert actual['manifest']['stop_reason'] == baseline['manifest']['stop_reason']
    assert actual['review_status'] == baseline['review_status']
    assert actual['escalations'] == baseline['escalations']


def test_real_cards_one_call_projection_and_prompts_do_not_enter_escalations(run_snapshot, cards):
    assert STAMP_TAX_RATE == 0.0005 and COMMISSION_RATE == 0.00025
    baseline = run_snapshot(with_research=False)
    actual = run_snapshot()
    assert actual['stop_reason'] == 'clean_fast_gate'
    assert_gate_unchanged(baseline, actual)
    assert actual['escalations'] == []
    stretched = prompts_of(actual, 'valuation_stretched')
    assert len(stretched) == 1 and '29.74' in stretched[0]['detail']
    row = actual['research']['holdings'][0]
    assert row['card'] == card_by_code(cards, '600900')
    assert row['neutral_return'] == row['card']['current']['valuation']['annual_returns']['中性']
    assert row['conservative_return'] < 0
    opportunity = prompts_of(actual, 'opportunity_cost')
    assert len(opportunity) == 1
    evidence = opportunity[0]['evidence']['comparisons'][0]
    assert evidence['candidate']['code'] == '600309'
    assert evidence['holding']['report_id'] == 3 and evidence['candidate']['report_id'] == 10
    assert evidence['holding']['close_date'] == evidence['candidate']['close_date'] == '2026-10-30'
    horizon = card_by_code(cards, '600309')['current']['valuation']['horizon']
    assert evidence['annual_switch_cost'] == pytest.approx(0.001 / horizon)


def test_pending_card_escalates_only_review_and_keeps_returns(run_snapshot, cards):
    baseline = run_snapshot(with_research=False)
    holding = card_by_code(cards, '600900')
    holding.update(
        status='待复核',
        pending_events=[
            {'title': '测试待复核公告', 'kind': 'major_risk'},
            {'title': '测试定期报告', 'kind': 'periodic', 'review': {'state': 'research_failed', 'label': '研究失败，可重试'}},
        ],
    )
    holding['current']['note'] = '待复核，区间暂停解读'
    actual = run_snapshot()
    assert_gate_unchanged(baseline, actual, thesis_review=True)
    assert actual['review_status'] == 'review_required' and actual['review_prompts'] == []
    escalation, = actual['escalations']
    assert escalation['reason_code'] == 'research_thesis_review' and escalation['candidate'] == 'review'
    assert '测试待复核公告（major_risk）' in escalation['events']
    assert '测试定期报告（periodic；研究失败，可重试）' in escalation['events']
    row = actual['research']['holdings'][0]
    assert row['zone'] == '测算透支区' and row['neutral_return'] is not None
    assert row['note'] == holding['current']['note']


@pytest.mark.parametrize('candidate_return,expected', [
    (0.0505, True), (0.0495, False), (0.05025, False), (0.045, False),
])
def test_net_opportunity_threshold(run_snapshot, cards, candidate_return, expected):
    held, candidate = card_by_code(cards, '600900'), card_by_code(cards, '600309')
    cards['cards'][:] = [held, candidate]
    held['current']['valuation']['annual_returns']['中性'] = 0.02
    candidate['current']['valuation']['annual_returns']['中性'] = candidate_return
    held['current']['valuation']['neutral_return_without_dividends'] = 0.02
    candidate['current']['valuation']['neutral_return_without_dividends'] = candidate_return
    candidate['current']['valuation']['horizon'] = 2
    payload = run_snapshot()
    assert bool(prompts_of(payload, 'opportunity_cost')) is expected


@pytest.mark.parametrize('change', [
    'verdict', 'pending', 'null_return', 'null_valuation', 'no_horizon', 'zero_horizon', 'negative_horizon', 'missing_date',
])
def test_ineligible_candidate_never_prompts(run_snapshot, cards, change):
    held, candidate = card_by_code(cards, '600900'), card_by_code(cards, '600309')
    cards['cards'][:] = [held, candidate]
    val = candidate['current']['valuation']
    if change == 'verdict':
        candidate['verdict'] = '需要谨慎'
    elif change == 'pending':
        candidate['status'] = '待复核'
    elif change == 'null_return':
        val['annual_returns']['中性'] = None
    elif change == 'null_valuation':
        candidate['current']['valuation'] = None
    elif change == 'missing_date':
        candidate['current']['last_close_date'] = None
    else:
        val['horizon'] = {'no_horizon': None, 'zero_horizon': 0, 'negative_horizon': -1}[change]
    payload = run_snapshot()
    assert payload['research']['status'] == 'ok'
    if change == 'pending':
        assert not payload['research']['candidates']
    assert not prompts_of(payload, 'opportunity_cost') and payload['escalations'] == []


@pytest.mark.parametrize('days,expected', [(3, True), (4, False), (-4, False)])
def test_close_date_comparison(run_snapshot, cards, days, expected):
    held, candidate = card_by_code(cards, '600900'), card_by_code(cards, '600309')
    cards['cards'][:] = [held, candidate]
    candidate['current']['last_close_date'] = (
        date.fromisoformat(held['current']['last_close_date']) + timedelta(days=days)
    ).isoformat()
    payload = run_snapshot()
    assert bool(prompts_of(payload, 'opportunity_cost')) is expected
    if not expected:
        assert '超过3日' in payload['research']['reason']


def test_missing_and_held_cards_stay_out_of_candidates(run_snapshot, cards):
    held = card_by_code(cards, '600900')
    held['origin'] = 'l5'
    payload = run_snapshot()
    assert '600900' not in {r['code'] for r in payload['research']['candidates']}
    cards['cards'][:] = [c for c in cards['cards'] if c['code'] not in {'600900', '600309'}]
    cards['missing'] = [{'code': '600900', 'origin': 'external'}, {'code': '600309', 'origin': 'l5'}]
    payload = run_snapshot()
    assert payload['research']['holdings'][0]['card'] is None
    assert payload['research']['missing'] == ['600900', '600309']
    assert '600309' not in {r['code'] for r in payload['research']['candidates']}
    assert not payload['review_prompts']


@pytest.mark.parametrize('mutation', [
    'status', 'kind', 'return', 'card_status', 'scope', 'missing_evidence', 'thesis_trade',
])
def test_additive_contract_rejects_invalid_research(run_snapshot, cards, mutation):
    if mutation == 'thesis_trade':
        card_by_code(cards, '600900')['status'] = '待复核'
    value = deepcopy(run_snapshot())
    if mutation == 'status':
        value['research']['status'] = 'bad'
    elif mutation == 'kind':
        value['review_prompts'][0]['kind'] = 'sell'
    elif mutation == 'return':
        value['research']['holdings'][0]['neutral_return'] = True
    elif mutation == 'card_status':
        value['research']['holdings'][0]['card_status'] = 'invalid'
    elif mutation == 'scope':
        value['research']['holdings'] = []
    elif mutation == 'missing_evidence':
        del value['review_prompts'][0]['evidence']
    else:
        value['escalations'][0]['candidate'] = 'trade'
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(value)


def test_cash_uncertainty_and_sensitivity_reverse_nominal_advantage(cards):
    held, candidate = card_by_code(cards, '600900'), card_by_code(cards, '600309')
    result = {'status': 'ok', 'cards': [held, candidate], 'missing': []}
    candidate['current']['valuation']['neutral_return_without_dividends'] = held['current']['valuation']['annual_returns']['中性']
    research, notices, escalations = research_cards.summarize(result, ['600900'], date(2026, 11, 2))
    assert not research['opportunity_costs'] and '现金流未核对' in research['reason']
    assert not [n for n in notices if n['kind'] == 'opportunity_cost'] and not escalations
    assert research['candidates'][0]['neutral_return'] == candidate['current']['valuation']['annual_returns']['中性']
    del candidate['current']['valuation']['neutral_return_without_dividends']
    research, _, _ = research_cards.summarize(result, ['600900'], date(2026, 11, 2))
    assert not research['opportunity_costs'] and '缺少适用' in research['reason']

    maotai = card_by_code(cards, '600519')
    maotai.update(origin='l5', verdict='值得继续研究')
    held['current']['valuation']['neutral_return_without_dividends'] = -0.004238281527728428
    maotai['current']['valuation']['neutral_return_without_dividends'] = 0.0335926372960775
    horizon = maotai['current']['valuation']['horizon']
    nominal = maotai['current']['valuation']['annual_returns']['中性'] - held['current']['valuation']['annual_returns']['中性'] - 0.001 / horizon
    assert nominal > 0.03
    research, notices, _ = research_cards.summarize({'status': 'ok', 'cards': [held, maotai], 'missing': []}, ['600900'], date(2026, 11, 2))
    assert not research['opportunity_costs'] and '现金流未核对' in research['reason']
    robust = 0.0335926372960775 - held['current']['valuation']['annual_returns']['中性'] - 0.001 / horizon
    assert f'计分红 {nominal * 100:.2f} 个百分点，候选不计累计分红 {robust * 100:.2f} 个百分点' in research['reason']
    assert not [n for n in notices if n['kind'] == 'opportunity_cost']


# --- Research cautions (open questions & boundary flags) ---


def _assemble_caution(c):
    return snapshot(day=date(2026, 11, 5), research={'status': 'ok', 'cards': [c], 'missing': []}).model_dump()


def _caution_opportunity(snap):
    return next(p for p in snap['review_prompts'] if p['kind'] == 'research_opportunity')


def _positive_card():
    return deepcopy(CAUTIONS_CAPTURED['valuation_cases'][1]['card'])


def _with_questions(index=1):
    c = _positive_card()
    c['open_questions'] = deepcopy(CAUTIONS_CAPTURED['question_cases'][index]['card']['open_questions'])
    return c


@pytest.mark.parametrize('case', CAUTIONS_CAPTURED['valuation_cases'], ids=lambda c: str(c['source_id']))
def test_captured_boundary_survives_full_snapshot_and_opportunity(case):
    c = deepcopy(case['card'])
    snap = _assemble_caution(c)
    assert snap['research']['candidates'][0]['card'] == c
    expected = case['source_id'] in {1, 2, 3, 5}
    prompts = [p for p in snap['review_prompts'] if p['kind'] == 'research_opportunity']
    assert bool(prompts) is expected
    if expected:
        p = prompts[0]
        assert p['evidence']['report_boundary'] is True and p['evidence']['current_boundary'] is True
        assert p['evidence']['open_questions'] == []
        assert '报告形成时为边界立场' in p['detail'] and '当前价格处于边界' in p['detail']
        assert '同样材料重跑可能得出相反立场' in p['detail']
    if case['source_id'] == 2:
        assert '12.17%' in prompts[0]['detail'] and '首批' in prompts[0]['detail']


@pytest.mark.parametrize('index', range(3))
def test_real_open_questions_and_agenda_location_are_not_lost_in_opportunity(index):
    c = _with_questions(index)
    original = deepcopy(c)
    snap = _assemble_caution(c)
    p = _caution_opportunity(snap)
    assert c == original
    assert snap['research']['candidates'][0]['card']['open_questions'] == c['open_questions']
    assert p['evidence']['open_questions'] == c['open_questions']
    assert '已通过复核，但以下问题尚未答完' in p['detail']
    for q in c['open_questions']:
        assert q['id'] in p['detail'] and q['where'] in p['detail'] and q['problem'] in p['detail']
    assert '不构成已形成的交易动作' in p['detail']


@pytest.mark.parametrize('field', ['open_questions', 'report_boundary', 'current_boundary'])
@pytest.mark.parametrize('mutation', ['remove', 'change', 'type'])
def test_new_card_requires_exact_cautions_in_opportunity_evidence(field, mutation):
    snap = _assemble_caution(_with_questions())
    ev = _caution_opportunity(snap)['evidence']
    if mutation == 'remove':
        del ev[field]
    elif field == 'open_questions':
        if mutation == 'type':
            ev[field] = 'not a list'
        else:
            ev[field][0]['problem'] = 'changed'
    else:
        ev[field] = 1 if mutation == 'type' else False
    with pytest.raises(ValueError, match='研究'):
        MonitorSnapshot.model_validate(snap)


@pytest.mark.parametrize('field', ['open_questions', 'boundary'])
def test_dropping_warning_from_snapshot_card_cannot_silently_keep_old_evidence(field):
    snap = _assemble_caution(_with_questions())
    c = snap['research']['candidates'][0]['card']
    if field == 'boundary':
        del c['valuation_calc'][field]
    else:
        del c[field]
    with pytest.raises(ValueError, match='研究'):
        MonitorSnapshot.model_validate(snap)


@pytest.mark.parametrize('report,current', [(True, False), (False, True), (False, False), (None, None)])
def test_report_and_current_flags_stay_distinct_and_unknown_is_not_false(report, current):
    c = _positive_card()
    c['valuation_calc']['boundary'] = report
    c['current']['valuation']['boundary'] = current
    p = _caution_opportunity(_assemble_caution(c))
    assert p['evidence']['report_boundary'] is report and p['evidence']['current_boundary'] is current
    assert ('报告形成时为边界立场' in p['detail']) is (report is True)
    assert ('当前价格处于边界' in p['detail']) is (current is True)
    if report is None:
        assert '不可判定' in p['detail']
    if report is False and current is False:
        assert 'Research 风险提示' not in p['detail']
    assert '以下问题尚未答完' not in p['detail']


def test_legacy_card_and_new_warnings_preserve_gates():
    card_legacy = _positive_card()
    del card_legacy['open_questions'], card_legacy['valuation_calc']['boundary'], card_legacy['current']['valuation']['boundary']
    snap = _assemble_caution(card_legacy)
    p = _caution_opportunity(snap)
    assert not {'open_questions', 'report_boundary', 'current_boundary'} & p['evidence'].keys()
    assert '未提供或不可判定，不代表判断稳定或问题已完整回答' in p['detail']
    MonitorSnapshot.model_validate(snap)

    new = _with_questions()
    old = deepcopy(new)
    del old['open_questions'], old['valuation_calc']['boundary'], old['current']['valuation']['boundary']
    before, after = _assemble_caution(old), _assemble_caution(new)
    for key in set(before) - {'research', 'review_prompts'}:
        assert before[key] == after[key], key
    assert [x['kind'] for x in before['review_prompts']] == [x['kind'] for x in after['review_prompts']]
    assert 'tranches[0]' in _caution_opportunity(after)['detail']
    for change in ({'verdict': '需要谨慎'}, {'status': '待复核'}):
        assert not any(x['kind'] == 'research_opportunity' for x in _assemble_caution(new | change)['review_prompts'])
    _, ps, _ = research_cards.summarize({'status': 'ok', 'cards': [new], 'missing': []}, [new['code']], date(2026, 11, 5))
    assert not any(x['kind'] == 'research_opportunity' for x in ps)


def _switch_result():
    holding_codes = set(DIGEST_HOLDINGS)
    payload = json.loads(OPPORTUNITY_FIXTURE.read_text())['response']
    payload['cards'] = [c for c in payload['cards'] if c['code'] in holding_codes]
    candidate = deepcopy(CAUTIONS_CAPTURED['valuation_cases'][0]['card'])
    candidate['open_questions'] = deepcopy(CAUTIONS_CAPTURED['question_cases'][0]['card']['open_questions'])
    payload['cards'][0]['open_questions'] = deepcopy(CAUTIONS_CAPTURED['question_cases'][1]['card']['open_questions'])
    payload['cards'].append(candidate)
    research, prompts, _ = research_cards.summarize({'status': 'ok', **payload}, sorted(holding_codes), date(2026, 11, 5))
    result = {'research': research, 'review_prompts': prompts}
    validate_research(result, holding_codes, date(2026, 11, 5))
    return result, holding_codes


def test_switch_and_stretched_prompts_preserve_both_sides_cautions():
    result, _ = _switch_result()
    switch = next(p for p in result['review_prompts'] if p['kind'] == 'opportunity_cost')
    assert len(switch['evidence']['comparisons']) == 2
    assert '601899 报告 #1' in switch['detail'] and '报告形成时为边界立场' in switch['detail']
    questions = CAUTIONS_CAPTURED['question_cases'][0]['card']['open_questions']
    holding_questions = CAUTIONS_CAPTURED['question_cases'][1]['card']['open_questions']
    for comp in switch['evidence']['comparisons']:
        assert comp['candidate']['report_boundary'] is True and comp['candidate']['open_questions'] == questions
    for q in questions + holding_questions:
        assert q['problem'] in switch['detail']
    stretched = next(p for p in result['review_prompts'] if p['kind'] == 'valuation_stretched' and p['code'] == '600900')
    assert stretched['evidence']['open_questions'] == holding_questions
    assert all(q['problem'] in stretched['detail'] for q in holding_questions)

    card_om = _with_questions(0)
    card_om['open_questions'][0]['type'] = 'omission'
    prompt = _caution_opportunity(_assemble_caution(card_om))
    assert '以下复核问题未解决（含遗漏）' in prompt['detail'] and '尚未答完' not in prompt['detail']


@pytest.mark.parametrize('side,field', [
    ('holding', 'open_questions'), ('candidate', 'open_questions'),
    ('candidate', 'report_boundary'), ('candidate', 'current_boundary'),
])
def test_switch_comparison_cannot_drop_source_warnings(side, field):
    result, holdings = _switch_result()
    comparison = next(c for c in result['research']['opportunity_costs'] if c['holding']['code'] == '600900')
    del comparison[side][field]
    with pytest.raises(ValueError, match='研究'):
        validate_research(result, holdings, date(2026, 11, 5))


# --- Research opportunity prompts & stance checkpoints (688578) ---


@pytest.fixture
def stance_card():
    return json.loads(STANCE_FIXTURE.read_text())['card']


def _run_stance(c, day=date(2026, 11, 4), holdings=()):
    research, prompts, escalations = research_cards.summarize({'status': 'ok', 'cards': [c], 'missing': []}, list(holdings), day)
    validate_research({'research': research, 'review_prompts': prompts}, set(holdings), day)
    return research, [p for p in prompts if p['kind'] == 'research_opportunity'], escalations


def test_real_card_projects_stance_and_prompts_on_v2_support_and_retired_variants(stance_card):
    for origin in ('card', 'l5'):
        c = deepcopy(stance_card)
        c['origin'] = origin
        research, prompts, escalations = _run_stance(c)
        row = research['candidates'][0]
        assert row['zone'] == '中性区' and row['v2_zone'] == '测算支持区'
        assert row['expected_return'] == pytest.approx(0.1840264176679583)
        assert row['stance_action'] == '现在分批' and row['stance_price'] is None
        assert len(prompts) == 1 and not escalations
        assert '18.40%' in prompts[0]['detail'] and 'position-size' in prompts[0]['detail']
        assert prompts[0]['evidence']['report_id'] == c['report_id']

    trigger = dict(metric='T.op_cash', period='2026-12-31', op='>=', value=3)
    for frozen in ({'action': '等证据', 'trigger': trigger}, {'action': '等证据', 'add_trigger': trigger}, {'action': '回避'}):
        research, prompts, _ = _run_stance(deepcopy(stance_card) | {'stance_calc': frozen})
        assert research['candidates'][0]['stance_add_trigger'] is None and not prompts


@pytest.mark.parametrize(('zone', 'expected'), [('测算支持区', True), ('中性区', False)])
def test_missing_stance_uses_the_research_support_zone(stance_card, zone, expected):
    del stance_card['stance_calc']
    stance_card['current']['valuation']['v2']['zone'] = zone
    research, prompts, _ = _run_stance(stance_card)
    assert research['candidates'][0]['stance_action'] is None
    if expected:
        prompt, = prompts
        assert prompt['evidence']['stance_action'] is None
        assert '18.40%，处于测算支持区' in prompt['detail']
    else:
        assert not prompts


def test_stance_alone_needs_a_fresh_report_and_price_wait_needs_the_price(stance_card):
    stance_card['current']['valuation']['v2']['zone'] = '中性区'
    assert len(_run_stance(stance_card)[1]) == 1
    assert _run_stance(stance_card, day=date(2026, 11, 20))[1] == []
    stance_card['stance_calc'] = {'action': '等价格', 'price': 83.08, 'valid_until': '2027-05-04'}
    assert '等待价 83.08' in _run_stance(stance_card, day=date(2026, 11, 20))[1][0]['detail']
    stance_card['stance_calc']['price'] = 83.07
    assert _run_stance(stance_card)[1] == []
    stance_card['stance_calc'] |= {'price': 90.0, 'valid_until': '2026-11-02'}
    assert _run_stance(stance_card)[1] == []
    stance_card['stance_calc']['valid_until'] = '2026-11-03'
    assert _run_stance(stance_card, day=date(2026, 11, 3))[1] and _run_stance(stance_card)[1] == []


@pytest.mark.parametrize('change', [{'status': '待复核'}, {'verdict': '暂不值得继续研究'}, {'stance_calc': {'action': '回避'}}])
def test_ineligible_cards_never_prompt_even_in_v2_support(stance_card, change):
    assert stance_card['current']['valuation']['v2']['zone'] == '测算支持区'
    if change.get('status') == '待复核':
        stance_card['pending_events'] = [{'title': '临时公告', 'kind': 'announcement'}]
    assert _run_stance(stance_card | change)[1] == []


def test_holdings_are_not_opportunities_and_old_cards_still_read(stance_card):
    research, prompts, _ = _run_stance(stance_card, holdings=['688578'])
    assert prompts == [] and research['holdings'][0]['stance_action'] == '现在分批'
    old = deepcopy(stance_card)
    del old['stance_calc'], old['current']['valuation']['v2']
    research, prompts, _ = _run_stance(old)
    assert prompts == [] and research['candidates'][0]['expected_return'] is None


def _ineligible(r, p, **change):
    row = r['candidates'][0]
    row.update(change)
    row['card'] = row['card'] | {'status': row['card_status'], 'verdict': row['verdict']}
    if row['card_status'] == '待复核':
        row['card']['pending_events'] = [{'title': '临时公告', 'kind': 'announcement'}]


@pytest.mark.parametrize('mutate', [
    lambda r, p: p[0]['evidence'].update(expected_return=0.5),
    lambda r, p: p[0]['evidence'].update(report_id=99),
    lambda r, p: p[0]['evidence'].update(close=1.0),
    lambda r, p: p[0]['evidence'].update(close_date='2026-11-04'),
    lambda r, p: p[0]['evidence'].pop('stance_price'),
    lambda r, p: r['candidates'][0].update(stance_action='等价格'),
    lambda r, p: r['candidates'][0].pop('v2_zone'),
    lambda r, p: p[0].update(code='600900'),
    lambda r, p: _ineligible(r, p, card_status='待复核'),
    lambda r, p: _ineligible(r, p, verdict='需要谨慎'),
])
def test_contract_rejects_forged_opportunity(stance_card, mutate):
    day = date(2026, 11, 4)
    research, prompts, _ = research_cards.summarize({'status': 'ok', 'cards': [stance_card], 'missing': []}, [], day)
    prompts = [p for p in prompts if p['kind'] == 'research_opportunity']
    mutate(research, prompts)
    with pytest.raises(ValueError):
        validate_research({'research': research, 'review_prompts': prompts}, set(), day)


@pytest.mark.parametrize(('section', 'changes'), [
    ('account', {'total_stop_risk': '50'}),
    ('account', {'stock_market_value': '100', 'stock_weight_pct': '10'}),
    ('account', {'risk_budget_status': 'over_budget'}),
    ('quote_coverage', {'priced': 1, 'active': 1}),
])
def test_forged_budget_valuation_and_coverage_cannot_clear_review(stance_card, section, changes):
    day = date(2026, 11, 4)
    snap = snapshot([], day=day, research={'status': 'ok', 'cards': [stance_card], 'missing': []})
    wire = snap.model_dump(mode='json')
    wire[section].update(changes)
    with pytest.raises(ValueError):
        MonitorSnapshot.model_validate(wire)


def test_untradable_board_keeps_research_but_drops_and_rejects_advice(stance_card):
    day = date(2026, 11, 4)
    payload = {'status': 'ok', 'cards': [stance_card], 'missing': []}
    research, prompts, _ = research_cards.summarize(payload, [], day, ['STAR'])
    validate_research({'research': research, 'review_prompts': prompts}, set(), day, ['STAR'])
    row = research['candidates'][0]
    assert row['code'] == '688578' and row['v2_zone'] == '测算支持区' and row['stance_action'] == '现在分批'
    assert not [p for p in prompts if p['kind'] == 'research_opportunity']
    assert '688578' in research['reason'] and '科创板' in research['reason']
    assert len(_run_stance(stance_card)[1]) == 1

    allowed_r, allowed_p, _ = research_cards.summarize(payload, [], day, ['BSE'])
    assert [p['kind'] for p in allowed_p] == ['research_opportunity']
    with pytest.raises(ValueError, match='研究'):
        validate_research({'research': allowed_r, 'review_prompts': allowed_p}, set(), day, ['STAR'])


def _reference_card(code):
    return next(c for c in json.loads(REFERENCE_FIXTURE.read_text())['cards'] if c['code'] == code)


def _new_checkpoint_card():
    c = _reference_card('002648')
    c['stance'] = json.loads((FIXTURES / 'research-add-trigger.json').read_text())['stance']
    c['stance_calc'] = {'action': c['stance']['action'], 'add_trigger': deepcopy(c['stance']['add_trigger'])}
    return c


@pytest.mark.parametrize('code', ['300750', '002946'])
def test_archived_evidence_wait_never_authorizes_a_tranche(code):
    research, prompts, _ = _run_stance(_reference_card(code))
    row = research['candidates'][0]
    assert row['stance_action'] == '等证据' and row['stance_add_trigger'] is None and not prompts


def test_new_checkpoint_projects_unrounded_and_absence_does_not_invent_one():
    c = _new_checkpoint_card()
    research, prompts, _ = _run_stance(c)
    assert research['candidates'][0]['stance_add_trigger'] == c['stance_calc']['add_trigger']
    assert '2026-03-31 经营现金流 ≥ 200 亿元' in prompts[0]['detail']

    for trigger in (c['stance']['add_trigger'], c['stance_calc']['add_trigger']):
        trigger['value'] = 200.0001
    research, prompts, _ = _run_stance(c)
    assert research['candidates'][0]['stance_add_trigger']['value'] == 200.0001
    assert '经营现金流 ≥ 200.0001 亿元' in prompts[0]['detail']

    research, prompts, _ = _run_stance(_reference_card('002648'))
    assert research['candidates'][0]['stance_add_trigger'] is None
    assert '加仓检查点' not in prompts[0]['detail']


# --- Opportunity digest (reports 70-78) ---


@pytest.fixture
def opp_cards():
    return json.loads(OPPORTUNITY_FIXTURE.read_text())['response']


def _summarize_digest(opp, day='2026-11-02'):
    research, prompts, escalations = research_cards.summarize({'status': 'ok', **opp}, DIGEST_HOLDINGS, date.fromisoformat(day))
    validate_research({'research': research, 'review_prompts': prompts}, set(DIGEST_HOLDINGS), date.fromisoformat(day))
    assert not escalations
    return research, [p for p in prompts if p['kind'] == 'opportunity_cost']


def test_four_holdings_one_candidate_digest(opp_cards):
    for c in opp_cards['cards']:
        if c['code'] not in DIGEST_HOLDINGS:
            c['origin'] = 'l5'
    research, prompts = _summarize_digest(opp_cards)
    assert {r['code'] for r in research['candidates']} == {'002648', '300750', '601600', '002946', '688578'}
    assert len(research['opportunity_costs']) == 4
    assert len(prompts) == 1 and prompts[0]['code'] == '300750'
    assert prompts[0]['evidence']['comparisons'] == research['opportunity_costs']
    assert {r['holding']['code'] for r in research['opportunity_costs']} == set(DIGEST_HOLDINGS)
    for comparison in research['opportunity_costs']:
        assert comparison['candidate']['report_id'] == 75
        assert comparison['net_advantage'] == pytest.approx(
            comparison['candidate_return_without_dividends'] - comparison['holding_neutral_return']
            - .001 / comparison['candidate_horizon'])
    assert '宁德时代' in prompts[0]['detail'] and '19.82%' in prompts[0]['detail']
    assert '情景未经记分，仅提示复核' in prompts[0]['detail']


@pytest.mark.parametrize('day,count', [('2026-11-09', 1), ('2026-11-10', 0), ('2026-11-01', 0)])
def test_snapshot_date_freshness_boundary(opp_cards, day, count):
    original, _ = _summarize_digest(opp_cards)
    research, prompts = _summarize_digest(opp_cards, day)
    assert len(prompts) == count and research['opportunity_costs'] == original['opportunity_costs']


@pytest.mark.parametrize('completed,day,count', [
    ('2026-11-02T16:30:00Z', '2026-11-10', 1),
    ('2026-11-02T17:00:00Z', '2026-11-02', 0),
])
def test_utc_completed_at_uses_shanghai_date(opp_cards, completed, day, count):
    for c in opp_cards['cards']:
        c['completed_at'] = completed
    _, prompts = _summarize_digest(opp_cards, day)
    assert len(prompts) == count


def test_only_one_holding_or_candidate_fresh_includes_all_comparisons(opp_cards):
    copy1 = deepcopy(opp_cards)
    copy1['cards'][0]['completed_at'] = '2026-11-10T00:00:00+08:00'
    research, prompts = _summarize_digest(copy1, '2026-11-10')
    assert len(prompts) == 1 and len(prompts[0]['evidence']['comparisons']) == len(research['opportunity_costs']) == 4

    next(row for row in opp_cards['cards'] if row['code'] == '300750')['completed_at'] = '2026-11-10T18:10:13+08:00'
    research, prompts = _summarize_digest(opp_cards, '2026-11-10')
    assert len(prompts) == 1 and len(research['opportunity_costs']) == 4


def test_two_candidates_each_win(opp_cards):
    for row in opp_cards['cards']:
        if row['code'] == '300750':
            row['current']['last_close_date'] = '2026-11-06'
        elif row['code'] == DIGEST_HOLDINGS[0]:
            row['current']['last_close_date'] = '2026-11-03'
    research, prompts = _summarize_digest(opp_cards)
    assert {p['code'] for p in prompts} == {'300750', '688578'}
    assert sorted(len(p['evidence']['comparisons']) for p in prompts) == [1, 3]
    assert len(research['opportunity_costs']) == 4 and '超过3日' in research['reason']


@pytest.mark.parametrize('completed', [None, 'missing', 'not-a-date', '2026-99-99T00:00:00'])
def test_missing_or_invalid_completed_at_is_not_fresh(opp_cards, completed):
    for row in opp_cards['cards']:
        if completed == 'missing':
            del row['completed_at']
        else:
            row['completed_at'] = completed
    research, prompts = _summarize_digest(opp_cards)
    assert len(research['opportunity_costs']) == 4 and not prompts and research['status'] == 'ok'


@pytest.mark.parametrize('mutation', ['number', 'scope', 'prompt_code', 'empty', 'unlisted'])
def test_digest_contract_rejects_invalid_evidence(opp_cards, mutation):
    research, prompts = _summarize_digest(opp_cards)
    payload = deepcopy({'research': research, 'review_prompts': prompts})
    if mutation == 'number':
        payload['research']['opportunity_costs'][0]['net_advantage'] = None
    elif mutation == 'scope':
        payload['research']['opportunity_costs'][0]['holding']['code'] = '999999'
    elif mutation == 'prompt_code':
        payload['review_prompts'][0]['code'] = DIGEST_HOLDINGS[0]
    elif mutation == 'empty':
        payload['review_prompts'][0]['evidence']['comparisons'] = []
    else:
        payload['research']['opportunity_costs'] = []
    with pytest.raises(ValueError):
        validate_research(payload, set(DIGEST_HOLDINGS), date(2026, 11, 2))


def test_research_assumption_and_untradable_board_in_digest(opp_cards):
    _, plain = _summarize_digest(opp_cards)
    assert 'Research 注' not in plain[0]['detail']
    noted = deepcopy(opp_cards)
    for item in noted['cards']:
        if (item['current'].get('valuation') or {}).get('annual_returns'):
            item['current']['valuation']['assumption'] = ASSUMPTION
    research, prompts = _summarize_digest(noted)
    rows = research['holdings'] + research['candidates']
    assert {row['assumption'] for row in rows if row['neutral_return'] is not None} == {ASSUMPTION}
    assert prompts[0]['detail'] == plain[0]['detail'] + f'；Research 注：{ASSUMPTION}'
    research['holdings'][0]['assumption'] = None
    with pytest.raises(ValueError, match='研究'):
        validate_research({'research': research, 'review_prompts': prompts}, set(DIGEST_HOLDINGS), date(2026, 11, 2))

    day = date(2026, 11, 2)
    research, prompts, _ = research_cards.summarize({'status': 'ok', **opp_cards}, DIGEST_HOLDINGS, day, ['STAR'])
    assert [p['code'] for p in prompts if p['kind'] == 'opportunity_cost'] == ['300750']
    starred = deepcopy(opp_cards)
    for c in starred['cards']:
        if c['code'] == '300750':
            c['code'] = '688750'
    research, prompts, _ = research_cards.summarize({'status': 'ok', **starred}, DIGEST_HOLDINGS, day, ['STAR'])
    validate_research({'research': research, 'review_prompts': prompts}, set(DIGEST_HOLDINGS), day, ['STAR'])
    assert '688750' in [r['code'] for r in research['candidates']]
    assert all(c['candidate']['code'] != '688750' for c in research['opportunity_costs'])
    assert '688750' not in [p['code'] for p in prompts]
    ignored, ignored_prompts, _ = research_cards.summarize({'status': 'ok', **starred}, DIGEST_HOLDINGS, day)
    assert '688750' in [p['code'] for p in ignored_prompts if p['kind'] == 'opportunity_cost']
    with pytest.raises(ValueError, match='研究'):
        validate_research({'research': ignored, 'review_prompts': ignored_prompts}, set(DIGEST_HOLDINGS), day, ['STAR'])
