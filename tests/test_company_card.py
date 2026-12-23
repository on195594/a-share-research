"""A2 projections and localhost HTTP use real saved reports; no worker/model calls."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from a_share_research import db, research_queries, scans, service, stance, valuation
from support.continuation import insert_captured_report, load
from support.mcp import tool_data
from support.valuation import BODY, RECORD, ROWS, STORED, assumptions
from support.market_replay import CALENDAR
from support.scans import (
    AT,
    CapturedSources,
    run_scan,
)


def test_card_latest_passed_non_feedback_and_read_only(tmp_path):
    conn = db.migrate_database(tmp_path / 'card.db')
    load(conn)
    body = deepcopy(BODY)
    body['valuation'] = assumptions()
    days = [d for d in CALENDAR if '20260728' <= d <= '20261026']
    coverage = {'trading_days': len(days), 'covered_days': len({r['report_date'] for r in ROWS} & set(days)),
                'truncated_days': []}
    body['valuation_calc'] = valuation.compute(body['valuation'], body['table'], body['market_date'],
                                               consensus=valuation.consensus(ROWS, [2026, 2027, 2028], body['market_date'], coverage=coverage))
    from a_share_research import research
    body['stance'] = {'action': '等价格', 'text': '期望回报尚未达到门槛。',
                      'cites': [{'ref': 'T.op_cash', 'period': '2026-06-30'}]}
    body['stance_calc'] = research.stance_calc(body['stance'], body['valuation_calc'], body['market_date'])
    # Add the new fields to an actual saved report using the normal persistence API.
    run = service.submit(conn, '603606', 'a2-current')
    report_id = insert_captured_report(conn, run, RECORD['code'], RECORD['name'], RECORD['period'], True, RECORD['verdict'], body)
    db.update_run(conn, run, status='done')
    report_id = conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]
    total = conn.total_changes
    card = research_queries.company_card(conn, '603606')
    assert conn.total_changes == total
    assert card['status'] == '有效' and card['report_id'] == report_id
    assert card['period'] == RECORD['period'] and card['summary'] == body['summary']
    assert card['risks'] == [r['text'] for r in body['risks'][:3]]
    assert card['valuation_calc']['zone'] == body['valuation_calc']['zone']
    assert card['valuation_calc']['consensus']['status'] == 'partial'
    assert card['valuation_calc']['consensus']['coverage'] == coverage
    assert card['current']['valuation'] is None and card['current']['current_zone'] is None
    assert card['valuation_calc']['scenarios']['中性'] == {'annual_return': body['valuation_calc']['scenarios']['中性']['annual_return']}
    v2 = body['valuation_calc']['v2']
    assert card['valuation_calc']['v2'] == {k: v2[k] for k in ('rule', 'probabilities', 'annual_return', 'zone', 'support_below')}
    assert card['stance'] == body['stance'] and card['stance_calc']['price'] == v2['support_below']
    assert card['current']['valuation'] is None  # rolled v2 travels inside current.valuation when priced
    compact = service.report_view(conn, report_id, compact=True)['report']
    assert compact['valuation'] == body['valuation'] and compact['valuation_calc'] == body['valuation_calc']
    assert compact['stance'] == body['stance'] and compact['stance_calc'] == body['stance_calc']
    # Later feedback, failed, running, and replay rows must not replace the reviewed research.
    for label in ['feedback', 'failed', 'running', 'replay']:
        newer = service.submit(conn, '603606', 'a2-' + label)
        insert_captured_report(conn, newer, RECORD['code'], RECORD['name'], RECORD['period'], label != 'failed', RECORD['verdict'], body)
        db.update_run(conn, newer, status='running' if label == 'running' else 'failed' if label == 'failed' else 'done')
        if label == 'feedback':
            conn.execute('UPDATE runs SET request=? WHERE id=?', (json.dumps({'feedback': {'location': 'summary', 'text': body['summary']}}), newer))
        if label == 'replay':
            conn.execute('UPDATE runs SET replay_of=? WHERE id=?', (run, newer))
        assert research_queries.company_card(conn, '603606')['report_id'] == report_id
    conn.close()


def test_blind_card_codes_and_rolled_valuation_read_only(tmp_path):
    conn = db.migrate_database(tmp_path / 'cards.db')
    assert research_queries.blind_card_codes(conn) == []
    assert research_queries.card_or_none(conn, '600900') is None
    for record in STORED:
        code = record['code'][:6]
        run = service.submit(conn, code, 'batch-b-' + code)
        insert_captured_report(conn, run, record['code'], record['name'], record['period'], True, record['verdict'], record)
        db.update_run(conn, run, status='done')
    record = STORED[2]
    calc = record['valuation_calc']
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)",
                 (AT, json.dumps({'closes': {'600900': {'last_close': calc['close'], 'last_close_date': '2027-10-30'}}})))
    # Frozen seats do not extend the card set with unresearched companies.
    conn.execute("INSERT INTO batches(status,created_at,rule,groups,frozen_at) VALUES ('frozen',?,'{}',?,?)",
                 (AT, json.dumps({'L5': {'codes': ['600900.SH', '603606.SH'], 'seats': 5}}), AT))
    conn.execute('PRAGMA query_only=ON')
    total = conn.total_changes
    codes = research_queries.blind_card_codes(conn)
    assert set(codes) == {'000858', '600519', '600900'}
    assert '603606' not in codes and research_queries.card_or_none(conn, '603606') is None
    cards = {code: research_queries.card_or_none(conn, code) for code in codes}
    for code, card in cards.items():
        assert card == research_queries.company_card(conn, code)
    current = cards['600900']['current']
    rolled = valuation.at(calc, calc['close'], '2027-10-30')
    assert current['valuation'] == rolled | {'boundary': stance.on_boundary(rolled),
                                             'flip_distance': stance.flip_distance(calc | rolled)}
    assert current['current_zone'] == current['valuation']['zone'] == '中性区'
    assert cards['600900']['valuation_calc']['zone'] == '测算透支区'
    assert research_queries.company_card(conn, '600519')['current']['valuation'] is None
    assert conn.total_changes == total
    conn.close()


CAUTION_CAPTURED = json.loads((Path(__file__).parent / 'data/valuation-warning-reports-20261105.json').read_text())['reports']


def _saved_caution_card(conn, record, *, day=None):
    code = record['code'][:6]
    body = record['body']
    calc = body.get('valuation_calc') or {}
    run = service.submit(conn, code, 'cautions-' + str(record['id']), name=record['name'])
    insert_captured_report(conn, run, record['code'], record['name'], record['period'], True, record['verdict'], body)
    db.update_run(conn, run, status='done', finished_at=record['finished_at'])
    conn.execute('UPDATE reports SET created_at=? WHERE run_id=?', (record['created_at'], run))
    if calc.get('close') is not None:
        conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)",
                     (record['created_at'], json.dumps({'closes': {code: {
                         'last_close': calc['close'], 'last_close_date': day or calc['as_of']}}})))
    return research_queries.company_card(conn, code)


@pytest.mark.parametrize('calc', [None, {'not_priced': True, 'as_of': '2026-11-04', 'close': 16.9}])
def test_unpriced_or_missing_frozen_basis_is_unknown_not_false(tmp_path, calc):
    record = deepcopy(CAUTION_CAPTURED[1])
    record['body']['valuation_calc'] = calc
    conn = db.migrate_database(tmp_path / 'isolated.db')
    card = _saved_caution_card(conn, record)
    assert card['valuation_calc'] is None if calc is None else card['valuation_calc']['boundary'] is None
    current = card['current']['valuation']
    assert current is None if calc is None else current['boundary'] is None
    if calc is not None:
        assert card['valuation_calc']['flip_distance'] is None
        assert current['flip_distance'] is None
    conn.close()


def test_card_endpoint_returns_only_effective_public_checks(reading_server, mcp_tools):
    from support.scans import replay_disclosure as disclosure_replay

    from a_share_research import disclosure_checks

    conn, client, *_ = reading_server
    token = client.headers['Authorization'].removeprefix('Bearer ')
    # Reuse T2's documented cross-company/period variants and real persistence path.
    code, _, source = disclosure_replay(conn)
    run_scan(conn, source)

    class Revision(CapturedSources):
        def disclosures(self, code, periods):
            raw = super().disclosures(code, periods)
            # Announcement-date-only revision of captured 603960's forecast.
            raw['forecast'][0]['ann_date'] = '20260124'
            return raw

    run_scan(conn, Revision(source.items), '2026-11-01T18:00:00+08:00')
    report_id = research_queries.company_card(conn, code)['report_id']
    stored = scans.stored_checks(conn, report_id)
    assert len(stored) == 4
    fields = {'ref', 'kind', 'metric', 'period', 'source', 'announced',
              'observed', 'outcome', 'direction', 'reason'}
    expected = [{k: c[k] for k in fields} for c in disclosure_checks.latest(stored)]
    assert len(expected) == 2 and all(c['announced'] == '2026-01-24' for c in expected)
    single = tool_data(mcp_tools, token, 'research_card', {'code': code})['data']
    assert single['checks'] == expected
    assert research_queries.card_or_none(conn, code)['checks'] == expected
    assert 'subscriptions' not in scans.weekly(conn)
