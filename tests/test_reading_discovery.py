"""Read-only discovery and comparisons on real production/K2 validation records."""
import json

import pytest
from support.templates import ENV

from a_share_research import db, reading, research_queries, service, worker
from support import offline_scoring
from support.continuation import load, stored_body

offline = offline_scoring.load()


@pytest.fixture
def conn(tmp_path):
    connection = db.migrate_database(tmp_path / 'reading.db')
    load(connection)
    yield connection
    connection.close()


def report_row(conn, report_id):
    return conn.execute('SELECT * FROM reports WHERE id=?', (report_id,)).fetchone()


def test_literal_search_name_code_empty_unknown_and_pagination(conn):
    before = conn.total_changes
    for q in ('茅台', '600519', '600519.sh'):
        rows, more = reading.search_reports(conn, q)
        assert [r['id'] for r in rows] == [11] and not more
        assert rows[0]['coverage'] == '2026-06-30'
        assert 'body' not in rows[0].keys()
    for q in ('不存在的公司', '%', '_', "' OR 1=1 --", '<script>'):
        assert reading.search_reports(conn, q) == ([], False)
    first, more = reading.search_reports(conn, '', page_size=2)
    second, last = reading.search_reports(conn, '', 2, page_size=2)
    assert more and not last
    assert [r['id'] for r in first + second] == [39, 25, 11]
    assert reading.search_reports(conn, '', 3, page_size=2) == ([], False)
    assert conn.total_changes == before


def test_search_preserves_real_source_groups_and_excludes_replays(conn):
    row = reading.search_reports(conn, '000651')[0][0]
    assert row['id'] == 25 and not row['own'] and row['from_batch']
    row = reading.search_reports(conn, '603606')[0][0]
    assert row['id'] == 39 and row['own'] and not row['from_batch']
    assert {r['id'] for r in reading.search_reports(conn, '')[0]}.isdisjoint({143, 148})


def test_explicit_parent_and_k2_prior_reuse_deterministic_tables(conn):
    before = conn.total_changes
    for child, parent in [(9, 8), (12, 11), (39, 37)]:
        result = reading.comparison(conn, report_row(conn, child))
        assert result['old']['id'] == parent and 'diff' in result
        html = ENV.get_template('_comparison.html').render(comparison=result)
        assert f'/reports/{parent}' in html and f'/reports/{child}' in html
        assert '只对照明确关联的报告。' in html
    assert conn.total_changes == before
    assert reading.comparison(conn, report_row(conn, 39))['new_question'].startswith('相对上次研究')


def test_no_inferred_link_and_missing_parent(conn):
    assert '未记录明确关联' in reading.comparison(conn, report_row(conn, 37))['reason']
    # Missing-reference boundary on a real continuation, without fabricating another report.
    conn.execute('DELETE FROM reports WHERE id=37')
    assert '不存在或不属于' in reading.comparison(conn, report_row(conn, 39))['reason']


def test_legacy_missing_table_and_incomplete_units_are_not_compared(conn):
    body = stored_body(conn, report_row(conn, 39))
    original = json.dumps(body)
    body.pop('table')
    conn.execute('UPDATE reports SET body=? WHERE id=39', (json.dumps(body),))
    assert '未记录财务表' in reading.comparison(conn, report_row(conn, 39))['reason']
    body = json.loads(original)
    body['table'][0]['unit'] = ''
    conn.execute('UPDATE reports SET body=? WHERE id=39', (json.dumps(body),))
    result = reading.comparison(conn, report_row(conn, 39))
    assert body['table'][0]['label'] in result['excluded']
    assert all(r['label'] != body['table'][0]['label'] for r in result['diff']['revised'])

    # Invalid row shapes fail at the boundary before any comparison is attempted.
    body['table'][0].pop('unit')
    body['table'].extend([None, {'id': None, 'label': None, 'unit': None, 'values': {}}])
    conn.execute('UPDATE reports SET body=? WHERE id=39', (json.dumps(body),))
    with pytest.raises(ValueError, match='table.0.unit'):
        reading.comparison(conn, report_row(conn, 39))


def test_search_render_escapes_query_and_keeps_private_fields_out_of_get():
    from bs4 import BeautifulSoup
    html = ENV.get_template('research_library.html').render(q='<script>&"', page=1, companies=[], more=False)
    assert '<script>&"' not in html and '&lt;script&gt;' in html
    search = BeautifulSoup(html, 'html.parser').select_one('form[method="get"]')
    assert search['action'].startswith('/research-library')
    assert [field['name'] for field in search.select('[name]')] == ['q']
    assert 'autocomplete="off"' in html
    assert 'data-library-search' in html
    assert '没有找到匹配' in html
    html = ENV.get_template('research_library.html').render(q='', page=1, rows=[], gaps=[])
    assert '还没有可查' in html


