"""Investment cards read only what a captured report saved; a failed review shows none of it."""
import json
from copy import deepcopy
from pathlib import Path


from support.continuation import read_body
from support.templates import ENV
from a_share_research import reading

ROOT = Path(__file__).resolve().parents[1]
RECORDS = {r['report']['id']: r['report'] for r in
           json.loads((ROOT / 'tests/data/continuation-records.json').read_text())['records']}
CARD = ENV.get_template('_card.html').module


def test_card_carries_saved_verdict_risks_checkpoints_and_closing_values():
    report = RECORDS[39]
    body = report['body']
    card = reading.card(report, read_body(body))
    assert card['verdict'] == '需要谨慎'
    assert card['summary'] == body['summary']
    assert card['risks'] == [r['text'] for r in body['risks']]
    assert card['checkpoints'] == [c['text'] for c in body['checkpoints']]
    table = {r['id']: r for r in body['table']}
    latest = max(p for k, r in table.items() if k.startswith('T.') for p in r['values'])
    prior = f"{int(latest[:4]) - 1}{latest[4:]}"
    # Every check-up value is the saved string for its period; the prior column is the year-earlier saved string.
    labels = dict(m for _, group in reading.CARD_DIMENSIONS for m in group) | dict(reading.CARD_MARKET)
    by_label = {v: k for k, v in labels.items()}
    for dim in card['dims']:
        for m in dim['metrics']:
            row = table[by_label[m['label']]]
            if dim['label'] == '估值':
                assert m['value'] == row['values'][body['market_date']] and m['prior'] is None
            else:
                assert m['value'] == row['values'].get(latest) and m['prior'] == row['values'].get(prior)
    assert [d['label'] for d in card['dims']][-1] == '估值'
    assert card['market_date'] == '2026-10-26'


def test_failed_card_shows_no_judgement_only_the_dated_last_pass():
    report = dict(RECORDS[39], passed=0)
    last = {'id': 37, 'verdict': '需要谨慎', 'created_at': RECORDS[37]['created_at']}
    card = reading.card(report, read_body(report['body']), last)
    assert card['verdict'] is None
    assert card['summary'] == '' and card['risks'] == [] and card['checkpoints'] == []
    assert card['dims'] == []
    html = str(CARD.full_card(card | {'coverage': '2026-06-30', 'created_at': report['created_at']}))
    assert '最新一次研究复核未通过' in html and '2026-10-26 的报告' in html
    assert report['body']['summary'][5:20] not in html
    assert '财务概览' not in html and '风险与反证' not in html


def warning_report():
    # Controlled combination of captured valuation and reviewer issues, not a historical report claim.
    record = deepcopy(json.loads((ROOT / 'tests/data/valuation-warning-reports-20261105.json').read_text())['reports'][1])
    problems = json.loads((ROOT / 'tests/data/review-open-questions-20261105.json').read_text())['108']['problems']
    record['body']['open_questions'] = [{k: q[k] for k in ('id', 'where', 'problem')} for q in problems]
    return record | {'passed': 1}


def test_web_card_preserves_boundary_and_full_open_questions_before_the_fold():
    report = warning_report()
    original = deepcopy(report['body'])
    card = reading.card(report, read_body(report['body']))
    assert card['boundary'] is True and card['open_questions'] == original['open_questions']
    assert card['verdict'] == report['verdict']
    html = str(CARD.full_card(card))
    assert '边界立场（报告时点）' in html and '同样材料重跑可能得出相反立场' in html
    assert '复核未解决的问题' in html
    for question in original['open_questions']:
        escaped = str(ENV.from_string('{{ text }}').render(text=question['problem']))
        assert escaped in html
        if '<details class="card-fold">' in html:
            assert html.index(escaped) < html.index('<details class="card-fold">')
    assert report['body'] == original  # Neither projection nor render changes the saved report.
