"""Research cards, cautions, opportunity digest, stance triggers, and opportunity cost tests."""
from copy import deepcopy
from datetime import date
import json
from pathlib import Path

import pytest

from a_share_research.policy import research_cards
from policy.helpers import snapshot, stock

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


def test_legacy_card_and_new_warnings_preserve_gates():
    card_legacy = _positive_card()
    del card_legacy['open_questions'], card_legacy['valuation_calc']['boundary'], card_legacy['current']['valuation']['boundary']
    snap = _assemble_caution(card_legacy)
    p = _caution_opportunity(snap)
    assert not {'open_questions', 'report_boundary', 'current_boundary'} & p['evidence'].keys()
    assert '未提供或不可判定，不代表判断稳定或问题已完整回答' in p['detail']

    new = _with_questions()
    old = deepcopy(new)
    del old['open_questions'], old['valuation_calc']['boundary'], old['current']['valuation']['boundary']
    before, after = _assemble_caution(old), _assemble_caution(new)
    for key in set(before) - {'research', 'review_prompts'}:
        assert before[key] == after[key], key
    assert [x['kind'] for x in before['review_prompts']] == [x['kind'] for x in after['review_prompts']]
    detail = _caution_opportunity(after)['detail']
    assert '加仓检查点（分批参考）' in detail and '上限' not in detail
    for change in ({'verdict': '需要谨慎'}, {'status': '待复核'}):
        assert not any(x['kind'] == 'research_opportunity' for x in _assemble_caution(new | change)['review_prompts'])
    _, ps, _ = research_cards.summarize({'status': 'ok', 'cards': [new], 'missing': []}, [new['code']], date(2026, 11, 5))
    assert not any(x['kind'] == 'research_opportunity' for x in ps)


# --- Research opportunity prompts & stance checkpoints (688578) ---


@pytest.fixture
def stance_card():
    return json.loads(STANCE_FIXTURE.read_text())['card']


def _run_stance(c, day=date(2026, 11, 4), holdings=()):
    research, prompts, escalations = research_cards.summarize({'status': 'ok', 'cards': [c], 'missing': []}, list(holdings), day)
    return research, [p for p in prompts if p['kind'] == 'research_opportunity'], escalations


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


# Literal ratings on purpose: reordering the displayed ratings must not change who qualifies.
@pytest.mark.parametrize(('verdict', 'eligible'), [('值得继续研究', True), ('需要谨慎', False), ('暂不值得', False)])
def test_only_worth_researching_verdict_qualifies(stance_card, cards, verdict, eligible):
    stance_card['verdict'] = verdict
    assert bool(_run_stance(stance_card)[1]) is eligible

    stance_card['stance_calc'] = {'action': '等价格', 'price': 83.08, 'valid_until': '2027-05-04'}
    row = research_cards.project_card(stance_card['code'], stance_card)
    assert research_cards.at_wait_price(row, date(2026, 11, 4)) is eligible

    held, candidate = card_by_code(cards, '600900'), card_by_code(cards, '600309')
    candidate['verdict'] = verdict
    for card, value in ((held, 0.02), (candidate, 0.06)):
        card['current']['valuation']['annual_returns']['中性'] = value
        card['current']['valuation']['neutral_return_without_dividends'] = value
    candidate['current']['valuation']['horizon'] = 2
    research, _, _ = research_cards.summarize(
        {'status': 'ok', 'cards': [held, candidate], 'missing': []}, ['600900'], date(2026, 11, 2))
    assert bool(research['opportunity_costs']) is eligible


def test_untradable_board_keeps_research_but_drops_advice(stance_card):
    day = date(2026, 11, 4)
    payload = {'status': 'ok', 'cards': [stance_card], 'missing': []}
    research, prompts, _ = research_cards.summarize(payload, [], day, ['STAR'])
    row = research['candidates'][0]
    assert row['code'] == '688578' and row['v2_zone'] == '测算支持区' and row['stance_action'] == '现在分批'
    assert not [p for p in prompts if p['kind'] == 'research_opportunity']
    assert '688578' in research['reason'] and '科创板' in research['reason']
    assert len(_run_stance(stance_card)[1]) == 1

    _, allowed_p, _ = research_cards.summarize(payload, [], day, ['BSE'])
    assert [p['kind'] for p in allowed_p] == ['research_opportunity']


def _reference_card(code):
    return next(c for c in json.loads(REFERENCE_FIXTURE.read_text())['cards'] if c['code'] == code)


@pytest.mark.parametrize('code', ['300750', '002946'])
def test_archived_evidence_wait_never_authorizes_a_tranche(code):
    research, prompts, _ = _run_stance(_reference_card(code))
    row = research['candidates'][0]
    assert row['stance_action'] == '等证据' and row['stance_add_trigger'] is None and not prompts


# --- Opportunity digest (reports 70-78) ---


@pytest.fixture
def opp_cards():
    return json.loads(OPPORTUNITY_FIXTURE.read_text())['response']


def _summarize_digest(opp, day='2026-11-02'):
    research, prompts, escalations = research_cards.summarize({'status': 'ok', **opp}, DIGEST_HOLDINGS, date.fromisoformat(day))
    assert not escalations
    return research, [p for p in prompts if p['kind'] == 'opportunity_cost']


@pytest.mark.parametrize('day,count', [('2026-11-09', 1), ('2026-11-10', 0), ('2026-11-01', 0)])
def test_snapshot_date_freshness_boundary(opp_cards, day, count):
    original, _ = _summarize_digest(opp_cards)
    research, prompts = _summarize_digest(opp_cards, day)
    assert len(prompts) == count and research['opportunity_costs'] == original['opportunity_costs']
