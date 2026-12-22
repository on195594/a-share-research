"""Event discovery → continuation research → handling state, on captured announcements and reports.

Mutations below are explicitly marked variants of real captures (citation placement, open
questions, document periods, run status); they never add financial facts.
"""
from copy import deepcopy
import json
from pathlib import Path

from pydantic import ValidationError
import pytest

from a_share_research import db, memo, report, research, research_mcp, workspace, research_queries, scans, service, sources
from a_share_research.report import EventReviewRun
from a_share_research.material import Material
from a_share_research.workspace import disclosure_file
from support import memos
from support.valuation import BODY, RECORD
from support.continuation import insert_captured_report, load
from support.scans import AT, CapturedSources, captured_events, citing, complete_cards_at, priced, run_scan

DATA = Path(__file__).parent / 'data'
GOVERNANCE = json.loads((DATA / 'governance-announcements.json').read_text())['items']
REVIEWS = {c['event']['id']: c for c in json.loads((DATA / 'scan-event-reviews.json').read_text())['cases']}


def test_earnings_call_notice_is_not_a_periodic_report():
    # Production scan_events id 11 queued an empty-question run for this title.
    assert scans.classify(REVIEWS[11]['event']['title'], 'none') is None
    assert scans.classify('上海艾力斯医药科技股份有限公司2026年第三季度报告', 'none') == ('periodic', 2)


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


def test_explicit_unable_forecast_is_not_superseded():
    case = REVIEWS[6]
    event = case['event']
    body = deepcopy(case['body'])
    body['sources']['D99'] = {'document': {'url': event['url']}, 'pages': [], 'disposition': 'unable'}
    assert report.event_evidence(body, event)['state'] == 'unable'
    del body['sources']['D99']['disposition']
    assert report.event_evidence(body, event)['state'] == 'superseded'


@pytest.mark.parametrize('location', ['stance', 'valuation.rationale[0]', 'valuation.not_priced', 'methods[0]'])
def test_explicit_disposition_tracks_all_published_citation_locations(conn, location):
    # Relocate the only quote for the actual event into another permitted part of the same report.
    case = REVIEWS[11]
    event, body = case['event'], deepcopy(case['body'])
    claim = body['answer'].pop(0)
    # The rest of this excerpt consists of redacted positional placeholders.
    assert not any(body['answer'])
    body['answer'] = []
    if location == 'stance':
        body['stance'] = claim | {'action': '回避'}
    elif location == 'methods[0]':
        body['methods'] = [claim]
    elif location == 'valuation.rationale[0]':
        body['valuation'] = {'rationale': [claim]}
    else:
        body['valuation'] = {'not_priced': claim}
    assert report.event_evidence(body, event)['state'] == 'read_uncited'
    body['sources']['D7']['disposition'] = 'included'
    run = service.submit(conn, event['code'], 'relocated-citation')
    insert_captured_report(conn, run, event['code'], '艾力斯', '2026-09-30', True, '需要谨慎', body)
    db.update_run(conn, run, status='done', finished_at='2026-11-06T09:00:00+08:00')
    linked = event | {'run_id': run, 'run_status': 'done', 'action': 'covered', 'severity': 2}
    review, = scans.event_reviews(conn, event['code'], company_events=[linked])
    assert review['review']['state'] == 'included' and review['review']['items'] == [location]
    # One settled quote elsewhere cannot close the announcement while this quote is still disputed.
    body['risks'].append(claim)
    body['open_questions'] = [{'where': location.split('.')[0], 'problem': '变体：该处公告影响待核'}]
    assert report.event_evidence(body, event)['state'] == 'open'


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


def test_event_found_during_active_research_waits_then_is_frozen_once(conn):
    complete_cards_at(conn)
    priced(conn)
    active = service.submit(conn, '603606', 'manual-in-flight')
    first = run_scan(conn)
    assert first['summary']['queued_runs'] == []
    assert {e['action'] for e in first['events']} == {'deferred'}
    card = research_queries.company_card(conn, '603606')
    assert {e['review']['state'] for e in card['pending_events']} == {'awaiting_research'}
    db.update_run(conn, active, status='failed', error='变体：人工研究失败', finished_at='2026-10-30T19:00:00+08:00')
    second = run_scan(conn, at='2026-10-31T18:00:00+08:00')
    run_id, = second['summary']['queued_runs']
    frozen = json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (run_id,)).fetchone()[0])['events']
    request = EventReviewRun(events=frozen)
    assert research_queries.enqueue_blind_run(conn, f"scan-{second['id']}-603606", code='603606',
                                              run_request=request) == run_id
    with pytest.raises(ValidationError, match='holdings_snapshot'):
        EventReviewRun.model_validate({'events': frozen, 'holdings_snapshot': {}})
    # Events from both scans merge into one request; the frozen contexts are public identities only.
    assert [e['id'] for e in frozen] == sorted(e['id'] for e in first['events'])
    assert {e['run_id'] for e in scans.events(conn)} == {run_id}
    third = run_scan(conn, at='2026-11-01T18:00:00+08:00')
    assert third['summary']['queued_runs'] == []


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


