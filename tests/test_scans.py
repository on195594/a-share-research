"""A4 offline replay: captured disclosures, saved reports, closes and SSE calendar.

Severity/correction/failure mutations below are explicitly adversarial changes to these
captures, not newly fabricated financial evidence or claims of live coverage.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime
import json
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from a_share_research import announcement_labels, api_keys, companies, db, disclosure_checks, market, overview, reading, research_queries, scans, service, stance, valuation
from a_share_research.tools import Context
from support.batches import groups
from support.continuation import insert_captured_report, BODY as CAPTURED_BODIES, load
from support.valuation import BODY, RECORD, assumptions
from support.scans import (
    ANNOUNCEMENTS,
    AT,
    DATA,
    DAYS,
    DISCLOSURES,
    CapturedSources,
    NO_RISK,
    captured_events,
    cite_in_card,
    citing,
    complete_cards_at,
    enqueue_scan,
    priced,
    run_scan,
)


def _hold_companies(conn, tmp_path, codes, *, price='1', occurred_at=AT):
    from decimal import Decimal
    from a_share_research.account import evidence
    from support import accounts
    from support.policy import bind_empty_ledger

    principal = api_keys.authenticate(conn, api_keys.create(conn, 'scan-holding'))
    bind_empty_ledger(conn, principal, tmp_path)
    directory = tmp_path / 'account-evidence'
    book = (conn, principal, directory, evidence.store(directory, b'Structural membership for scan replay'))
    unit = Decimal(str(price))
    trades = [accounts.buy(code=code, price=str(unit), occurred_at=occurred_at, broker_id=f'hold-{code}') for code in codes]
    positions = {code: 100 for code in codes}
    cash = str(Decimal('10000') - len(codes) * Decimal('100') * unit)
    receipt = accounts.submit(book, accounts.batch(book, events=trades, positions=positions, cash=cash))
    assert receipt['status'] == 'posted', receipt


def test_consensus_prefetch_error_is_not_an_announcement_failure(scan_db):
    load(scan_db, code='603606.SH')

    class FailedPrefetch(CapturedSources):
        def report_rc_window(self, as_of):
            raise RuntimeError('卖方预测频次超限')

    result = run_scan(scan_db, FailedPrefetch())
    assert result['status'] == 'done' and result['summary']['failures'] == []
    assert result['summary']['announcements_succeeded'] == ['603606']
    assert '频次超限' in result['summary']['consensus_prefetch']['reason']
    assert research_queries.ScanHistory(scan_db).announcements.get('603606') is None


@pytest.mark.parametrize(('index', 'expression'), [
    ('scans_observations', research_queries.ScanHistory.OBSERVATIONS),
    ('scans_label_calls', reading.SCAN_LABEL_CALLS),
])
def test_scan_readers_use_the_index_instead_of_every_summary(conn, index, expression):
    indexed, = conn.execute('SELECT sql FROM sqlite_master WHERE name=?', (index,)).fetchone()
    # SQLite falls back to parsing whole summaries, silently, unless the two expressions are the same.
    assert ''.join(expression.split()) in ''.join(indexed.split())


def test_label_failure_leaves_codes_for_the_next_lookback(conn):
    class FailedLabels(CapturedSources):
        def label_titles(self, scan_id, titles, record_call, *, active_profile):
            record_call({'step': 'announcement_label', 'error_kind': 'provider_error'})
            raise announcement_labels.LabelError('缺少标题编号 [2] 的标注')

    result = run_scan(conn, FailedLabels())
    summary = result['summary']
    assert result['status'] == 'done' and result['events'] == [] and summary['announcements_succeeded'] == []
    failed = [f for f in summary['failures'] if f['stage'] == 'announcements']
    assert failed and {f['code'] for f in failed} == {s['code'] for s in summary['scope']}
    assert {f['reason'] for f in failed} == {'公告标题标注失败：缺少标题编号 [2] 的标注'}
    assert summary['label_calls'] == [{'step': 'announcement_label', 'error_kind': 'provider_error'}]
    # One deduplicated batch per scan; the same model labels drive every company's events.
    source = CapturedSources()
    assert run_scan(conn, source)['summary']['announcements_succeeded']
    assert len(source.labelled) == 1 and source.labelled[0] == sorted(set(source.labelled[0]))


@pytest.mark.parametrize(('completed_at', 'cites', 'action', 'status', 'count'), [
    ('2026-10-30T00:00:00+08:00', True, 'covered', '有效', 0),
    # A newer report that never read the announcement does not cover it.
    ('2026-10-30T00:00:00+08:00', False, 'queued_review', '待复核', 1),
    ('2026-10-29T23:59:59+08:00', False, 'queued_review', '待复核', 1),
])
def test_disclosure_is_covered_only_when_newer_card_cites_it(scan_db, completed_at, cites, action, status, count):
    conn = scan_db
    load(conn, code='603606.SH')
    complete_cards_at(conn, at=completed_at)
    priced(conn)
    source = CapturedSources([i for i in ANNOUNCEMENTS
                              if i['code'] == '603606' and i.get('period') == '2026-09-30'])
    if cites:
        cite_in_card(conn, '603606', captured_events(source, '603606'))
    before = research_queries.company_card(conn, '603606')
    runs_before = conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
    result = run_scan(conn, source)
    assert result['status'] == 'done' and not result['summary']['failures']
    assert len(result['events']) == 1
    event = result['events'][0]
    assert event['announced'] == '2026-10-29'
    assert event['action'] == action
    assert len(result['summary']['queued_runs']) == count
    assert conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == runs_before + count
    assert event['run_id'] == (result['summary']['queued_runs'][0] if count else None)
    card = research_queries.company_card(conn, '603606')
    assert card['report_id'] == before['report_id']
    assert card['completed_at'] == completed_at
    assert card['status'] == status
    assert [e['id'] for e in card['pending_events']] == ([event['id']] if count else [])
    if count:
        assert card['pending_events'][0]['review']['state'] == 'researching'
    assert any(n['reason'] == 'pending_review' for n in result['notify']) == bool(count)


def test_duplicate_scan_is_idempotent_and_request_freezes_public_events(scan_db):
    conn = scan_db
    load(conn, code='603606.SH')
    complete_cards_at(conn)
    priced(conn)
    scan_id = enqueue_scan(conn)
    assert enqueue_scan(conn) == scan_id
    source = CapturedSources()
    scans.execute(conn, scan_id, source=source, at=AT)
    first = scans.view(conn, scan_id)
    assert first['status'] == 'done' and not first['summary']['failures']
    assert len(first['events']) == 4 and len(first['summary']['queued_runs']) == 1
    run_id = first['summary']['queued_runs'][0]
    request = conn.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
    assert request['request_id'] == f'scan-{scan_id}-603606'
    frozen = json.loads(request['request'])
    assert request['intent'] == 'event_review'
    assert frozen == {'events': [scans.event_context(e) for e in sorted(first['events'], key=lambda e: e['id'])]}
    # Only public announcement identity is frozen: no severity, action, A4b outcome or account data.
    assert all(set(e) == {'id', 'code', 'title', 'announced', 'url', 'kind'} for e in frozen['events'])
    assert {e['run_id'] for e in scans.events(conn)} == {run_id}
    card = research_queries.company_card(conn, '603606')
    assert card['status'] == '待复核' and len(card['pending_events']) == 4
    assert card['current']['current_zone'] == valuation.at(priced(conn)['valuation_calc'], 36.03, '2026-10-26')['zone']
    rolled = valuation.at(priced(conn)['valuation_calc'], 36.03, '2026-10-26')
    calc = priced(conn)['valuation_calc']
    assert card['current']['valuation'] == rolled | {
        'boundary': stance.on_boundary(rolled),
        'flip_distance': stance.flip_distance({**calc, **rolled, 'market_cap': calc['market_cap'] * rolled['close'] / calc['close']}),
    }
    assert card['current']['note'] == '待复核，区间暂停解读'
    assert any(n['reason'] == 'pending_review' for n in first['notify'])
    second = run_scan(conn, source, '2026-10-31T18:00:00+08:00')
    assert second['events'] == [] and second['summary']['queued_runs'] == [] and not second['notify']
    assert len(scans.events(conn)) == 4
    assert source.windows == [('603606', 30), ('603606', 3)]
    # Database-level identity protects every writer, not only this scanner's SELECT path.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute('INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) '
                     'SELECT scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action FROM scan_events LIMIT 1')


@pytest.mark.parametrize('deviated_first', [False, True])
def test_severity_order_daily_budget_backlog_and_shanghai_date(conn, deviated_first):
    # Use real company identities/reports and mutate event severity only, never financial inputs.
    records = json.loads((DATA / 'continuation-records.json').read_text())['records']
    codes = sorted({r['report']['code'][:6] for r in records})
    complete_cards_at(conn, codes)
    scan_id = enqueue_scan(conn)
    base = scans.normalize_announcements([ANNOUNCEMENTS[0]['raw']], ANNOUNCEMENTS[0]['code'], NO_RISK)[0]
    for code in codes:
        conn.execute('INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) '
                     "VALUES (?,?,?,?,?,?,?,?,?,'deferred')", (scan_id, code, base['doc_key'], base['title'], base['announced'],
                       base['url'], base['kind'], 3 if code == codes[-1] else 2, AT))
    ordered = scans.review_order(scans.events(conn), scan_id)
    assert ordered[0] == codes[-1]
    # Consume four slots with four recorded event→run relationships in this day's ledger.
    original = scans.events(conn)[0]
    for i in range(4):
        run = service.submit(conn, original['code'], f'scan-budget-{i}')
        # Finished runs still count toward the day; an active run would defer the company instead.
        db.update_run(conn, run, created_at='2026-10-30T00:00:01+08:00', status='failed')
        conn.execute('INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action,run_id) '
                     "VALUES (?,?,?,?,?,?,?,?,?,'queued_review',?)", (scan_id, original['code'], original['doc_key'] + str(i),
                       original['title'], original['announced'], original['url'], original['kind'], 2, AT, run))
    expected = codes[-1]
    if deviated_first:
        # Explicit cross-company storage variant of the captured 603960 forecast
        # and report 156 threshold, only testing queue priority (not performance).
        expected = codes[1]
        report_id = research_queries.company_card(conn, expected)['report_id']
        item = deepcopy(DISCLOSURES['reports'][2]['checkpoints'][0]['forecast'])
        item.update(period='2025-12-31', ref='checkpoints[0]', kind='forecast')
        observation = disclosure_checks.normalize_forecast(DISCLOSURES['tushare']['forecast']['603960.SH'], '603960')[0]
        check = disclosure_checks.judge(item, observation)
        assert check['outcome'] == 'deviated'
        conn.execute('INSERT INTO disclosure_checks(code,report_id,item_ref,kind,metric,period,source,source_identity,'
                     'announced,outcome,direction,checked_at,observed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (expected, report_id, *[check[k] for k in ('ref', 'kind', 'metric', 'period', 'source', 'identity',
                                                               'announced', 'outcome', 'direction')], AT,
                      json.dumps(check['observed'])))
        assert scans.review_order(scans.events(conn), scan_id, {expected})[0] == expected
    queued = scans._dispatch(conn, scan_id, AT, set(codes))
    assert len(queued) == 1
    assert conn.execute('SELECT code FROM runs WHERE id=?', (queued[0],)).fetchone()[0] == expected
    assert scans._dispatch(conn, scan_id, AT, set(codes)) == []
    # UTC 16:00 is the start of the next Shanghai day.
    assert len(scans._dispatch(conn, scan_id, '2026-10-30T16:00:00+00:00', set(codes))) == 2
    old = original | {'scan_id': scan_id - 1, 'detected_at': '2026-10-29T18:00:00+08:00'}
    fresh = original | {'code': codes[-1], 'severity': 3}
    assert scans.review_order([fresh, old], scan_id)[0] == old['code']


@pytest.mark.parametrize(('slots', 'case'), [
    (5, 'today'), (1, 'today'), (0, 'today'), (5, 'old-lookback'),
    (5, 'weekend'), (1, 'same-day-rescan'), (1, 'seen-before'), (5, 'two-risks'), (1, 'two-risks'),
])
def test_dispatch_reserves_a_slot_for_a_new_major_risk(conn, tmp_path, slots, case):
    ordinary = ['000651', '000963', '002050', '600519', '600900']
    risk_code = '603606'
    records = json.loads((DATA / 'hypotheses_v3.json').read_text())['reports']
    for code in ('000963', '002050', '600900'):
        report = next(r for r in reversed(records) if r['code'][:6] == code and r['passed'])
        run = service.submit(conn, code, f'backlog-card-{code}')
        insert_captured_report(conn, run, report['code'], report['name'], report['period'], True, report['verdict'],
                       json.loads(report['body']))
        db.update_run(conn, run, status='done')
    complete_cards_at(conn, [*ordinary, risk_code])
    _hold_companies(conn, tmp_path, [*ordinary, risk_code])
    # Seed an older deferred queue, as if the day's budget had been used. The
    # captured announcement is reused only as a queue row, not as company evidence.
    at = '2026-11-02T08:30:00+00:00'  # Monday in Shanghai
    prior_at = '2026-11-02T00:30:00+08:00' if case == 'same-day-rescan' else AT  # Friday
    source = CapturedSources([])
    prior_close = {risk_code: scans.normalize_close(source.valuation(risk_code), risk_code, prior_at)}
    prior = enqueue_scan(conn)
    summary = {'closes': prior_close if case in ('weekend', 'same-day-rescan', 'seen-before') else {},
               'last_extreme_zones': {}}
    conn.execute("UPDATE scans SET status='done',started_at=?,summary=? WHERE id=?", (prior_at, json.dumps(summary), prior))
    base = scans.normalize_announcements([ANNOUNCEMENTS[0]['raw']], '600900', NO_RISK)[0]

    def seed(code, key, event, run=None, *, scan=prior, detected_at=prior_at):
        conn.execute('INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action,run_id) '
                     'VALUES (?,?,?,?,?,?,?,?,?,?,?)', (scan, code, key, event['title'], event['announced'], event['url'],
                         event['kind'], event['severity'], detected_at, 'queued_review' if run else 'deferred', run))

    for code in ordinary:
        detected_at = prior_at if code == ordinary[0] else prior_at.replace(':00+08:00', ':01+08:00')
        seed(code, base['doc_key'], base, detected_at=detected_at)
    # These five-or-fewer finished runs count on Monday in Shanghai, Sunday UTC.
    for i in range(5 - slots):
        run = service.submit(conn, ordinary[0], f'used-slot-{i}')
        db.update_run(conn, run, status='failed', created_at='2026-11-01T16:00:01+00:00')
        seed(ordinary[0], f'used-slot-{i}', base, run)

    risks = [risk_code, ordinary[1]] if case == 'two-risks' else [risk_code]
    disclosed = {'weekend': '2026-11-01', 'old-lookback': '2026-10-29', 'seen-before': '2026-10-31'}
    published = datetime.fromisoformat(disclosed.get(case, '2026-11-02') + 'T00:15:00+08:00')
    for code in risks:
        item = deepcopy(next(i for i in ANNOUNCEMENTS if i['code'] == code))
        raw = item['raw']
        raw['announcementTitle'] += '（问询函）'  # Test-only severity and release date mutations.
        raw['announcementTime'] = int(published.timestamp() * 1000)
        source.items.append(item)
    if case == 'seen-before':
        [event] = captured_events(source, risk_code)
        failed = enqueue_scan(conn)
        conn.execute("UPDATE scans SET status='failed' WHERE id=?", (failed,))
        seed(risk_code, event['doc_key'], event, scan=failed, detected_at=published.isoformat())

    result = run_scan(conn, source, at)
    assert result['status'] == 'done', result['error']
    assert {e['code'] for e in result['events'] if (e['kind'], e['severity']) == ('major_risk', 3)} == (
        set() if case == 'seen-before' else set(risks))
    queued = [conn.execute('SELECT code FROM runs WHERE id=?', (run,)).fetchone()['code']
              for run in result['summary']['queued_runs']]
    expected = ordinary[:slots]
    if slots and case not in ('old-lookback', 'seen-before') and not set(expected).intersection(risks):
        expected[-1] = ordinary[1] if case == 'two-risks' else risk_code
    assert queued == expected
    assert {e['code'] for e in result['summary']['backlog']} == set([*ordinary, risk_code]) - set(expected)


# Titles and form codes as cninfo returned them on 2026-12-26.
@pytest.mark.parametrize(('title', 'types', 'label', 'expected'), [
    ('2026年第三季度报告', '01010501||01010503||010113||010307', 'none', ('periodic', 2)),
    ('长江电力2025年度业绩快报公告', '01010503||010113||012111', 'none', ('forecast', 2)),
    ('长江电力2025年度业绩快报公告', '01010503||010113||012111', 'impairment', ('forecast', 2)),
    ('2026年半年度报告摘要', '01010503||010113||010303', 'none', None),
    ('年报信息披露重大差错责任追究制度（2026年10月）', '01010503||010112||013199', 'none', None),
    ('关于延期披露2025年度报告及2026年第一季度报告的公告', '01010503||010112||012399', 'none', None),
    ('道通科技关于2025年年度报告信息披露监管问询函的回复公告', '01010503||010123||012399', 'inquiry_reply', ('major_risk', 2)),
])
def test_disclosure_form_comes_from_cninfo_not_from_words_in_the_title(title, types, label, expected):
    assert scans.classify(title, set(types.split('||')), label) == expected


def test_announcement_without_a_form_code_stops_the_company():
    raw = ANNOUNCEMENTS[0]['raw'] | {'announcementType': None}
    with pytest.raises(companies.SourceError, match='巨潮类型'):
        scans.normalize_announcements([raw], '600900', NO_RISK)


def test_notify_rules_cooldown_holidays_and_major_risk_exemption(conn):
    card = research_queries.company_card(conn, '603606')
    before = card | {'current': {'current_zone': '中性区'}}
    after = card | {'status': '待复核', 'current': {'current_zone': '测算支持区'}}
    event = scans.normalize_announcements([ANNOUNCEMENTS[0]['raw']], '600900', NO_RISK)[0]
    event = event | {'id': 1, 'kind': 'major_risk', 'severity': 3}  # Severity mutation, not a captured risk assertion.
    reasons = scans.notification_reasons(before, after, [event], [{'id': 1, 'status': 'failed', 'error': '复核失败'}])
    assert {n['reason'] for n in reasons} == {'major_risk', 'pending_review', 'current_zone_changed', 'review_failed'}
    # Severity 2 risks wait for their review outcome.
    assert 'major_risk' not in {n['reason'] for n in scans.notification_reasons(before, after, [event | {'severity': 2}], [])}
    for reason in reasons:
        item = reason | {'code': '603606'}
        history = [item | {'notified_at': '2026-09-30T18:00:00+08:00'}]
        assert scans.allow_notification(item, history, '2026-10-01T18:00:00+08:00', DAYS) == bool(item.get('bypass_cooldown'))
        if not item.get('bypass_cooldown'):
            assert not scans.allow_notification(item, history, '2026-10-09T18:00:00+08:00', DAYS)
            assert scans.allow_notification(item, history, '2026-10-16T18:00:00+08:00', DAYS)
    item = next(r for r in reasons if r['reason'] == 'current_zone_changed') | {'code': '603606'}
    history = [item | {'notified_at': AT}]
    reverse = item | {'from_zone': item['to_zone'], 'to_zone': item['from_zone']}
    assert not scans.allow_notification(reverse, history, AT, DAYS)
    assert scans.notification_reasons(before, before, [], []) == []


def test_scan_failure_recovery_and_unknown_scan(conn):
    scan_id = enqueue_scan(conn)
    conn.execute("UPDATE scans SET status='running' WHERE id=?", (scan_id,))
    scans.recover(conn)
    assert scans.view(conn, scan_id)['status'] == 'failed'
    with pytest.raises(service.RequestError) as exc:
        scans.view(conn, scan_id + 100)
    assert exc.value.status == 404
    scan_id = enqueue_scan(conn)
    with pytest.raises(sqlite3.OperationalError, match='malformed JSON'):  # The observations index parses every write.
        conn.execute("UPDATE scans SET summary='invalid' WHERE id=?", (scan_id - 1,))
    # A saved scan summary of the wrong shape prevents reconstruction of scan history.
    conn.execute("UPDATE scans SET summary='[]' WHERE id=?", (scan_id - 1,))
    scans.execute(conn, scan_id, source=CapturedSources(), at=AT)
    assert scans.view(conn, scan_id)['status'] == 'failed'
    assert scans.view(conn, scan_id)['error']


def _assistant_mcp(conn, path, mcp_app):
    from support.mcp import ORIGIN

    token = api_keys.create(conn, 'hermes-scans')
    return TestClient(mcp_app(path), base_url=ORIGIN), token


def test_owner_and_assistant_weekly_read_holdings_and_blind_scope_excludes_them(web, bound_book, tmp_path,
                                                                                mcp_app):
    from support.mcp import tool_data

    blind = scans.scan_scope(web.conn, include_holdings=False)
    with TestClient(web.app, base_url=web.settings.base_url) as client:
        assert client.post('/auth/dev', headers={'Origin': web.settings.base_url}, follow_redirects=False).status_code == 303
        owner = client.get('/scans/weekly').json()
    tools, token = _assistant_mcp(web.conn, tmp_path / 'app.db', mcp_app)
    with tools:
        assistant = tool_data(tools, token, 'research_scan_weekly', {'compact': False})['data']
    assert all('holding' not in item['origins'] for item in blind)
    for view in (owner, assistant):
        assert {item['code'] for item in view['scan_scope'] if 'holding' in item['origins']} == {'600001'}


def test_judgment_change_is_notified_once_and_weekly_counts_current_agenda(scan_db, tmp_path):
    conn = scan_db
    load(conn, code='603606.SH')
    complete_cards_at(conn)
    _hold_companies(conn, tmp_path, ['603606'])
    first = run_scan(conn)
    run_id = first['summary']['queued_runs'][0]
    body = deepcopy(BODY)
    body['checkpoints'] = deepcopy(CAPTURED_BODIES[39]['checkpoints'])
    body['valuation_calc'] = valuation.compute(assumptions(), body['table'], body['market_date'])
    body = citing(body, first['events'])
    insert_captured_report(conn, run_id, RECORD['code'], RECORD['name'], RECORD['period'], True, RECORD['verdict'], body)
    db.update_run(conn, run_id, status='done', finished_at='2026-10-31T10:00:00+08:00')
    second = run_scan(conn, at='2026-10-31T18:00:00+08:00')
    notice = next(n for n in second['notify'] if n['reason'] == 'judgment_changed')
    assert notice['change']['before']['zone'] is None
    assert notice['change']['after']['zone'] == body['valuation_calc']['zone']
    assert notice['card']['status'] == '有效'
    assert notice['latencies'] and notice['path'] == '/stock/603606'
    third = run_scan(conn, at='2026-11-01T18:00:00+08:00')
    assert not third['notify']
    weekly = scans.weekly(conn, at='2026-11-01T18:00:00+08:00')
    assert weekly['status_distribution'] == {'有效': 1}
    assert weekly['checkpoint_count'] == len(body['checkpoints'])
    assert weekly['forecast_count'] == sum(bool(c.get('forecast')) for c in body['checkpoints'])
    assert not weekly['backlog'] and not weekly['failures']


def test_truncated_directory_does_not_silently_succeed(conn):
    class TruncatedCapture(CapturedSources):
        def announcements(self, code, days):
            rows, coverage = super().announcements(code, days)
            return rows, coverage | {'truncated': True}

    result = run_scan(conn, TruncatedCapture())
    assert result['summary']['failures'][0]['reason'] == '公告目录分页截断，不能确认扫描完整'
    assert result['events'] == [] and not result['summary']['queued_runs']


def test_disclosures_network_boundary_and_periodic_versions(monkeypatch):
    import pandas as pd
    from a_share_research import market, material, sources
    from support.financials import CAPTURES, frames

    captured = deepcopy(CAPTURES['000858'])
    fin = frames(captured)
    periods = ['2025-12-31', '2025-09-30']
    calls = []
    sentinel = object()

    def query(client, api, **params):
        assert client is sentinel
        calls.append((api, params))
        # No 000858 forecast/express is captured. Empty results model provider lag;
        # financial statements are replayed from the existing real captures.
        return fin['income'].copy() if api == 'income' else pd.DataFrame()

    monkeypatch.setattr(market, 'client', lambda: sentinel)
    monkeypatch.setattr(market, 'query', query)
    monkeypatch.setattr(sources, 'financials', lambda code: frames(captured) if code == '000858' else None)
    raw = scans.MarketSources().disclosures('000858', periods)
    assert calls == [(api, {'ts_code': '000858.SZ', 'period': period})
                     for api in ('forecast', 'express') for period in ('20251231', '20250930')] + [
                         ('income', {'ts_code': '000858.SZ', 'report_type': '1'})]
    observations = disclosure_checks.normalize_periodic(raw['periodic'], '000858')
    assert observations
    table = material.financial_table(fin, {})
    for observation in observations:
        assert observation['period'] in periods
        for metric, bounds in observation['values'].items():
            row = next(r for r in table if r['id'] == metric)
            if reason := row.get('unavailable', {}).get(observation['period']):
                assert bounds == {'low': None, 'high': None, 'reason': reason}
            elif observation['period'] not in row['exact_values']:
                # The capture predates a column the table now reads (e.g. parent equity).
                assert bounds == {'low': None, 'high': None, 'reason': '已取得该期报表，但目标字段缺失'}
            else:
                assert str(bounds['low']) == row['exact_values'][observation['period']]
    with pytest.raises(companies.SourceError, match='其他公司'):
        disclosure_checks.normalize_periodic(raw['periodic'], '603960')
    # Explicit announcement-date correction variant must produce a new version
    # without changing the captured exact table values.
    revised = deepcopy(raw['periodic'])
    revised[0]['row']['f_ann_date'] = '2026-11-16'
    original = disclosure_checks.normalize_periodic(raw['periodic'][:1], '000858')[0]
    changed = disclosure_checks.normalize_periodic(revised[:1], '000858')[0]
    assert changed['identity'] != original['identity'] and changed['announced'] == '2026-11-16'
    assert changed['values'] == original['values']


def test_wide_scope_adds_card_companies_and_ignores_tracked_batch_members(conn):
    # Batch rows are minimal variants; codes are captured fixture companies.
    for status, frozen, codes in (('tracking', '2026-10-23T20:00:00+08:00', ['000963.SZ']),
                                  ('closed', '2026-09-01T20:00:00+08:00', ['600900.SH']),
                                  ('tracking', AT, ['603606.SH'])):
        conn.execute("INSERT INTO batches(status,created_at,rule,groups,frozen_at) VALUES (?,?,'{}',?,?)",
                     (status, frozen, json.dumps(groups([], l5=codes)), frozen))
    assert {s['code']: s['origin'] for s in scans.scan_scope(conn)} == {
        '603606': 'card', '000651': 'card', '600519': 'card'}
    assert set(research_queries.blind_card_codes(conn)) == {'603606', '000651', '600519'}
    result = run_scan(conn, CapturedSources([]))
    assert {s['code'] for s in result['summary']['scope']} == {'603606', '000651', '600519'}
    # 000651 has no captured close: the gap is a recorded failure, not silence.
    assert {(f['code'], f['stage']) for f in result['summary']['failures']} == {('000651', 'valuation')}
    assert {s['origin'] for s in scans.weekly(conn)['scan_scope']} == {'card'}


def test_unverifiable_holding_scope_keeps_scanning_blind_cards(bound_book):
    _, conn, *_ = bound_book
    # A cost book that no longer matches its journal replay leaves the holding scope unverified.
    conn.execute("UPDATE account_books SET cost_projection=json_set(cost_projection,'$.cycles[0].cost_price','999')")
    load(conn, code='603606.SH')
    # Check the current scope before a scan can contribute any historical failures.
    weekly = scans.weekly(conn, at=AT)
    assert weekly['scan_scope'] == [{'code': '603606', 'origin': 'card', 'origins': ['card']}]
    assert [item['stage'] for item in weekly['failures']] == ['holding_scope']
    assert scans.weekly(conn, at=AT, compact=True)['failures'] == weekly['failures']
    assert [item['code'] for item in scans.scan_scope(conn, include_holdings=False)] == ['603606']

    result = run_scan(conn)
    assert result['status'] == 'done'
    assert [s['code'] for s in result['summary']['scope']] == ['603606']
    assert result['summary']['announcements_succeeded'] == ['603606']
    assert any(item['stage'] == 'holding_scope' for item in result['summary']['failures'])


def test_no_card_disclosure_closes_only_after_a_formal_report_cites_it(conn, tmp_path):
    code = '603606'
    # Replay the captured Q3 filing while the company's existing reports are unavailable.
    conn.execute("UPDATE runs SET status='failed' WHERE company_key=?", (code,))
    _hold_companies(conn, tmp_path, [code])
    source = CapturedSources([i for i in ANNOUNCEMENTS if i['code'] == code and i.get('period') == '2026-09-30'])
    event, = run_scan(conn, source)['events']
    assert event['action'] == 'no_card'

    run = service.submit(conn, code, 'after-no-card')
    insert_captured_report(conn, run, RECORD['code'], RECORD['name'], RECORD['period'], True, RECORD['verdict'], BODY)
    db.update_run(conn, run, status='done', finished_at='2026-11-01T10:00:00+08:00')
    before, = overview.company_overview(conn, code)['announcements']
    assert before['unresolved']
    cite_in_card(conn, code, [event])
    after, = overview.company_overview(conn, code)['announcements']
    assert not after['unresolved']
    assert after['action'] == 'no_card' and after['review']['state'] == 'included'
    assert after['path'] == f"/reports/{after['review']['report_id']}"


@pytest.fixture
def scan_event(conn):
    document = BODY['document']
    scan = enqueue_scan(conn)
    conn.execute(
        'INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) '
        "VALUES (?,?,?,?,?,?,'periodic',2,?,'deferred')",
        (scan, RECORD['code'][:6], document['sha256'], document['title'], document['announced'],
         document['url'], document['retrieved_at']))
    return scan


REQUESTER = 'key:1'


def test_concurrent_requests_and_restart_recover_a_completed_scan(tmp_path):
    path = tmp_path / 'concurrent.db'
    initial = db.migrate_database(path)
    initial.close()
    barrier = threading.Barrier(2)

    def submit(_):
        connection = db.migrate_database(path)
        try:
            barrier.wait(timeout=10)
            return scans.submit_request(connection, REQUESTER, 'lost-response')
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(submit, range(2)))
    assert ids[0] == ids[1]
    connection = db.migrate_database(path)
    connection.execute("UPDATE scans SET status='done',finished_at=? WHERE id=?", (db.now(), ids[0]))
    connection.close()
    # A new connection represents the next client invocation after the response was lost.
    recovered = db.migrate_database(path)
    try:
        assert scans.submit_request(recovered, REQUESTER, 'lost-response') == ids[0]
        assert recovered.execute('SELECT count(*) FROM scans').fetchone()[0] == 1
        assert recovered.execute('SELECT count(*) FROM scan_requests').fetchone()[0] == 1
    finally:
        recovered.close()


@pytest.fixture
def tools(tmp_path, mcp_app):
    """Account-enabled /mcp on a fresh database; each `open_client()` is a new process-level client."""
    from support.mcp import ORIGIN

    path = tmp_path / 'app.db'
    connection = db.migrate_database(path)
    token = api_keys.create(connection, 'hermes-resume-test')

    def open_client():
        return TestClient(mcp_app(path), base_url=ORIGIN)

    try:
        yield connection, token, open_client
    finally:
        connection.close()


def test_retry_after_lost_response_resumes_with_same_credential_and_rejects_bad_requests(tools):
    from support.mcp import rpc, tool_data, tool_error

    connection, token, open_client = tools
    key = 'durable-http'
    args = {'request_id': key}
    with open_client() as client:
        # Deliberately discard the first response; the server has committed the request.
        rpc(client, token, 'tools/call', {'name': 'research_scan_request', 'arguments': args}).close()
    row = connection.execute('SELECT scan_id FROM scan_requests WHERE request_id=?', (key,)).fetchone()
    assert row is not None
    original = row[0]
    connection.execute("UPDATE scans SET status='done',finished_at=? WHERE id=?", (db.now(), original))
    # A fresh client has only its stable credential and persisted request key, even after another scan starts.
    with open_client() as retry:
        assert enqueue_scan(connection) != original
        resumed = tool_data(retry, token, 'research_scan_request', args)['data']
        assert (resumed['scan_id'], resumed['request_id'], resumed['status'], resumed['path']) == (
            original, key, 'done', f'/scans/{original}')
        for bad in ('bad key', 'bad\n', 'x' * 129):
            refused = tool_error(retry, token, 'research_scan_request', {'request_id': bad})
            assert refused['code'] == 'invalid_arguments' and 'request_id' in refused['message']
    mapping, = connection.execute('SELECT requester,scan_id FROM scan_requests WHERE request_id=?', (key,))
    assert tuple(mapping) == (f'key:{api_keys.authenticate(connection, token).key_id}', original)


class LabelReplay(CapturedSources):
    """Keep real title batching and accounting while replaying the captured public sources."""

    label_titles = staticmethod(announcement_labels.label)


def _label_batch(session, *, tokens=8, started='2026-11-01T00:00:02+08:00'):
    model = session.active_profile.profile.stage_model('announcement_label')
    ref = {'model': model.model, 'provider': model.provider}
    session._record({
        'step': 'announcement_label', 'seconds': 2.5, 'stop_reason': 'toolUse' if tokens else 'error',
        'identity': {'requested': ref, 'actual': ref, 'pi_version': '1.11.0',
                     'request_started_at': started},
        'usage': {'input': tokens, 'output': 4, 'cacheRead': 3, 'cost': {'total': 0.01}} if tokens else None,
        'error_kind': None if tokens else 'timeout',
    })
    if tokens:
        session._submit({'labels': [
            {'id': i, 'label': 'regulatory_action' if '问询函' in title else 'none'}
            for i, title in enumerate(session.titles, 1)]})


def test_scheduled_scan_pins_models_before_collection_and_delivers_alerts(
    scan_db, tmp_path, monkeypatch,
):
    from a_share_research import model_profile, runner_process, worker
    from a_share_research.tools import scheduling
    from support.policy import bind_empty_ledger, scoped_parameters
    from a_share_research.policy import registry as policy_registry

    db_path = tmp_path / 'scans.db'
    load(scan_db, code='603606.SH')
    load(scan_db, code='600519.SH')
    complete_cards_at(scan_db, ('603606', '600519'))
    priced(scan_db)

    override = db.DATA / 'models.json'
    override.parent.mkdir(parents=True, exist_ok=True)
    label_v1 = model_profile.PROFILE.roles['author'].model_dump() | {
        'provider': 'openai', 'model': 'scan-label-v1', 'reasoning': 'low', 'max_tokens': 4096,
    }
    label_v2 = label_v1 | {'model': 'scan-label-v2'}
    raw_v1 = json.dumps({'announcement_label': label_v1}).encode('utf-8')
    raw_v2 = json.dumps({'announcement_label': label_v2}).encode('utf-8')

    # 1. Schedule the closing run's scan -> status='queued'; hot-swapping before claim succeeds and takes effect.
    token = api_keys.create(scan_db, 'scan-claim-assistant')
    principal = api_keys.authenticate(scan_db, token)
    owner = api_keys.authenticate(scan_db, api_keys.create(scan_db, 'scan-claim-owner', role='owner'))
    manifest = policy_registry.register(scan_db, scoped_parameters())
    policy_registry.activate(scan_db, manifest['identity'], expected_id=0, request_id='act-1', reason='test')
    bind_empty_ledger(scan_db, owner, tmp_path)

    monkeypatch.setattr(db, 'now', lambda: AT[:10] + 'T21:00:00+08:00')
    model_profile.publish_override_locked(scan_db, raw_v1, target=override)
    ctx = Context(connection=scan_db, principal=principal, database=db_path)
    scheduled = scheduling.run(ctx, 'closing', AT[:10])
    assert scheduled['status'] == 'running' and scheduled['scan_id'] is not None
    scan_id = scheduled['scan_id']
    assert scan_db.execute('SELECT status FROM scans WHERE id=?', (scan_id,)).fetchone()[0] == 'queued'

    # While still queued, switching to v2 is allowed and becomes the profile claimed by the worker.
    claimed_active = model_profile.publish_override_locked(scan_db, raw_v2, target=override)
    assert claimed_active.profile.stage_model('announcement_label').model == 'scan-label-v2'

    items = [deepcopy(i) for i in ANNOUNCEMENTS if i['code'] in ('603606', '600519')][:3]
    items[0]['raw']['announcementTitle'] += '（问询函）'
    monkeypatch.setattr(announcement_labels, 'BATCH_SIZE', 2)
    observed = []

    class SwitchDuringCollection(LabelReplay):
        def announcements(self, code, days):
            from contextlib import closing

            assert not scan_db.in_transaction
            with closing(db.open(db_path)) as other:
                with pytest.raises(model_profile.InFlightTaskError, match='披露扫描'):
                    model_profile.publish_override_locked(other, raw_v1, target=override)
            # An out-of-band edit after claim must not affect either batch.
            override.write_bytes(raw_v1)
            return super().announcements(code, days)

    def run(session):
        observed.append(session.active_profile.sha256)
        _label_batch(session)

    monkeypatch.setattr(scans, 'MarketSources', lambda: SwitchDuringCollection(items))
    monkeypatch.setattr(runner_process, 'run_fast', run)
    assert worker.run_once(scan_db, 'slow')
    view = scans.view(scan_db, scan_id)
    assert view['status'] == 'done' and not view['summary']['failures']
    assert observed == [claimed_active.sha256] * 2
    assert view['summary']['model_profile']['announcement_label'] == label_v2
    assert all(c['identity']['profile_sha256'] == claimed_active.sha256 for c in view['summary']['label_calls'])
    assert any(n['reason'] == 'major_risk' for n in view['notify'])
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date.fromisoformat('2026-10-29')})
    # The review it queued is given an hour; its result then belongs to the next message.
    assert scheduling.run(ctx, 'closing', AT[:10])['status'] == 'running'
    monkeypatch.setattr(db, 'now', lambda: AT[:10] + 'T22:01:00+08:00')
    delivered = scheduling.run(ctx, 'closing', AT[:10])
    # AT is no trading day here, so the message carries the disclosures alone.
    assert delivered['status'] == 'ready' and '发现风险公告' in delivered['text'] and '自动复核尚未完成' in delivered['text'] and '决定' not in delivered['text']
