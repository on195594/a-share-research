"""A4 offline replay: captured disclosures, saved reports, closes and SSE calendar.

Severity/correction/failure mutations below are explicitly adversarial changes to these
captures, not newly fabricated financial evidence or claims of live coverage.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from a_share_research import announcement_labels, api_keys, companies, db, disclosure_checks, overview, research_queries, scans, service, stance, valuation
from a_share_research.tools import Context
from a_share_research.tools.registry import invoke
from support.batches import groups
from support.continuation import insert_captured_report, BODY as CAPTURED_BODIES, load
from support.valuation import BODY, RECORD, STORED, assumptions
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
    replay_disclosure,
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


def test_consensus_prefetch_runs_with_empty_scope(scan_db, monkeypatch):
    from support.market_replay import DailyReports

    from a_share_research import market
    pro = DailyReports()
    monkeypatch.setattr(market, 'client', lambda: pro)
    monkeypatch.setenv('TUSHARE_TOKEN', 'captured-response-only')
    monkeypatch.delenv('TUSHARE_CACHE', raising=False)
    monkeypatch.setenv('REPORT_RC_DAILY_BUDGET', '1')

    class Prefetch(CapturedSources):
        def report_rc_window(self, as_of):
            return scans.MarketSources().report_rc_window(as_of)

    result = run_scan(scan_db, Prefetch(), at='2026-08-27T18:00:00+08:00')
    prefetch = result['summary']['consensus_prefetch']
    assert prefetch['covered'] == 1 and len(prefetch['missing']) == prefetch['trading_days'] - 1
    assert '预算' in prefetch['reason']
    assert result['status'] == 'done' and result['summary']['failures'] == []
    assert result['summary']['scope'] == []
    assert research_queries.ScanHistory(scan_db, fields=('failures', 'scope', 'announcements_succeeded')).announcements.get('603606') is None


def test_consensus_prefetch_error_is_not_an_announcement_failure(scan_db):
    load(scan_db, code='603606.SH')

    class FailedPrefetch(CapturedSources):
        def report_rc_window(self, as_of):
            raise RuntimeError('卖方预测频次超限')

    result = run_scan(scan_db, FailedPrefetch())
    assert result['status'] == 'done' and result['summary']['failures'] == []
    assert result['summary']['announcements_succeeded'] == ['603606']
    assert '频次超限' in result['summary']['consensus_prefetch']['reason']
    assert research_queries.ScanHistory(scan_db, fields=('failures', 'scope', 'announcements_succeeded')).announcements.get('603606') is None


def test_disclosure_forms_route_after_severe_labels():
    for item in ANNOUNCEMENTS:
        title = item['raw']['announcementTitle']
        expected = ('periodic', 2) if item.get('period') else ('forecast', 2) if '快报' in title else None
        assert scans.classify(title, 'none') == expected
    title = next(i['raw']['announcementTitle'] for i in ANNOUNCEMENTS if i.get('period'))
    for excluded in ('摘要', '英文', 'English', '取消', '说明会'):
        assert scans.classify(title + excluded, 'none') is None
    assert scans.classify(title + '更正公告', 'none') == ('periodic', 2)
    # Fictional variants: a severe label or an inquiry reply outranks the form name; other risks do not.
    assert scans.classify(title + '问询函的回复', 'inquiry_reply') == ('major_risk', 2)
    assert scans.classify('关于2025年度业绩预告暨计提资产减值准备的公告', 'impairment') == ('forecast', 2)
    assert scans.classify('关于业绩预告事项收到立案告知书的公告', 'regulatory_action') == ('major_risk', 3)
    assert scans.classify('关于控股股东减持股份计划公告', 'selldown_plan') == ('major_risk', 2)
    for forecast in ('业绩预亏', '业绩预减', '业绩预盈', '业绩预增', '业绩修正'):
        assert scans.classify(f'2025年年度{forecast}公告', 'none') == ('forecast', 2)


def test_label_failure_leaves_codes_for_the_next_lookback(conn):
    class FailedLabels(CapturedSources):
        def label_titles(self, scan_id, titles, record_call, *, active_profile, pi_runtime):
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


def test_closing_prices_use_latest_scan_id(conn):
    bars = json.loads((DATA / '600900-61d.json').read_text())['stock']
    _, middle, late = [scans.normalize_close(row, '600900', AT) for row in bars[-3:]]
    other = scans.normalize_close(CapturedSources().valuation('603606'), '603606', AT)
    # Replay the older quote last to distinguish scan id from trade date.
    for closes in ({'600900': late, '603606': other}, {'600900': middle}):
        conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)",
                     (AT, json.dumps({'closes': closes})))
    expected = {'600900': middle, '603606': other}
    assert research_queries.ScanHistory(conn).closes == expected
    assert research_queries.closing_prices(conn, codes=['600900']) == {'600900': middle}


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


@pytest.mark.parametrize('origin', ['card', 'holding'])
def test_lazy_refresh_uses_scan_close_and_keeps_holdings(scan_db, tmp_path, origin):
    record = next(r for r in json.loads((DATA / 'valuation-warning-reports-20261105.json').read_text())['reports']
                  if r['id'] == 4)
    body = record['body']
    code = record['code'][:6]
    calc = body['valuation_calc']
    # Move only the wait price to put the actual captured close exactly at the 25% boundary.
    body['stance_calc']['price'] = round(calc['close'] / 1.25, 2)
    run = db.create_run(scan_db, code, status='done')
    insert_captured_report(scan_db, run, code, record['name'], record['period'], True, record['verdict'], body)
    db.update_run(scan_db, run, finished_at=record['finished_at'])
    if origin == 'holding':
        # Test-only ledger membership in the same real company at its captured price.
        _hold_companies(scan_db, tmp_path, [code], price=calc['close'], occurred_at=record['finished_at'])

    # Replay the captured event as deferred to exercise actual dispatch and next-scan backlog recovery.
    event = next(e for e in json.loads((DATA / 'hypotheses_v3.json').read_text())['scan_events'] if e['code'] == code)
    scan_id = enqueue_scan(scan_db)
    scan_db.execute('INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) '
                    "VALUES (?,?,?,?,?,?,?,?,?,'deferred')",
                    (scan_id, *[event[k] for k in ('code', 'doc_key', 'title', 'announced', 'url', 'kind',
                                                   'severity', 'detected_at')]))

    class Closes(CapturedSources):
        close = calc['close'] + .01  # One tick above the boundary.

        def valuation(self, code):
            return {'ts_code': record['code'], 'trade_date': calc['as_of'], 'close': self.close}

    source = Closes([])
    first = run_scan(scan_db, source, at=record['finished_at'])
    assert first['status'] == 'done' and first['summary']['failures'] == []
    [item] = first['summary']['scope']
    assert set(item['origins']) == {origin, 'card'}
    [disclosure] = first['events']
    if origin == 'card':
        assert first['summary']['queued_runs'] == [] and disclosure['action'] == 'deferred'
        source.close = calc['close']
        second = run_scan(scan_db, source, at=record['finished_at'])
        [followup] = second['summary']['queued_runs']
        assert second['events'] == [] and scans.events(scan_db)[0]['run_id'] == followup
    else:
        assert first['summary']['queued_runs'] == [disclosure['run_id']] and disclosure['action'] == 'queued_review'


def test_correction_identity_and_no_card_are_retained(scan_db, tmp_path):
    conn = scan_db
    _hold_companies(conn, tmp_path, ['000963'])
    source = CapturedSources()
    first = run_scan(conn, source)
    assert all(e['action'] == 'no_card' for e in first['events'])
    assert first['summary']['failures'][0]['stage'] == 'valuation'
    original = next(i for i in source.items if i['code'] == '000963')
    correction = deepcopy(original)
    # Identity mutation models a separately published correction, not a fake official capture.
    correction['raw']['announcementId'] += '-correction'
    correction['raw']['announcementTitle'] += '（更正公告）'
    source.items.append(correction)
    second = run_scan(conn, source)
    assert len(second['events']) == 1 and second['events'][0]['action'] == 'no_card'
    assert len(scans.events(conn)) == 3


def test_failures_never_become_no_events_and_other_codes_continue(scan_db):
    conn = scan_db
    load(conn, code='603606.SH')
    load(conn, code='600519.SH')
    source = CapturedSources()
    # A malformed captured timestamp must fail at the data boundary.
    next(i for i in source.items if i['code'] == '603606')['raw']['announcementTime'] = None
    first = run_scan(conn, source)
    assert first['status'] == 'done'
    assert first['summary']['failures'][0]['code'] == '603606'
    assert first['summary']['failures'][0]['stage'] == 'announcements'
    assert first['summary']['closes']['600519']['last_close'] == 1318.49
    assert not first['events']
    healthy = CapturedSources()
    second = run_scan(conn, healthy)
    assert second['events'] and healthy.windows == [('600519', 3), ('603606', 30)]
    report = scans.weekly(conn, at=AT)
    assert report['failures'] and report['events']
    assert all('disclosure_to_detection_seconds' in e for e in report['events'])


def test_pending_state_and_failed_review_completion(conn):
    complete_cards_at(conn)
    priced(conn)
    first = run_scan(conn)
    run = first['summary']['queued_runs'][0]
    for status in ('queued', 'running', 'failed', 'done'):
        db.update_run(conn, run, status=status)
        assert research_queries.company_card(conn, '603606')['status'] == '待复核'
    db.update_run(conn, run, status='failed', error='复核未通过', finished_at='2026-10-31T10:00:00+08:00')
    second = run_scan(conn, at='2026-10-31T18:00:00+08:00')
    failure = next(n for n in second['notify'] if n['reason'] == 'review_failed')
    assert failure['latencies'][0]['judgment_completed_at'] == '2026-10-31T10:00:00+08:00'
    assert research_queries.company_card(conn, '603606')['status'] == '待复核'
    body = deepcopy(BODY)
    insert_captured_report(conn, run, RECORD['code'], RECORD['name'], RECORD['period'], True, RECORD['verdict'], body)
    db.update_run(conn, run, status='done', finished_at='2026-10-31T19:00:00+08:00')
    # The captured report quotes its own annual (D0) and half-year (D1) reports, so those two
    # announcements are included; the two it never read stay visible.
    card = research_queries.company_card(conn, '603606')
    read = {body['document']['url'], body['sources']['D1']['document']['url']}
    assert card['status'] == '待复核'
    assert {e['url'] for e in card['pending_events']} == {e['url'] for e in first['events']} - read
    assert {e['review']['state'] for e in card['pending_events']} == {'not_read'}
    conn.execute('UPDATE reports SET body=? WHERE run_id=?',
                 (json.dumps(citing(body, first['events']), ensure_ascii=False), run))
    assert research_queries.company_card(conn, '603606')['status'] == '有效'
    assert research_queries.company_card(conn, '603606')['pending_events'] == []
    third = run_scan(conn, at='2026-11-01T18:00:00+08:00')
    assert not any(n['reason'] == 'review_failed' for n in third['notify'])
    assert third['summary']['queued_runs'] == []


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
    summary = {'closes': prior_close if case in ('weekend', 'same-day-rescan', 'seen-before') else {}}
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


def test_zone_notification_uses_price_change_at_previous_valuation_date():
    calc = STORED[2]['valuation_calc']  # Captured 600900 assumptions; dates/prices are boundary mutations.

    def card(close, day, report_id=1):
        value = valuation.at(calc, close, day)
        return {'report_id': report_id, 'status': '有效',
                'current': {'current_zone': value['zone'], 'valuation': value}}

    before = card(calc['close'], calc['as_of'])
    later = card(calc['close'], '2027-10-30')
    assert before['current']['current_zone'] == '测算透支区'
    assert later['current']['current_zone'] == '中性区'  # Display still rolls.
    assert scans.notification_reasons(before, later, [], []) == []
    cheaper = card(calc['close'] / 2, '2027-10-30')
    reason, = scans.notification_reasons(before, cheaper, [], [])
    assert (reason['from_zone'], reason['to_zone']) == ('测算透支区', '测算支持区')
    # Different reports must not be filtered by the prior report's boundary.
    reason, = scans.notification_reasons(before, later | {'report_id': 2}, [], [])
    assert reason['to_zone'] == '中性区'
    # A same-day price move remains a valid notice; no future observations needed.
    assert scans.notification_reasons(before, card(calc['close'] / 2, calc['as_of']), [], [])
    assert valuation.at(calc, calc['close'], '2029-05-01')['zone'] is None


@pytest.mark.parametrize(('first', 'opposite'), [
    ('测算支持区', '测算透支区'), ('测算透支区', '测算支持区'),
])
def test_zone_reversal_across_neutral_and_boundary_oscillation(conn, first, opposite):
    card = research_queries.company_card(conn, '603606')
    history, notices = [], []
    before = card | {'current': {'current_zone': '中性区'}}
    for zone, allowed in [(first, True), ('中性区', False), (first, False),
                          ('中性区', False), (opposite, True), (first, True)]:
        # Mutate only the observed zone state of a captured card, not financial evidence.
        after = card | {'current': {'current_zone': zone}}
        memory = scans.last_extreme_zones(history)
        reason, = scans.notification_reasons(before, after, [], [], last_extreme_zone=memory.get('603606'))
        item = reason | {'code': '603606', 'notified_at': AT}
        assert scans.allow_notification(item, notices, AT, DAYS) == allowed
        assert reason['bypass_cooldown'] == (zone in scans.EXTREMES and memory.get('603606') in scans.EXTREMES
                                             and zone != memory['603606'])
        emitted = [item] if allowed else []
        notices.extend(emitted)
        history.append({'summary': {'cards': {'603606': after}, 'notify': emitted}})
        before = after
    assert scans.last_extreme_zones(history) == {'603606': first}


@pytest.mark.parametrize(('notified_at', 'expected_start'), [
    ('2026-01-01T18:00:00+08:00', '2026-09-30'),
    ('2026-10-29T18:00:00+08:00', '2026-10-29'),
])
def test_calendar_window_and_extreme_memory_persist_between_scans(conn, monkeypatch, notified_at, expected_start):
    priced(conn)
    complete_cards_at(conn, at=AT)
    first = run_scan(conn)
    summary = first['summary']
    # Mutate a past observed state; the next scan still consumes the actual captured close.
    summary['cards']['603606']['current']['current_zone'] = '测算支持区'
    summary['notify'] = [{'code': '603606', 'reason': 'current_zone_changed',
                          'from_zone': '中性区', 'to_zone': '测算支持区', 'notified_at': notified_at},
                         {'code': '600519', 'reason': 'current_zone_changed', 'notified_at': '2025-01-01'}]
    conn.execute('UPDATE scans SET summary=? WHERE id=?', (json.dumps(summary), first['id']))
    source = CapturedSources()
    second = run_scan(conn, source)
    assert second['status'] == 'done'
    assert source.calendar_windows == [(expected_start, AT[:10])]
    assert second['summary']['last_extreme_zones'] == {'603606': '测算支持区'}
    assert second['summary']['cards']['603606']['current']['current_zone'] == '中性区'
    # A scan outside this code's scope must not erase its memory.
    with monkeypatch.context() as empty:
        empty.setattr(scans, 'scan_scope', lambda conn, holdings=None: [])
        third = run_scan(conn)
    assert third['summary']['last_extreme_zones'] == {'603606': '测算支持区'}


def test_scan_failure_recovery_and_unknown_scan(conn):
    scan_id = enqueue_scan(conn)
    conn.execute("UPDATE scans SET status='running' WHERE id=?", (scan_id,))
    scans.recover(conn)
    assert scans.view(conn, scan_id)['status'] == 'failed'
    with pytest.raises(service.RequestError) as exc:
        scans.view(conn, scan_id + 100)
    assert exc.value.status == 404
    scan_id = enqueue_scan(conn)
    # A malformed saved scan summary prevents reconstruction of scan history.
    conn.execute("UPDATE scans SET summary='invalid' WHERE id=?", (scan_id - 1,))
    scans.execute(conn, scan_id, source=CapturedSources(), at=AT)
    assert scans.view(conn, scan_id)['status'] == 'failed'
    assert scans.view(conn, scan_id)['error']


def _assistant_mcp(conn, path, mcp_app):
    from support.mcp import ORIGIN

    token = api_keys.create(conn, 'hermes-scans')
    return TestClient(mcp_app(path), base_url=ORIGIN), token


def test_mcp_auth_single_active_and_weekly_tool(tmp_path, mcp_app):
    from support.mcp import rpc, tool_data, tool_error

    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    client, token = _assistant_mcp(conn, path, mcp_app)
    owner = api_keys.create(conn, 'scan-owner-structural-test', role='owner')
    legacy = 'scan-legacy-session-structural-test'
    requester = 'agent:' + hashlib.sha256(legacy.encode()).hexdigest()
    conn.execute('INSERT INTO sessions VALUES (?,?)', (requester, time.time() + 60))
    conn.commit()
    with client:
        for name, args in (('research_scan_weekly', {}), ('research_scan_read', {'scan_id': 1})):
            assert rpc(client, 'invalid', 'tools/call', {'name': name, 'arguments': args}).status_code == 401
        for bad_token in (None, 'invalid', owner, legacy):
            assert rpc(client, bad_token, 'tools/call',
                       {'name': 'research_scan_request', 'arguments': {'request_id': 'authenticated'}}).status_code == 401
        assert conn.execute('SELECT count(*) FROM scan_requests').fetchone()[0] == 0
        # Mappings recorded under retired agent sessions still replay their scan.
        legacy_scan = scans.submit_request(conn, requester, 'authenticated')
        assert scans.submit_request(conn, requester, 'authenticated') == legacy_scan
        assert conn.execute('SELECT requester FROM scan_requests').fetchone()[0] == requester
        conn.execute('DELETE FROM scan_requests')
        conn.execute('DELETE FROM scans')
        conn.commit()

        first = tool_data(client, token, 'research_scan_request', {'request_id': 'first'})['data']
        second = tool_data(client, token, 'research_scan_request', {'request_id': 'second'})['data']
        assert first['scan_id'] == second['scan_id'] and first['status'] == 'queued'
        weekly = tool_data(client, token, 'research_scan_weekly', {'compact': False})['data']
        assert weekly['scan_scope'] == [] and 'subscriptions' not in weekly
        assert tool_data(client, token, 'research_scan_read', {'scan_id': first['scan_id']})['data']['status'] == 'queued'
        assert tool_error(client, token, 'research_scan_read', {'scan_id': 999})['code'] == 'not_found'
        conn.execute("UPDATE scans SET status='done', summary=? WHERE id=?",
                     (json.dumps({'notify': [{'code': '600519', 'path': '/stock/600519',
                                              'card_path': '/api/companies/600519/card'}]}), first['scan_id']))
        historical = tool_data(client, token, 'research_scan_read', {'scan_id': first['scan_id'], 'compact': False})['data']
        assert historical['notify'] == [{'code': '600519', 'path': '/stock/600519'}]
        assert historical['summary']['notify'] == [{'code': '600519', 'path': '/stock/600519'}]
        assert 'card_path' in conn.execute('SELECT summary FROM scans WHERE id=?', (first['scan_id'],)).fetchone()[0]
    conn.close()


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


def test_major_risk_bypasses_scan_cooldown_and_has_no_card_name(scan_db, tmp_path):
    conn = scan_db
    _hold_companies(conn, tmp_path, ['600900'])
    source = CapturedSources()
    raw = next(i['raw'] for i in source.items if i['code'] == '600900')
    raw['announcementTitle'] += '问询函'  # Explicit adversarial risk-title mutation.
    first = run_scan(conn, source)
    assert first['notify'][0]['reason'] == 'major_risk'
    assert first['notify'][0]['name'] == raw['secName']
    assert first['events'][0]['action'] == 'no_card'
    raw['announcementId'] += '-correction'
    second = run_scan(conn, source)
    assert second['status'] == 'done'
    assert len(second['notify']) == 1 and second['notify'][0]['reason'] == 'major_risk'
    assert not run_scan(conn, source)['notify']
    announcements = overview.company_overview(conn, '600900')['announcements']
    risks = {first['notify'][0]['event_id'], second['notify'][0]['event_id']}
    assert len(risks) == 2
    assert risks <= {e['id'] for e in announcements if e['action'] == 'no_card'}


@pytest.mark.parametrize('case', ['saved', 'not-saved', 'correction'])
def test_major_risk_notice_replayed_after_failed_scan(conn, monkeypatch, case):
    complete_cards_at(conn)
    priced(conn)
    previous = run_scan(conn, CapturedSources([]))
    # A prior ordinary notice makes this scan consult the calendar when the card
    # next becomes pending. No major-risk notice has been recorded yet.
    summary = previous['summary']
    summary['notify'] = [{'code': '603606', 'reason': 'pending_review', 'notified_at': AT}]
    conn.execute('UPDATE scans SET summary=? WHERE id=?', (json.dumps(summary), previous['id']))

    class CalendarFailure(CapturedSources):
        def trade_days(self, start, end):
            super().trade_days(start, end)
            raise RuntimeError('交易日历暂不可用')

    source = CalendarFailure([next(i for i in ANNOUNCEMENTS if i['code'] == '603606')])
    raw = source.items[0]['raw']
    raw['announcementTitle'] += '（问询函）'  # Test-only risk mutation.

    def abort_before_notification(*args):
        raise RuntimeError('通知生成前失败')

    with monkeypatch.context() as fail:
        if case == 'not-saved':
            fail.setattr(scans, 'completed_reviews', abort_before_notification)
        first = run_scan(conn, source)
    assert first['status'] == 'failed'
    [event] = first['events']
    if case == 'not-saved':
        assert first['error'] == '通知生成前失败' and first['notify'] == []
    else:
        assert first['error'] == '交易日历暂不可用' and source.calendar_windows == [(AT[:10], AT[:10])]
        assert [(n['reason'], n['event_id']) for n in first['notify']] == [('major_risk', event['id'])]

    if case == 'correction':
        correction = deepcopy(source.items[0])
        correction['raw']['announcementId'] += '-correction'
        correction['raw']['announcementTitle'] += '（更正公告）'
        source.items.append(correction)
    second = run_scan(conn, CapturedSources(source.items))
    assert second['status'] == 'done', second['error']
    all_notices = [(n['reason'], n['event_id']) for scan in (first, second) for n in scan['notify']]
    expected = [('major_risk', event['id'])]
    if case == 'correction':
        [corrected] = second['events']
        assert corrected['id'] != event['id']
        expected.append(('major_risk', corrected['id']))
    else:
        assert second['events'] == []  # Replay stored event, not a new discovery.
    assert all_notices == expected


def test_truncated_directory_does_not_silently_succeed(conn):
    class TruncatedCapture(CapturedSources):
        def announcements(self, code, days):
            rows, coverage = super().announcements(code, days)
            return rows, coverage | {'truncated': True}

    result = run_scan(conn, TruncatedCapture())
    assert result['summary']['failures'][0]['reason'] == '公告目录分页截断，不能确认扫描完整'
    assert result['events'] == [] and not result['summary']['queued_runs']


def test_new_events_order_by_announcement_and_backlog_age():
    rows = [scans.normalize_announcements([i['raw']], i['code'], NO_RISK)[0] for i in ANNOUNCEMENTS if i.get('period')]
    rows = [r | {'scan_id': 2, 'detected_at': AT} for r in rows]
    expected = sorted({r['code'] for r in rows}, key=lambda c: min(r['announced'] for r in rows if r['code'] == c))
    assert scans.review_order(rows, 2) == expected
    event = rows[0] | {'action': 'deferred', 'judgment_completed_at': None}
    assert scans.latency(event, '2026-11-01T18:00:00+08:00')['backlog_days'] == 2


def test_queue_concurrency_and_release_idle_guard(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from a_share_research import deploy
    path = tmp_path / 'queue.db'
    connection = db.migrate_database(path)

    def enqueue(_):
        other = db.migrate_database(path)
        try:
            return enqueue_scan(other)
        finally:
            other.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(enqueue, range(4)))
    assert len(set(ids)) == 1
    for status in ('queued', 'running'):
        connection.execute('UPDATE scans SET status=?', (status,))
        with pytest.raises(RuntimeError, match='扫描'):
            deploy.idle(path)
    connection.execute("UPDATE scans SET status='done'")
    deploy.idle(path)
    connection.close()


def test_disclosure_scan_append_only_pending_retry_and_cooldown(conn, disclosure_replay):
    code, body, source = disclosure_replay
    first = run_scan(conn, source)
    assert first['status'] == 'done' and first['summary']['check_failures'] == []
    stored = scans.stored_checks(conn, research_queries.company_card(conn, code)['report_id'])
    assert len(stored) == len(first['summary']['checks'][code]) == 2
    assert {c['outcome'] for c in stored} == {'deviated', 'missed'}
    assert all(c['scan_id'] == first['id'] and c['scan_event_id'] == first['events'][0]['id'] for c in stored)
    notices = [n for n in first['notify'] if n['kind'] == 'disclosure_check']
    assert {n['reason'] for n in notices} == {'checkpoint_deviated', 'add_trigger_missed'}
    assert all('bypass_cooldown' not in n and '2026-01-23' in n['detail'] for n in notices)
    for notice in notices:
        history = [notice | {'notified_at': '2026-09-30T18:00:00+08:00'}]
        assert not scans.allow_notification(notice, history, '2026-10-09T18:00:00+08:00', DAYS)
        assert scans.allow_notification(notice, history, '2026-10-16T18:00:00+08:00', DAYS)
    second = run_scan(conn, source, '2026-10-31T18:00:00+08:00')
    assert second['summary']['checks'][code] == [] and second['notify'] == []
    assert len(scans.stored_checks(conn, stored[0]['report_id'])) == 2
    # A later version is new evidence but remains inside the same cooldown.
    class Revision(CapturedSources):
        def disclosures(self, code, periods):
            raw = super().disclosures(code, periods)
            raw['forecast'][0]['ann_date'] = '20260124'  # Announcement-date-only revision variant.
            return raw
    revision = Revision(source.items)
    third = run_scan(conn, revision, '2026-11-01T18:00:00+08:00')
    assert len(third['summary']['checks'][code]) == 2
    assert not [n for n in third['notify'] if n['kind'] == 'disclosure_check']
    # Explicit calendar-continuation variant (capture ends 10-23), only for retry timing.
    revision.trade_days = lambda start, end: [d for d in DAYS + [
        '2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06'] if start <= d <= end]
    ready = run_scan(conn, revision, '2026-11-06T18:00:00+08:00')
    assert ready['summary']['checks'][code] == []
    assert len([n for n in ready['notify'] if n['kind'] == 'disclosure_check']) == 2
    repeated = run_scan(conn, revision, '2026-11-09T18:00:00+08:00')
    assert not [n for n in repeated['notify'] if n['kind'] == 'disclosure_check']


@pytest.mark.parametrize('has_annual_statement', [True, False])
def test_scan_express_revenue_uses_each_observations_period(conn, disclosure_replay, has_annual_statement):
    code, body, source = disclosure_replay
    # Route captured 605016 figures through the replay card. Change only routing, period and basis.
    capture = DISCLOSURES['tushare']
    express = capture['express']['605016.SH'][0] | {'ts_code': code + '.SH'}
    annual = capture['income']['605016.SH'][0] | {'ts_code': code + '.SH'}
    half = annual | {'end_date': '20260630'}
    if has_annual_statement:
        half['revenue'] -= 1
    checkpoint = body['checkpoints'][0]
    body['checkpoints'] = [checkpoint | {'forecast': checkpoint['forecast'] | {'metric': 'T.revenue', 'period': p}}
                           for p in ('2025-12-31', '2026-06-30')]
    report_id = research_queries.company_card(conn, code)['report_id']
    conn.execute('UPDATE reports SET body=? WHERE id=?', (json.dumps(body), report_id))
    source.disclosures = lambda *_: {
        'forecast': [], 'periodic': [], 'express': [express, express | {'end_date': '20260630'}],
        'income': [annual, half] if has_annual_statement else [half]}
    run_scan(conn, source)
    result = {c['period']: c for c in scans.stored_checks(conn, report_id) if c['metric'] == 'T.revenue'}
    for period, confirmed in [('2025-12-31', has_annual_statement), ('2026-06-30', not has_annual_statement)]:
        assert (result[period]['reason'] is None) == confirmed
        if not confirmed:
            assert result[period]['outcome'] == 'undetermined'


def test_disclosure_failure_does_not_change_announcement_window(scan_db):
    conn = scan_db
    code, _, source = replay_disclosure(conn)
    # Use 603606's captured close only as an explicit identity variant so this test
    # isolates disclosure failure from the existing valuation-failure window rule.
    class Failure(CapturedSources):
        def valuation(self, requested):
            return super().valuation('603606') | {'ts_code': requested}

        def disclosures(self, code, periods):
            raise RuntimeError('披露取数暂不可用')
    failing = Failure(source.items)
    first = run_scan(conn, failing)
    assert first['status'] == 'done' and first['summary']['failures'] == []
    assert first['summary']['check_failures'] == [{'code': code, 'report_id': research_queries.company_card(conn, code)['report_id'],
                                                  'stage': 'disclosure_checks', 'reason': '披露取数暂不可用'}]
    assert research_queries.ScanHistory(conn, fields=('failures', 'scope', 'announcements_succeeded')).announcements.get(code) is None
    card = research_queries.company_card(conn, code)
    second = run_scan(conn, failing, '2026-10-31T18:00:00+08:00')
    assert second['status'] == 'done' and failing.windows == [(code, 30), (code, 3)]
    assert research_queries.company_card(conn, code)['status'] == card['status']
    assert second['summary']['checks'] == {}


def test_disclosure_effective_only_and_old_card_date(conn, disclosure_replay):
    code, body, source = disclosure_replay
    first = run_scan(conn, source)
    card = research_queries.company_card(conn, code)
    stored = scans.stored_checks(conn, card['report_id'])
    items = {i['ref']: i for i in disclosure_checks.items(body)}
    stored = [c | {'detail': scans.check_detail(c, items[c['ref']], body)} for c in stored]
    # Later overlapping/inside revisions suppress stale newly inserted deviations.
    later = [c | {'id': c['id'] + 100, 'announced': '2026-01-24', 'outcome': 'inside'} for c in stored]
    assert scans.notification_reasons(card, card, [], [], checks=stored + later, new_checks=stored) == []
    assert first['summary']['checks'][code]
    # Card-day-only variant excludes all disclosures before the new completion day.
    complete_cards_at(conn, [code], at='2026-02-01T18:00:00+08:00')
    assert scans._check_disclosures(conn, source, code, research_queries.company_card(conn, code), first['id'], AT) is None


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


def test_mechanical_batch_adds_no_scan_origins(scan_db):
    scan_db.execute("INSERT INTO batches(status,created_at,rule,groups,frozen_at) VALUES ('tracking',?,'{}',?,?)",
                    (AT, json.dumps(groups([{'code': '600519.SH'}], small=[{'code': '000651.SZ'}])), AT))
    assert scans.scan_scope(scan_db) == []
    assert scans.weekly(scan_db)['scan_scope'] == []


def test_bound_holding_and_card_scan_sources_merge(bound_book):
    path, conn, principal, _, _ = bound_book
    ctx = Context(conn, path, principal)
    code = '600001'  # The existing bound-ledger fixture.
    assert [(s['code'], s['origins']) for s in scans.scan_scope(conn)] == [(code, ['holding'])]
    assert scans.scan_scope(conn, include_holdings=False) == []
    run = service.submit(conn, code, 'holding-card')
    insert_captured_report(conn, run, f'{code}.SH', '样本持仓', RECORD['period'], True, RECORD['verdict'], BODY)
    db.update_run(conn, run, status='done', finished_at=AT)
    conn.execute("INSERT INTO batches(status,created_at,rule,groups,frozen_at) VALUES ('frozen',?,'{}',?,?)",
                 (AT, json.dumps(groups([], l5=[code + '.SH'])), AT))
    scan = run_scan(conn, CapturedSources([]))
    read = invoke(ctx, 'research_scan_read', {'scan_id': scan['id'], 'compact': False})['data']
    [item] = read['summary']['scope']
    assert (item['code'], item['origin'], item['origins']) == (code, 'card', ['card', 'holding'])
    weekly = invoke(ctx, 'research_scan_weekly', {'compact': False})['data']
    assert weekly['scan_scope'] == [dict(code=code, origin='card', origins=item['origins'])]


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


@pytest.mark.parametrize('scanned_before', [False, True])
def test_code_entering_scan_history_reviews_old_filing_without_pending_notice(scan_db, scanned_before):
    conn = scan_db
    if scanned_before:
        load(conn, code='603606.SH')
        priced(conn)
    else:
        load(conn, code='600519.SH')
    run_scan(conn, CapturedSources([]))
    if not scanned_before:
        load(conn, code='603606.SH')
        priced(conn)
    source = CapturedSources([i for i in ANNOUNCEMENTS if i['code'] == '603606' and i.get('period') == '2026-09-30'])
    result = run_scan(conn, source, '2026-10-31T18:00:00+08:00')
    origin = {s['code']: s['origin'] for s in result['summary']['scope']}['603606']
    assert origin == 'card'
    [event] = [e for e in result['events'] if e['code'] == '603606']
    assert event['action'] == 'queued_review'
    assert event['run_id'] in result['summary']['queued_runs']
    assert research_queries.company_card(conn, '603606')['status'] == '待复核'
    pending = [n for n in result['notify'] if n['code'] == '603606' and n['reason'] == 'pending_review']
    assert bool(pending) == scanned_before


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


def test_compact_weekly_summarizes_scan_scope_without_heavy_lists(conn):
    compact = scans.weekly(conn, at=AT, compact=True)
    assert compact['status_distribution'] == {'有效': 3}
    for omitted in ('scan_scope', 'coverage', 'events', 'checkpoints', 'backlog', 'open_events', 'review_failures'):
        assert omitted not in compact


def test_price_deferred_card_only_filing_suppresses_pending_notice_and_backlog_until_near(scan_db):
    record = next(r for r in json.loads((DATA / 'valuation-warning-reports-20261105.json').read_text())['reports']
                  if r['id'] == 4)
    body = deepcopy(record['body'])
    code = record['code'][:6]
    calc = body['valuation_calc']
    body['stance_calc']['price'] = round(calc['close'] / 1.25, 2)
    run = db.create_run(scan_db, code, status='done')
    insert_captured_report(scan_db, run, code, record['name'], record['period'], True, record['verdict'], body)
    complete_cards_at(scan_db, [code], at='2026-10-29T18:00:00+08:00')

    event = next(e for e in json.loads((DATA / 'hypotheses_v3.json').read_text())['scan_events'] if e['code'] == code)
    ann_ts = int(datetime.fromisoformat(event['announced'] + 'T08:00:00+08:00').timestamp() * 1000)
    raw_ann = {'secCode': code, 'secName': record['name'], 'announcementId': event['doc_key'],
               'announcementTitle': event['title'], 'announcementTime': ann_ts,
               'adjunctUrl': event['url'].removeprefix('https://static.cninfo.com.cn/')}

    class DeferredSource(CapturedSources):
        close = calc['close'] + 0.01
        filings = []

        def announcements(self, requested, days):
            self.windows.append((requested, days))
            return (deepcopy(self.filings) if requested == code else []), {'truncated': False}

        def valuation(self, requested):
            return {'ts_code': record['code'], 'trade_date': self.day, 'close': self.close}

    source = DeferredSource([])
    source.day = '2026-10-29'
    first = run_scan(scan_db, source, at='2026-10-29T18:00:00+08:00')
    assert first['status'] == 'done'

    source.day = '2026-10-30'
    source.filings = [raw_ann]
    second = run_scan(scan_db, source, at='2026-10-30T18:00:00+08:00')
    assert second['status'] == 'done'
    assert second['summary']['price_deferred'] == [code]
    assert second['summary']['queued_runs'] == []
    [saved] = second['events']
    assert saved['action'] == 'deferred'
    assert research_queries.company_card(scan_db, code)['status'] == '待复核'
    assert not any(n['reason'] == 'pending_review' for n in second['notify'])
    assert second['summary']['backlog'] == []
    assert scans.weekly(scan_db, at='2026-10-30T18:00:00+08:00')['backlog'] == []
    assert scans.weekly(scan_db, at='2026-10-30T18:00:00+08:00', compact=True)['backlog_count'] == 0

    source.day = '2026-10-31'
    source.close = calc['close']
    third = run_scan(scan_db, source, at='2026-10-31T18:00:00+08:00')
    assert third['summary']['price_deferred'] == []
    assert len(third['summary']['queued_runs']) == 1
    assert scans.events(scan_db)[0]['action'] == 'queued_review'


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


def test_dispatch_normalizes_both_scope_forms(conn, scan_event, tmp_path):
    conn.execute("UPDATE reports SET created_at='2026-01-01T00:00:00+08:00'")
    outputs = []
    for code in ('603606', '603606.SH'):
        variant = db.migrate_database(tmp_path / f'{code}.db')
        conn.backup(variant)
        try:
            outputs.append(scans._dispatch(variant, scan_event, '2026-10-30T18:00:00+08:00', {code}))
        finally:
            variant.close()
    assert outputs[0]
    assert outputs[0] == outputs[1]


def test_completed_reviews_carry_what_notifications_read_and_no_payload(conn, scan_event):
    run = conn.execute('SELECT run_id FROM reports WHERE id=39').fetchone()[0]
    conn.execute('UPDATE scan_events SET run_id=? WHERE scan_id=?', (run, scan_event))
    conn.execute("UPDATE runs SET finished_at='2026-10-30T18:00:00+08:00' WHERE id=?", (run,))
    (review,) = scans.completed_reviews(conn, None, '2026-10-31T18:00:00+08:00')
    assert {'id', 'code', 'status', 'error', 'finished_at', 'changed'} <= review.keys()
    assert not review.keys() & {'company_key', 'batch_id', 'request', 'identity', 'material'}
    assert review['id'] == run


REQUESTER = 'key:1'
OTHER_REQUESTER = 'agent:' + 'b' * 64


@pytest.mark.parametrize('status', ['queued', 'running', 'done', 'failed'])
def test_retry_returns_original_scan_in_every_status(scan_db, status):
    scan_id = scans.submit_request(scan_db, REQUESTER, 'durable-1')
    scan_db.execute('UPDATE scans SET status=? WHERE id=?', (status, scan_id))
    before = [tuple(row) for row in scan_db.execute('SELECT * FROM scan_requests')]
    assert scans.submit_request(scan_db, REQUESTER, 'durable-1') == scan_id
    assert scan_db.execute('SELECT count(*) FROM scans').fetchone()[0] == 1
    assert [tuple(row) for row in scan_db.execute('SELECT * FROM scan_requests')] == before


def test_identity_scope_and_active_scan_reuse_are_independent(scan_db):
    original = scans.submit_request(scan_db, REQUESTER, 'same-key')
    scan_db.execute("UPDATE scans SET status='done' WHERE id=?", (original,))
    other = scans.submit_request(scan_db, OTHER_REQUESTER, 'same-key')
    assert other != original
    # An unrelated active scan must not replace the original request's terminal result.
    assert scans.submit_request(scan_db, REQUESTER, 'same-key') == original
    assert scans.submit_request(scan_db, REQUESTER, 'next-key') == other
    assert enqueue_scan(scan_db) == other  # Active-scan reuse works across request_ids.
    assert scan_db.execute('SELECT count(*) FROM scans').fetchone()[0] == 2
    assert scan_db.execute('SELECT count(*) FROM scan_requests').fetchone()[0] == 4


@pytest.mark.parametrize('active', [False, True])
def test_mapping_failure_rolls_back_without_orphaning_a_scan(scan_db, active):
    if active:
        enqueue_scan(scan_db)
    before = [tuple(row) for row in scan_db.execute('SELECT * FROM scans')]
    before_requests = scan_db.execute('SELECT count(*) FROM scan_requests').fetchone()[0]
    scan_db.execute("CREATE TRIGGER reject_request BEFORE INSERT ON scan_requests "
                    "BEGIN SELECT RAISE(ABORT, 'injected mapping failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='injected mapping failure'):
        scans.submit_request(scan_db, REQUESTER, 'rejected')
    assert not scan_db.in_transaction
    assert [tuple(row) for row in scan_db.execute('SELECT * FROM scans')] == before
    assert scan_db.execute('SELECT count(*) FROM scan_requests').fetchone()[0] == before_requests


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


@pytest.mark.parametrize('request_id', ['', 'x' * 129, '-first', 'has space', 'slash/key', '中文', 'line\n', None, 1])
def test_invalid_request_keys_do_not_write(scan_db, request_id):
    with pytest.raises(service.RequestError) as exc:
        scans.submit_request(scan_db, REQUESTER, request_id)
    assert exc.value.status == 400
    assert scan_db.execute('SELECT count(*) FROM scans').fetchone()[0] == 0
    assert scan_db.execute('SELECT count(*) FROM scan_requests').fetchone()[0] == 0


@pytest.mark.parametrize('requester', ['', 'key:' + 'a' * 63, 'key:' + 'A' * 64,
                                     'cookie:' + 'a' * 64, 'agent:' + 'g' * 64, 'grant:0', 'grant:01', None])
def test_invalid_requesters_do_not_write(scan_db, requester):
    with pytest.raises(service.RequestError) as exc:
        scans.submit_request(scan_db, requester, 'valid-key')
    assert exc.value.status == 400
    assert scan_db.execute('SELECT count(*) FROM scans').fetchone()[0] == 0


def test_request_key_boundary_and_punctuation(scan_db):
    key = 'A' + '._:-0' * 25 + 'xy'
    assert len(key) == 128
    scan_id = scans.submit_request(scan_db, OTHER_REQUESTER, key)
    assert scans.submit_request(scan_db, OTHER_REQUESTER, key) == scan_id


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


def _label_batch(session, *, tokens=8, started='2026-11-01T00:00:02+08:00', version=None):
    model = session.active_profile.profile.stage_model('announcement_label')
    ref = {'model': model.model, 'provider': model.provider}
    session._record({
        'step': 'announcement_label', 'seconds': 2.5, 'stop_reason': 'toolUse' if tokens else 'error',
        'identity': {'requested': ref, 'actual': ref, 'pi_version': version or session.pi_runtime.version,
                     'request_started_at': started},
        'usage': {'input': tokens, 'output': 4, 'cacheRead': 3, 'cost': {'total': 0.01}} if tokens else None,
        'error_kind': None if tokens else 'timeout',
    })
    if tokens:
        session._submit({'labels': [
            {'id': i, 'label': 'regulatory_action' if '问询函' in title else 'none'}
            for i, title in enumerate(session.titles, 1)]})


def test_scheduled_scan_pins_models_before_collection_and_delivers_alerts(
    scan_db, tmp_path, monkeypatch, pi_pointer,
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

    # 1. Schedule an automatic advisor_scan -> status='queued'; hot-swapping before claim succeeds and takes effect.
    token = api_keys.create(scan_db, 'scan-claim-assistant')
    principal = api_keys.authenticate(scan_db, token)
    owner = api_keys.authenticate(scan_db, api_keys.create(scan_db, 'scan-claim-owner', role='owner'))
    manifest = policy_registry.register(scan_db, scoped_parameters())
    policy_registry.activate(scan_db, manifest['identity'], expected_id=0, request_id='act-1', reason='test')
    bind_empty_ledger(scan_db, owner, tmp_path)

    monkeypatch.setattr(db, 'now', lambda: AT)
    model_profile.publish_override_locked(scan_db, raw_v1, target=override)
    ctx = Context(connection=scan_db, principal=principal, database=db_path)
    scheduled = scheduling.run(ctx, 'advisor_scan', AT[:10])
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
            pi_pointer.write_text('1.10.0')
            return super().announcements(code, days)

    def run(session):
        observed.append((session.active_profile.sha256, session.pi_runtime.version))
        _label_batch(session)

    monkeypatch.setattr(scans, 'MarketSources', lambda: SwitchDuringCollection(items))
    monkeypatch.setattr(runner_process, 'run_labels', run)
    assert worker.run_once(scan_db, 'slow')
    view = scans.view(scan_db, scan_id)
    assert view['status'] == 'done' and not view['summary']['failures']
    assert observed == [(claimed_active.sha256, '1.9.1')] * 2
    assert view['summary']['model_profile']['announcement_label'] == label_v2
    assert all(c['identity']['profile_sha256'] == claimed_active.sha256 for c in view['summary']['label_calls'])
    assert any(n['reason'] == 'major_risk' for n in view['notify'])
    delivered = scheduling.run(ctx, 'advisor_scan', AT[:10])
    assert delivered['status'] == 'ready' and '发现风险公告' in delivered['text']


def test_manual_scans_never_inherit_previous_binding_or_reread_an_invalid_claim(conn, monkeypatch, caplog):
    from a_share_research import model_profile, runner_process

    source = LabelReplay()
    monkeypatch.setattr(runner_process, 'run_labels', _label_batch)
    for name in ('pinned-a', 'pinned-b'):
        raw = {'announcement_label': model_profile.PROFILE.roles['author'].model_dump() | {'model': name}}
        active = model_profile.publish_override_locked(conn, json.dumps(raw).encode())
        summary = run_scan(conn, source)['summary']
        assert summary['label_calls']
        for call in summary['label_calls']:
            assert call['identity']['actual']['model'] == name
            assert call['identity']['profile_sha256'] == active.sha256 == summary['model_profile']['profile_sha256']

    override = model_profile.override_path()
    override.write_text(json.dumps({'announcement_label': {'provider': 'synthetic-private-field'}}))
    empty = run_scan(conn, LabelReplay([]))['summary']
    assert not empty['label_calls'] and empty['announcements_succeeded']
    assert all(f['stage'] != 'announcements' for f in empty['failures'])

    class RepairedAfterClaim(LabelReplay):
        def report_rc_window(self, as_of):
            override.unlink()
            return super().report_rc_window(as_of)

    summary = run_scan(conn, RepairedAfterClaim())['summary']
    assert not summary['label_calls'] and not summary['announcements_succeeded']
    assert '模型配置无效' in str(summary['failures'])
    assert 'synthetic-private-field' not in str(summary) + caplog.text


@pytest.mark.parametrize('failure', ['interrupted', 'timeout', 'mixed', 'late', 'preflight'])
def test_scan_keeps_only_actual_attempts_across_months_and_failures(conn, tmp_path, monkeypatch, failure):
    from contextlib import closing
    from a_share_research import reading, runner_process

    sid = enqueue_scan(conn)
    monkeypatch.setattr(announcement_labels, 'BATCH_SIZE', 2)
    monkeypatch.setattr(db, 'now', lambda: '2026-11-01T00:00:04+08:00')
    first = True

    def run(session):
        nonlocal first
        if failure == 'preflight':
            raise runner_process.RunnerError('model_error', 'No configured credentials for announcement_label',
                                             kind='model_config')
        if first:
            first = False
            # Response already arrived in November. This request began in October (Shanghai time).
            return _label_batch(session, started='2026-10-31T15:59:59Z')
        with closing(db.open(tmp_path / 'scans.db')) as other:
            assert reading.model_usage(other)['months'][0]['total']['calls'] == 1
        if failure == 'interrupted':
            raise runner_process.WorkerShutdown()
        if failure == 'timeout':
            return _label_batch(session, tokens=None)
        _label_batch(session, tokens=11, started='2026-10-31T16:00:01+00:00',
                     version='wrong-version' if failure == 'mixed' else None)

    def late_failure(*args):
        raise RuntimeError('通知阶段故障')

    monkeypatch.setattr(runner_process, 'run_labels', run)
    rows = [i for i in ANNOUNCEMENTS if i['code'] == '603606'][:3]
    source = LabelReplay(rows)
    if failure == 'late':
        monkeypatch.setattr(scans, 'completed_reviews', late_failure)
    if failure == 'interrupted':
        with pytest.raises(runner_process.WorkerShutdown):
            scans.execute(conn, sid, source=source, at=AT)
        scans.recover(conn)
    else:
        scans.execute(conn, sid, source=source, at=AT)
    view = scans.view(conn, sid)
    calls = view['summary']['label_calls']
    months = {m['month']: m['purposes']['announcement_label'] for m in reading.model_usage(conn)['months']
              if 'announcement_label' in m['purposes']}
    if failure in ('late', 'interrupted'):
        assert view['status'] == 'failed'
    else:
        assert view['summary']['failures'] and not view['summary']['announcements_succeeded']
    if failure == 'preflight':
        assert 'announcement_label' in str(view['summary']['failures']) and not calls and not months
        return
    assert months['2026-10'] == dict(runs=1, calls=1, seconds=2.5, input=8, output=4, cache_read=3, cost=0.01)
    if failure == 'interrupted':
        assert len(calls) == 1 and '2026-11' not in months
    else:
        assert len(calls) == 2
        assert months['2026-11'] == (dict(runs=1, calls=1, seconds=2.5, input=0, output=0, cache_read=0, cost=0)
                                     if failure == 'timeout' else
                                     dict(runs=1, calls=1, seconds=2.5, input=11, output=4, cache_read=3, cost=0.01))


def test_label_usage_mixed_history_never_fabricates_or_rewrites_calls(scan_db):
    from a_share_research import reading

    original = [None, '{}', '{broken', json.dumps({'label_calls': [
        'not a receipt', {'step': 'author'}, {'step': 'announcement_label', 'usage': {'input': 400}},
        {'step': 'announcement_label', 'error_kind': 'provider_error'}]})]
    scan_db.executemany("INSERT INTO scans(status,requested_at,started_at,summary) VALUES ('failed',?,?,?)",
                        [(AT, AT, raw) for raw in original])
    month, = reading.model_usage(scan_db)['months']
    assert month['month'] == '2026-10' and month['total']['calls'] == 2 and month['total']['input'] == 400
    assert [r[0] for r in scan_db.execute('SELECT summary FROM scans ORDER BY id')] == original