def test_old_payloads_keep_their_idempotency_key(conn):
    old = service.submit(conn, '603606', 'scan-legacy')
    payload = '{"feedback": null, "parent_report_id": null, "question": ""}'
    conn.execute("UPDATE runs SET request=? WHERE id=?", (payload, old))
    assert service.submit(conn, '603606', 'scan-legacy') == old
    saved = conn.execute('SELECT intent, request FROM runs WHERE id=?', (old,)).fetchone()
    assert tuple(saved) == ('continuation', payload)


def test_weekly_keeps_open_events_failures_and_coverage_gap_after_recovery(scan_db):
    conn = scan_db
    load(conn, code='603606.SH')
    complete_cards_at(conn)
    priced(conn)
    first = run_scan(conn, at=AT)
    # Timestamp-shift variant: the captured close only validates from 10-26, so the successful
    # scan is moved back to model a 40-day outage after it.
    conn.execute("UPDATE scans SET started_at='2026-09-20T18:00:00+08:00' WHERE id=?", (first['id'],))
    late = run_scan(conn, at=AT)
    gap, = late['summary']['coverage_gaps']
    assert gap == {'code': '603606', 'last_success': '2026-09-20T18:00:00+08:00',
                   'uncovered_from': '2026-09-20', 'uncovered_to': '2026-09-30'}
    assert late['summary']['closes']['603606']
    run_scan(conn, at='2026-10-31T18:00:00+08:00')
    report = scans.weekly(conn, at='2026-10-31T18:00:00+08:00')
    assert report['last_scan']['started_at'] == '2026-10-31T18:00:00+08:00'
    assert [c['gap'] for c in report['coverage']] == [None]
    assert report['coverage_gaps'] == [gap]
    assert report['open_events'] and all(e['review']['label'] for e in report['open_events'])


def _material():
    doc = sources.Document(**{k: BODY['document'][k] for k in ('code', 'name', 'title', 'period', 'announced', 'url')})
    return Material(code=RECORD['code'], name=RECORD['name'], doc=doc, pages={}, raw_pages={},
                    table=deepcopy(BODY['table']), market_date=BODY['market_date'], extra={'catalog': {'D0': doc.info()}})


def test_continuation_lists_events_in_catalog_with_financial_checks(conn):
    material = _material()
    half = BODY['sources']['D1']['document']
    events = [{'id': 1, 'code': '603606', 'title': half['title'], 'announced': half['announced'], 'url': half['url'],
               'kind': 'periodic'},
              {'id': 2, 'code': '603606', 'title': '东方电缆2026年第三季度报告', 'announced': '2026-10-29',
               'url': 'https://static.cninfo.com.cn/finalpage/2026-10-29/1225633509.PDF', 'kind': 'periodic'},
              {'id': 3, 'code': '603606', 'title': GOVERNANCE[1]['raw']['announcementTitle'], 'announced': '2026-11-07',
               'url': 'https://static.cninfo.com.cn/' + GOVERNANCE[1]['raw']['adjunctUrl'], 'kind': 'major_risk'}]
    listed = research.scan_events(conn, material, events)
    catalog = material.extra['catalog']
    assert [catalog[e['source']]['url'] for e in listed] == [e['url'] for e in events]
    assert catalog[listed[1]['source']]['period'] == '2026-09-30' and catalog[listed[2]['source']]['period'] == ''
    half_checks = listed[0]['financial_checks']
    assert (half_checks['period'], half_checks['compare']) == ('2026-06-30', '2025-06-30')
    assert {m['metric'] for m in half_checks['metrics']} == set(research.FINANCIAL_CHECKS)
    assert all(set(m['periods'].values()) == {'available'} for m in half_checks['metrics'])
    q3 = listed[1]['financial_checks']['metrics']
    assert all(m['periods']['2026-09-30'].startswith('财务表无该期数值') for m in q3)
    assert 'financial_checks' not in listed[2]
    material.extra['events'] = listed
    company = workspace.evidence_files(material)['company.md']
    assert all(e['source'] in company and e['url'] in company for e in listed)
    assert 'financial_checks' in company and 'read_disclosure' in research_mcp.author_prompt(material)['prompt']


def _event_snapshot(conn):
    from support.reports import MATERIAL

    material = deepcopy(MATERIAL)
    raw = next(i['raw'] for i in CapturedSources().items if i['code'] == '600519')
    doc = sources.announcement_document(raw, '600519')
    event = dict(id=1, code='600519', kind='major_risk', title=doc.title, url=doc.url, announced=doc.announced)
    material.extra['catalog'] = {'D0': material.doc.info()}
    material.extra['events'] = research.scan_events(conn, material, [event])
    assert material.extra['catalog']['D1']['period'] == ''
    material.extra['replay_start'] = material.replay_start()
    # An unrelated same-company search hit and a peer's periodic report were not accepted events.
    other = doc.info() | {'title': '其他临时公告', 'url': doc.url + '?other'}
    material.extra['catalog'].update(D2=other, D3=BODY['sources']['D1']['document'])
    material.extra['sources'] = {'D2': {'document': other, 'pages': {1: other['title']}, 'raw_pages': {}}}
    material.extra['read_pages'] = {'D2': [1]}
    return material


