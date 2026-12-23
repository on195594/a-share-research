"""Read-only discovery and comparisons on real production/K2 validation records."""

import pytest
from support.templates import ENV

from a_share_research import db, reading, research_queries
from support import offline_scoring
from support.continuation import load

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
