"""Event discovery → continuation research → handling state, on captured announcements and reports.

Mutations below are explicitly marked variants of real captures (citation placement, open
questions, document periods, run status); they never add financial facts.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from a_share_research import db, memo, report, research, research_queries, scans, service, sources
from a_share_research.report import EventReviewRun
from a_share_research.workspace import disclosure_file
from support import memos
from support.valuation import BODY, RECORD
from support.continuation import insert_captured_report, load
from support.scans import CapturedSources, captured_events, citing, complete_cards_at, priced, run_scan

DATA = Path(__file__).parent / 'data'
REVIEWS = {c['event']['id']: c for c in json.loads((DATA / 'scan-event-reviews.json').read_text())['cases']}


@pytest.mark.parametrize('event_id', sorted(REVIEWS))
def test_production_reports_settle_events_by_reading_and_citing(event_id):
    case = REVIEWS[event_id]
    assert report.event_evidence(case['body'], case['event'])['state'] == case['expected']


def test_forecast_is_superseded_only_by_a_cited_later_periodic_report():
    case = REVIEWS[6]
    found = report.event_evidence(case['body'], case['event'])
    # Report 165 never read the 2026-10-15 forecast but quoted the 2026-10-17 Q3 report.
    assert found['state'] == 'superseded' and found['sources'] == ['D1']
    assert found['label'].endswith('（不等于风险排除）')
    earlier = deepcopy(case['body'])
    earlier['sources']['D1']['document']['period'] = '2026-06-30'  # Period-mismatch variant.
    assert report.event_evidence(earlier, case['event'])['state'] == 'not_read'


def test_forecast_is_superseded_only_by_its_own_issuers_periodic_report():
    case = REVIEWS[6]
    event = case['event']
    assert case['body']['sources']['D1']['document']['code'] == '002648.SZ' and event['code'] == '002648'
    bare = deepcopy(case['body'])
    bare['sources']['D1']['document']['code'] = '002648'  # Suffix-free variant of the same issuer.
    assert report.event_evidence(bare, event)['state'] == 'superseded'
    # Peer variant: report 70's real 长江电力 Q3 report (600900.SH, 2026-09-30, announced after the
    # forecast) sits under D1 with case 6's citations, as a peer read for comparison would.
    peer = deepcopy(case['body'])
    peer['sources']['D1']['document'] = deepcopy(REVIEWS[3]['body']['sources']['D1']['document'])
    assert peer['sources']['D1']['document']['period'] == '2026-09-30'
    assert report.event_evidence(peer, event)['state'] == 'not_read'
    for variant in (None, '', '002648.XX', 2648):  # Missing or malformed issuer codes.
        unknown = deepcopy(case['body'])
        if variant is None:
            del unknown['sources']['D1']['document']['code']
        else:
            unknown['sources']['D1']['document']['code'] = variant
        assert report.event_evidence(unknown, event)['state'] == 'not_read', variant
    for code in (None, '', 'abc'):  # The event's own code must also normalize.
        assert report.event_evidence(case['body'], {**event, 'code': code})['state'] == 'not_read', code
    # A directly read and cited announcement needs no issuer match: report 70 settles its own Q3 event.
    assert report.event_evidence(REVIEWS[3]['body'], {**REVIEWS[3]['event'], 'code': None})['state'] == 'included'


def test_open_question_unable_and_uncited_states_stay_open():
    case = REVIEWS[11]
    event, body = case['event'], case['body']
    assert report.event_evidence(body, event)['items'] == ['answer[0]']
    questioned = deepcopy(body)
    questioned['open_questions'] = [{'id': 'q1', 'where': 'answer[0]', 'problem': '变体：复核未结'}]
    assert report.event_evidence(questioned, event)['state'] == 'open'
    questioned['open_questions'][0]['where'] = 'answer'
    assert report.event_evidence(questioned, event)['state'] == 'open'
    # A retrospective uncertainty statement has no bearing on this announcement's current disposition.
    cited = deepcopy(body)
    cited['answer'][0]['text'] += '（变体：上期无法判断，本期已核实）'
    assert report.event_evidence(cited, event)['state'] == 'included'
    cited['sources']['D7']['disposition'] = 'included'
    assert report.event_evidence(cited, event)['state'] == 'included'
    cited['open_questions'] = questioned['open_questions']
    assert report.event_evidence(cited, event)['state'] == 'open'
    cited['sources']['D7']['disposition'] = 'unable'
    assert report.event_evidence(cited, event)['state'] == 'unable'
    uncited = deepcopy(body)
    uncited['answer'][0]['cites'] = [c for c in uncited['answer'][0]['cites'] if c.get('source') != 'D7']
    assert report.event_evidence(uncited, event)['state'] == 'read_uncited'
    # A table cite (`ref`) is not a reading of the announcement.
    uncited['answer'][0]['cites'].append({'ref': 'T.revenue', 'source': 'D7'})
    uncited['sources']['D7']['disposition'] = 'included'
    assert report.event_evidence(uncited, event)['state'] == 'read_uncited'
    uncited['sources']['D7']['disposition'] = 'immaterial'
    # The reduced capture omitted read pages; restore the page recorded in its original quote.
    uncited['sources']['D7']['pages'] = [c['page'] for c in body['answer'][0]['cites'] if c.get('source') == 'D7']
    review = report.event_evidence(uncited, event)
    assert review['state'] == 'immaterial' and review['state'] in scans.RESOLVED
    assert review['label'] == '已核查与核心判断无关（不等于风险排除）'


def test_dispositions_require_matching_unique_sources_and_quotes_on_frozen_events():
    from a_share_research.checking import check
    from support.reports import MATERIAL, SALES

    material = deepcopy(MATERIAL)
    docs = json.loads((DATA / 'unit-scope-pages.json').read_text())['documents']
    annual = next(d['document'] for d in docs if d['document']['code'] == material.code)
    material.doc = sources.Document(**annual)
    raw = next(i['raw'] for i in CapturedSources().items if i['code'] == '600519')
    announcement = sources.announcement_document(raw, '600519').info()
    material.extra['catalog'] = {'D0': annual, 'D1': announcement}
    text = memos.TEXT + "## 费用\n销售费用因广告增加。[D0 p9 L2]\n"
    draft = memo.parse(text, memos.decision(material), material).draft
    assert check(draft, material) == []
    material.extra['events'] = [{'source': k, 'url': d['url']} for k, d in material.extra['catalog'].items()]
    d0 = {'id': 'D0', 'url': annual['url'], 'disposition': 'included'}
    d1 = {'id': 'D1', 'url': announcement['url'], 'disposition': 'unable'}
    fixed = draft | {'sources': [d0, d1]}
    assert check(fixed, material) == [] and 'sources' not in draft
    for entries in ([], [d0], [d0, d1, d1], [d0, d1 | {'id': 'D2'}],
                    [d0, d1 | {'url': d0['url']}], [d0, d1 | {'disposition': None}],
                    [d0, d1 | {'disposition': 'included'}], [d0, d1 | {'unrecognized': True}]):
        problems = check(draft | {'sources': entries}, material)
        assert problems and all(p['where'].startswith('sources') for p in problems), entries
    # A fabricated citation is still checked against the pages actually acquired.
    forged = draft | {'sources': [d0, d1 | {'disposition': 'included'}],
                      'answer': [{'text': '变体：补充公告已核实。', 'cites': [SALES | {'source': 'D1'}]}]}
    assert any(p['where'] == 'answer[0]' for p in check(forged, material))


def test_retry_keeps_frozen_events_and_moves_their_run(conn):
    complete_cards_at(conn)
    priced(conn)
    first = run_scan(conn)
    run_id, = first['summary']['queued_runs']
    request = json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (run_id,)).fetchone()[0])
    db.update_run(conn, run_id, status='failed', error='变体：研究失败', finished_at='2026-10-30T19:00:00+08:00')
    assert {e['review']['state'] for e in research_queries.open_events(conn, '603606')} == {'research_failed'}
    retried = service.retry_run(conn, run_id)
    assert service.retry_run(conn, run_id) == retried
    assert json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (retried,)).fetchone()[0]) == request
    assert {e['run_id'] for e in scans.events(conn)} == {retried}
    assert {e['review']['state'] for e in research_queries.open_events(conn, '603606')} == {'researching'}
    # The retried task, not a fresh scan dispatch, owns the events: no second paid run.
    assert run_scan(conn, at='2026-10-31T18:00:00+08:00')['summary']['queued_runs'] == []


def test_unrelated_newer_report_leaves_event_open_and_cited_one_settles(conn):
    complete_cards_at(conn)
    priced(conn)
    source = CapturedSources([i for i in CapturedSources().items if i['code'] == '603606' and i.get('period') == '2026-09-30'])
    run_id, = run_scan(conn, source)['summary']['queued_runs']
    insert_captured_report(conn, run_id, RECORD['code'], RECORD['name'], RECORD['period'], True, RECORD['verdict'], deepcopy(BODY))
    db.update_run(conn, run_id, status='done', finished_at='2026-10-31T10:00:00+08:00')
    event, = research_queries.open_events(conn, '603606')
    assert event['review']['state'] == 'not_read'
    manual = service.submit(conn, '603606', 'manual-cites')
    insert_captured_report(conn, manual, RECORD['code'], RECORD['name'], RECORD['period'], True, RECORD['verdict'],
                   citing(BODY, captured_events(source, '603606')))
    db.update_run(conn, manual, status='done', finished_at='2026-11-01T10:00:00+08:00')
    assert research_queries.open_events(conn, '603606') == []


@pytest.mark.parametrize('primary,disposition', [(True, 'included'), (False, 'unable'), (False, 'immaterial')])
def test_scan_request_reaches_research_and_records_per_event_outcome(tmp_path, monkeypatch, primary, disposition):
    from a_share_research import facts
    from a_share_research.evidence import report_source_view
    from scripts import replay_research
    from support.reports import MATERIAL
    connection = db.migrate_database(tmp_path / 'event-run.db')
    if disposition == 'immaterial':
        load(connection, code='600519.SH')
    raw = next(i['raw'] for i in CapturedSources().items if i['code'] == '600519')
    # Real announcement identity; the classifier skips this title, so the kind is a marked variant.
    event = {'id': 1, 'code': '600519', 'title': raw['announcementTitle'], 'kind': 'major_risk',
             'announced': sources.announcement_document(raw, '600519').announced,
             'url': 'https://static.cninfo.com.cn/' + raw['adjunctUrl']}
    material = deepcopy(MATERIAL)
    if primary:
        # Use the captured annual report and its supplied page excerpts as the event.
        documents = json.loads((DATA / 'unit-scope-pages.json').read_text())['documents']
        material.doc = sources.Document(**next(d['document'] for d in documents if d['document']['code'] == material.code))
        event.update({k: getattr(material.doc, k) for k in ('title', 'announced', 'url')}, kind='periodic')
    run = research_queries.enqueue_blind_run(connection, 'scan-1-600519', code='600519',
                                              run_request=EventReviewRun(events=[scans.event_context(event)]))
    material.extra['catalog'] = {'D0': material.doc.info()}  # gather() always lists the start report.
    snapshot = material.snapshot()
    seen = {}

    def reviewed(session):
        material = session.material
        seen['events'] = material.extra['events']
        seen['prompt'] = (session.workspace.author / 'company.md').read_text()
        listed, = seen['events']
        if disposition == 'immaterial':
            # One-page fixture containing the captured announcement title.
            def fetch(doc):
                assert doc.url == listed['url']
                doc.pages = doc.raw_pages = [event['title']]
            monkeypatch.setattr(sources, 'fetch', fetch)
            result = session._call('read_disclosure', {'source': listed['source'], 'count': 1})
            assert not result.is_error
            page = session.workspace.author / result.structured_content['result']['workspace'] / 'p001.txt'
            assert page.read_text().strip() == 'L1: ' + event['title']
        entry = {'id': listed['source'], 'disposition': disposition}
        text = memos.TEXT
        if primary or disposition == 'immaterial':
            # Neither notes nor a download alone can settle a pending event.
            (session.workspace.author / 'notes' / 'private.md').write_text("销售费用变动。[D0 p9 L2]")
            memos.write(session, sources=[entry])
            rejected = session._submit({})
            assert rejected['status'] == 'rejected' and [p['where'] for p in rejected['problems']] == ['sources[0]']
            if primary:
                text += "## 营销费用\n销售费用受广告影响。[D0 p9 L2]\n"
            else:
                session._call('record_read', {'path': disclosure_file(listed['source'], 1)})
        memos.reviewed(session, text, sources=[entry])

    from support.reports import load_material
    monkeypatch.setattr(research, 'gather', lambda code: load_material(deepcopy(snapshot)))
    monkeypatch.setattr(research.runner_process, 'run_research', reviewed)
    research.execute(connection, run)
    body = json.loads(connection.execute('SELECT body FROM reports WHERE run_id=?', (run,)).fetchone()[0])
    assert not body['question'] and 'answer' not in body
    if disposition == 'immaterial':
        assert set(body['prior']) == {'report_id', 'period'} and 'prior_status' in body
    listed, = seen['events']
    assert listed['url'] == event['url'] and (listed['source'] == 'D0') == primary
    saved, = connection.execute('SELECT material FROM runs WHERE id=?', (run,)).fetchone()
    restored, _ = replay_research.accepted(facts.load_material(connection, saved))
    assert restored.extra['catalog'][listed['source']]['url'] == event['url']
    assert not restored.extra['sources'] and 'read_pages' not in restored.extra
    assert event['url'] in seen['prompt'] and 'holding' not in seen['prompt']
    recorded, = body['events']
    assert recorded['evidence']['state'] == disposition
    if primary:
        assert recorded['evidence']['items'] == ['memo[5]']
        assert body['evidence_index'][5]['cites'][0]['quote'] == material.pages[9].splitlines()[1]
        assert 'methods' not in body
    source = body['sources'][listed['source']]
    assert source['disposition'] == disposition and source['document']['url'] == event['url']
    assert source['read_pages'] == ([1] if disposition == 'immaterial' else [])
    assert source['pages'] == (sorted(material.pages) if primary else [1] if disposition == 'immaterial' else [])
    assert report_source_view(body)['error'] is None
    if primary:
        source['document'] = source['document'] | {'url': raw['adjunctUrl']}
        assert report_source_view(body)['error']
    connection.close()