@pytest.mark.parametrize('disposition', ['included', 'immaterial', 'unable'])
def test_replay_can_read_only_the_bound_notice_or_leave_it_unread(scan_db, monkeypatch, disposition):
    from a_share_research import facts
    from scripts import replay_research

    material = _event_snapshot(scan_db)
    event, = material.extra['events']
    request = EventReviewRun(events=[report.event_context(event)])
    run = db.create_run(scan_db, material.code, status='done', **request.db_fields())
    if disposition == 'unable':
        # The old author read D1. Only its identity belongs to the next run.
        held = material.extra['catalog']['D1'] | {'sha256': 'b' * 64}
        material.extra['sources']['D1'] = {'document': held, 'pages': {1: event['title']}, 'raw_pages': {}}
        material.extra['read_pages']['D1'] = [1]
    db.save_material(scan_db, run, facts.pack_material(scan_db, material.snapshot()))
    fetched = []

    def fetch(doc):
        fetched.append(doc.url)
        doc.pages = doc.raw_pages = [doc.title]
        return doc

    def reviewed(session):
        assert not session.material.extra.get('read_pages') and not session.material.extra['sources']
        text = memos.TEXT
        if disposition != 'unable':
            result = session._call('read_disclosure', {'source': 'D1', 'count': 1})
            if result.is_error:
                pytest.fail(str(result.structured_content))
            session._call('record_read', {'path': disclosure_file('D1', 1)})
            if disposition == 'included':
                text += "## 公告\n公司已披露相关公告。[D1 p1 L1]\n"
        memos.reviewed(session, text, sources=[{'id': 'D1', 'disposition': disposition}])

    monkeypatch.setattr(sources, 'load', lambda doc: doc)
    monkeypatch.setattr(sources, 'fetch', fetch)
    monkeypatch.setattr(research.runner_process, 'run_research', reviewed)
    replay = replay_research.replay(scan_db, run)
    assert not research.scan_events(scan_db, material, [])
    row = scan_db.execute('SELECT u.replay_of, u.status, u.error, u.material, r.body FROM runs u '
                          'LEFT JOIN reports r ON r.run_id=u.id WHERE u.id=?', (replay,)).fetchone()
    assert (row['replay_of'], row['status']) == (run, 'done'), row['error']
    extra = facts.load_material(scan_db, row['material'])['data']['extra']
    assert set(extra['catalog']) == {'D0', 'D1'} and 'D2' not in extra['sources']
    body = json.loads(row['body'])
    assert body['events'][0]['evidence']['state'] == disposition
    assert body['sources']['D1']['read_pages'] == ([] if disposition == 'unable' else [1])
    if disposition == 'unable':
        assert not fetched and not extra['sources'] and extra['catalog']['D1']['sha256'] == 'b' * 64
    else:
        assert fetched == [event['url']]
        assert extra['tools'][0]['live']
        again = replay_research.replay(scan_db, replay)
        saved = scan_db.execute('SELECT status, material FROM runs WHERE id=?', (again,)).fetchone()
        assert saved['status'] == 'done' and fetched == [event['url']] * 2
        assert not facts.load_material(scan_db, saved['material'])['data']['extra']['tools'][0]['live']


@pytest.mark.parametrize('source', ['D2', 'D3'])
def test_replay_refuses_a_notice_bound_to_another_document(scan_db, source):
    from a_share_research.evidence import EvidenceError
    from scripts import replay_research

    material = _event_snapshot(scan_db)
    material.extra['events'][0]['source'] = source
    with pytest.raises(EvidenceError, match=source):
        replay_research.accepted(material.snapshot())


@pytest.mark.parametrize('conflict', ['search_hit', 'request', 'hash'])
def test_replay_cannot_replace_a_frozen_event_with_a_search_hit(scan_db, monkeypatch, conflict):
    from a_share_research.evidence import EvidenceError
    from scripts import replay_research

    material = _event_snapshot(scan_db)
    event, = material.extra['events']
    frozen = report.event_context(event)
    if conflict == 'request':
        frozen['url'] += '?other'
    request = EventReviewRun(events=[frozen])
    run = db.create_run(scan_db, material.code, status='done', **request.db_fields())
    other = material.extra['catalog']['D2']
    if conflict == 'search_hit':
        event.update(source='D2', title=other['title'], url=other['url'])
    elif conflict == 'hash':
        doc = material.extra['catalog']['D1']
        doc['sha256'] = 'b' * 64
        material.extra['sources']['D1'] = {'document': doc | {'sha256': 'a' * 64}, 'pages': {}, 'raw_pages': {}}
    db.save_material(scan_db, run, material.snapshot())
    monkeypatch.setattr(sources, 'load', lambda doc: pytest.fail('Unexpected PDF read'))
    before = scan_db.total_changes
    with pytest.raises(EvidenceError, match='公告|sha256'):
        replay_research.replay(scan_db, run)
    assert scan_db.total_changes == before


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