def test_reverse_link_uses_real_continuation_question_from_report_body(conn):
    rows = reading.followups(conn, '603606.SH', 37)
    assert len(rows) == 1 and rows[0]['id'] == 56
    html = str(ENV.get_template('_macros.html').module.followup_link(rows[0]))
    assert '接续研究：相对上次研究' in html and '/runs/56' in html


def test_latest_reports_filters_before_grouping_and_bounds_company_scope(conn):
    before = conn.total_changes
    assert [r['id'] for r in reading.latest_reports(conn)] == [39, 25, 11]
    assert reading.latest_reports(conn, codes=[]) == []
    assert [r['id'] for r in reading.latest_reports(conn, codes=['600519.SH'])] == [11]
    assert [r['id'] for r in reading.latest_reports(conn, code_prefix='603606', passed=True,
                                                  since='2026-10-20', limit=1)] == [39]
    assert reading.latest_reports(conn, since='2026-10-31') == []
    assert [r['id'] for r in reading.latest_reports(conn, limit=1, offset=1)] == [25]
    assert conn.total_changes == before
    # A failed latest report must not hide the earlier reviewed report.
    conn.execute('UPDATE reports SET passed=0 WHERE id=39')
    assert [r['id'] for r in reading.latest_reports(conn, codes=['603606.SH'])] == [39]
    assert [r['id'] for r in reading.latest_reports(conn, codes=['603606.SH'], passed=True)] == [37]


def test_saved_report_and_run_views_are_read_only(conn):
    before = conn.total_changes
    report = reading.report(conn, 39)
    run = reading.api_run(conn, report['run_id'])
    assert run['report_id'] == 39 and run['code'] == report['code']
    assert conn.total_changes == before


def test_company_history_summaries_preserve_metadata_and_saved_series(conn):
    summaries = reading.stock_reports(conn, '603606.SH')
    assert summaries
    for summary in summaries:
        original = reading.report(conn, summary['id'])
        assert 'body' not in summary.keys()
        assert summary['operating_series'] == json.loads(original['body']).get('series')
        for key in ('id', 'run_id', 'code', 'name', 'created_at', 'period', 'passed', 'verdict', 'coverage'):
            assert summary[key] == original[key]


@pytest.mark.parametrize('status', ['failed', 'running'])
def test_formal_queries_require_done_but_frozen_validation_does_not(conn, tmp_path, status):
    # Change only the status of the captured, passed research; V0's samples must survive.
    # The capture loader encodes absent requests as JSON null; V0 expects SQL NULL.
    conn.execute("UPDATE runs SET request=NULL WHERE request='null'")
    before = offline.load_reports(str(tmp_path / 'reading.db'))
    assert before
    conn.execute("UPDATE runs SET status=? WHERE id=(SELECT run_id FROM reports WHERE id=39)", (status,))
    assert offline.load_reports(str(tmp_path / 'reading.db')) == before
    assert research_queries.company_card(conn, '603606')['report_id'] == 37
    assert reading.latest_reports(conn, codes=['603606'])[0]['id'] == 39


@pytest.mark.parametrize('request_id,member', [
    ('batch-1-603606', True), ('batch-1-603606.SH', True),
    ('batch-1-600519.SH', False), ('batch-1oops-603606.SH', False),
])
def test_batch_membership_drives_retry_note(conn, request_id, member):
    batch = service.create_batch(conn, 'manual-reading-test')
    assert batch == 1
    # All company/report evidence is captured; only request identity and queue state vary.
    candidate = db.create_run(conn, '603606.SH', request_id)
    assert bool(service.retry_view(reading.run(conn, candidate))['note']) is member


def test_worker_leaves_null_request_id_to_cli(conn):
    cli = db.create_run(conn, '603606.SH')
    web = db.create_run(conn, '603606.SH', 'r2-web')
    assert worker.claim_run(conn, "research")["id"] == web
    assert worker.claim_run(conn, "research") is None
    assert reading.run(conn, cli)["status"] == "queued"


def test_body_only_parent_fallback_is_preserved(conn):
    # Explicit missing-request variant: body links must still work without rewriting history.
    record = conn.execute('SELECT run_id, body FROM reports WHERE id=12').fetchone()
    body = json.loads(record['body'])
    assert body['parent_report_id'] == 11
    conn.execute("UPDATE runs SET request=json_remove(request, '$.parent_report_id') WHERE id=?",
                 (record['run_id'],))
    assert record['run_id'] in {
        row['id'] for row in reading.followups(conn, '600519.SH', 11)}
    assert next(row for row in reading.stock_reports(conn, '600519') if row['id'] == 12)['parent_report_id'] == 11
