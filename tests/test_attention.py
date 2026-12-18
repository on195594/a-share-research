"""Read-only attention derived from real captured requests, with lifecycle/absence boundaries."""
import copy


from a_share_research import reading
from support.continuation import read_body, BODY, RECORDS
from support.templates import render


def test_evidence_dates_keep_all_recorded_disclosures_and_missing_distinct():
    body = copy.deepcopy(BODY[39])
    info = reading.evidence_context(body, '2026-06-30')
    expected = sorted({body['document']['announced']} | {s['document']['announced'] for s in body['sources'].values()})
    assert info['announced'] == expected and len(expected) > 1
    assert info['coverage'] == '2026-06-30' and info['gaps'] == body['gaps']
    body['document'].pop('announced')
    info = reading.evidence_context(body, None)
    assert info['missing_dates'] == 1 and info['coverage'] is None
    assert reading.evidence_context(read_body({}), None) == {'coverage': None, 'announced': [], 'missing_dates': 1, 'gaps': []}
    body['gaps'] += body['gaps']  # repeated source text is shown once, order preserved
    assert reading.evidence_context(body, None)['gaps'] == BODY[39]['gaps']


def test_home_and_legacy_report_distinguish_unknown_from_no_saved_request():
    view = dict(account=None, policy=None, holdings=[], gaps=[], attention=None)
    html = render('home.html', view=view, active=[])
    assert 'id="attention"' not in html  # nothing to handle: the block is hidden, not an empty sentence
    assert 'action="/research"' not in html and '在研究库查看全部公司' not in html
    html = render('home.html', view=view, active=[{'id': 19, 'name': '新乳业', 'status': 'queued', 'step': None}])
    assert 'id="attention"' in html
    record = next(r['report'] for r in RECORDS if r['report']['id'] == 11)
    html = render('report.html', report=record, body=record['body'], feedback=None, feedback_label='', replay_of=None,
                  rows={r['id']: r for r in record['body']['table']}, price=None, followups=[],
                  comparison={}, market=[], fin=[])
    assert '公告可得日期未记录' in html and '基础披露抓取于：未记录' in html
    assert '公告日不完整</summary>' in html
    assert '未记录明确的证据缺口。' in html


def test_failed_report_hides_judgment_but_keeps_evidence_gaps():
    record = copy.deepcopy(next(r['report'] for r in RECORDS if r['report']['id'] == 39))
    record['passed'] = 0
    body = record['body']
    body['facts'] = {}  # failure boundary; no approved claim is invented
    html = render('report.html', report=record, body=body, feedback=None, feedback_label='', replay_of=None,
                  rows={}, price=None, followups=[], comparison={}, market=[], fin=[],
                  retry={'label': '重新运行这次研究', 'note': None})
    assert body['summary'] not in html and '不展示结论' in html
    assert body['gaps'][0] in html
