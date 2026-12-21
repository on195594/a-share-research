"""Stored-body compatibility using captured production reports and disclosed source excerpts."""
import gzip
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from a_share_research import model_profile, report
from tests.support.reports import report as source_report

DATA = Path(__file__).parent / 'data'


def captured_bodies():
    """Find complete bodies and explicitly reduced body fixtures without filling missing facts."""
    def walk(value, location):
        if isinstance(value, str) and location.rsplit('/', 1)[-1] == 'body':
            yield from walk(json.loads(value), location)
        elif isinstance(value, dict) and 'http' in value and 'body' in value:
            return  # captured HTTP response envelope, not a report body
        elif isinstance(value, dict):
            is_body = ('body' == location.rsplit('/', 1)[-1]
                       or ('risks' in value and ('summary' in value or location.endswith('/report')))
                       or ('failure' in value and 'problems' in value and 'code' in value))
            if is_body:
                yield location, value
                return
            for key, item in value.items():
                yield from walk(item, f'{location}/{key}')
        elif isinstance(value, list):
            for index, item in enumerate(value):
                yield from walk(item, f'{location}/{index}')

    for path in sorted(DATA.glob('*')):
        if path.suffix not in ('.json', '.gz'):
            continue
        text = gzip.open(path, 'rt').read() if path.suffix == '.gz' else path.read_text()
        yield from walk(json.loads(text), path.name)
    # This builder contains real 贵州茅台 disclosure excerpts; it is a model-output
    # fixture, hence identity and runtime metadata are intentionally absent.
    yield 'tests/support/reports.py', source_report()


BODIES = list(captured_bodies())


@pytest.mark.parametrize(('disposition', 'state'), [('immaterial', 'not_read'), ('unable', 'unable')])
def test_unread_event_dispositions(disposition, state):
    case = next(c for c in json.loads((DATA / 'scan-event-reviews.json').read_text())['cases'] if c['event']['id'] == 11)
    # Mark the cited announcement as catalogued only. A disposition cannot supply the missing page.
    body = case['body']
    body['sources']['D7'].update(pages=[], disposition=disposition)
    assert report.event_evidence(body, case['event'])['state'] == state


@pytest.mark.parametrize('location,body', BODIES, ids=[item[0] for item in BODIES])
def test_captured_report_bodies(location, body):
    if location.startswith("scan-event-reviews.json/"):
        # The citation-only capture redacts unrelated claims to {} to retain indices.
        with pytest.raises(ValidationError, match="text"):
            report.load_report_body(json.dumps(body))
        body = body | {k: [v for v in body[k] if v] for k in report.CITED_SECTIONS}
    loaded = report.load_report_body(json.dumps(body, ensure_ascii=False))
    assert loaded["stored"] == body | {'schema_version': body.get('schema_version', 1)}


def test_top_level_and_required_core_are_checked():
    body = report.load_report_body(json.dumps(BODIES[0][1]))['stored']
    with pytest.raises(ValidationError, match='undeclared'):
        report.validate(body | {'undeclared': True})
    del body['schema_version']
    with pytest.raises(ValidationError, match='schema_version'):
        report.validate(body)


def test_current_report_requires_judgment():
    body = report.load_report_body(json.dumps(BODIES[0][1]))['stored'] | {'schema_version': 3}
    with pytest.raises(ValidationError, match='judgment'):
        report.validate(body)
    current = model_profile.judgment_identity()
    del current['profile_sha256']
    with pytest.raises(ValidationError, match='profile_sha256'):
        report.validate(body | {'judgment': current})


def test_loading_retains_unknown_historical_metadata():
    body = BODIES[0][1] | {'unknown_historical_field': 'preserved'}
    assert report.load_report_body(json.dumps(body))["stored"] == body | {'schema_version': 1}


@pytest.mark.parametrize(('field', 'value'), [
    ('relative', {'call': '跑输', 'confidence': 65}),
    ('producer', {'kind': 'external', 'key_id': 1, 'submission_id': 1, 'account_aware': False}),
    ('material_sha256', 'a' * 64),
    ('review_binding', {'draft_sha256': 'b' * 64, 'material_sha256': 'a' * 64,
                        'completed': True, 'pending_issue_ids': []}),
])
def test_historical_fields_are_readable_but_rejected_in_current_reports(field, value):
    current = {'schema_version': 3, 'code': '600519.SH', 'name': '贵州茅台', 'period': '2025-12-31',
               'judgment': model_profile.judgment_identity()}
    report.validate(current)
    historical = current | {field: value}
    assert report.load_report_body(json.dumps(historical))[field] == value
    with pytest.raises(ValidationError, match=field):
        report.validate(historical)
    with pytest.raises(ValidationError, match='schema_version'):
        report.validate(current | {'schema_version': 1})


def test_legacy_defaults_preserve_missing_identity_and_original_fields():
    # Minimal pre-profile identity and financial row from the annual-report excerpt.
    source = {'judgment': {'contract': 1, 'surface_sha256': 'a' * 64},
              'table': [{'id': 'T.revenue', 'label': '营业总收入', 'unit': '亿元',
                         'values': {'2025-12-31': '1720.54'}}]}
    body = report.load_report_body(json.dumps(source))
    assert body['stored'] == source | {'schema_version': 1}
    assert 'profile_sha256' not in body['judgment']
    assert body['prior'] is body['parent_report_id'] is body['stance'] is body['stance_calc'] is body['valuation_calc'] is None
    assert body['risks'] == body['checkpoints'] == body['prior_status'] == body['open_questions'] == []
    assert 'series' not in body
    assert body['table'] == source['table']


@pytest.mark.parametrize(('bad', 'field'), [
    ({'stance': {'action': '回避', 'text': '核查', 'cites': {}}}, 'stance.cites'),
    ({'stance_calc': {'action': '等价格', 'price': True}}, 'stance_calc.price'),
    ({'valuation_calc': {'v2': []}}, 'valuation_calc.v2'),
    ({'valuation_calc': {'close': '12.3'}}, 'valuation_calc.close'),
    ({'valuation_calc': {'zones': {'support_below': 12.3, 'stretched_above': 17, 'inverted': 0}}},
     'valuation_calc.zones.inverted'),
    ({'prior': {'report_id': '1', 'period': '2025-12-31', 'question_added': False}}, 'prior.report_id'),
    ({'parent_report_id': False}, 'parent_report_id'),
    ({'table': [{'id': 'T.revenue', 'label': '营业总收入', 'unit': '亿元', 'values': {'2025-12-31': 1720.54}}]},
     'table.0.values.2025-12-31'),
    ({'risks': [{'text': 1}]}, 'risks.0.text'),
    ({'series': {'annual': {'rows': [{'id': 'revenue', 'values': {'2025-12-31': {
        'display': None, 'unreconciled': True}}}], 'periods': ['2025-12-31']},
        **{k: {'rows': [], 'periods': []} for k in ('balance', 'quarterly', 'ttm')}}},
     'series.annual.rows.0.values.2025-12-31.unreconciled'),
])
def test_invalid_frozen_fields_are_rejected_on_write_and_read(tmp_path, bad, field):
    from a_share_research import db

    # Change one type at a time. Direct writes must enforce the publication contract too.
    core = {'code': '600519.SH', 'name': '贵州茅台', 'period': '2025-12-31', 'schema_version': 3,
            'judgment': model_profile.judgment_identity()}
    conn = db.migrate_database(tmp_path / 'app.db')
    run = db.create_run(conn, core['code'])
    try:
        with pytest.raises(ValidationError, match=field):
            db.save_report(conn, run, core['code'], core['name'], core['period'], True, None, core | bad)
        assert not conn.execute('SELECT 1 FROM reports').fetchone()
    finally:
        conn.close()
    with pytest.raises(ValidationError, match=field):
        report.load_report_body(json.dumps(bad))
    with pytest.raises(ValidationError, match=field):
        report.load_report_body(json.dumps([3, *bad.values(), None]), fields=(*bad, 'summary'))


def test_unversioned_excerpt_is_readable_but_cannot_be_published(tmp_path):
    from a_share_research import db

    excerpt = {'code': '600519.SH', 'name': '贵州茅台', 'period': '2025-12-31'}
    assert report.load_report_body(json.dumps(excerpt))['schema_version'] == 1
    conn = db.migrate_database(tmp_path / 'app.db')
    try:
        run = db.create_run(conn, excerpt['code'])
        with pytest.raises(ValidationError, match='judgment'):
            db.save_report(conn, run, excerpt['code'], excerpt['name'], excerpt['period'], False, None, excerpt)
        assert not conn.execute('SELECT 1 FROM reports').fetchone()
    finally:
        conn.close()


def test_document_projection_must_start_from_an_object():
    with pytest.raises(ValidationError):
        report.load_report_body('[{}, {}]', only=('document', 'sources'))


def test_current_report_allows_omitting_material_replay_and_review_binding(tmp_path):
    from a_share_research import db

    current = {
        'schema_version': 3,
        'code': '600519.SH',
        'name': '贵州茅台',
        'period': '2025-12-31',
        'judgment': model_profile.judgment_identity(),
        'verdict': '值得继续研究',
        'summary': '经营现金流与利润匹配。',
        'risks': [],
        'memo': '## 结论\n经营现金流与利润匹配。',
        'evidence_index': [{'section': 'summary', 'text': '经营现金流与利润匹配。', 'cites': []}],
        'gaps': [],
        'announcement_searches': [],
        'methods_used': [],
    }
    for omitted in ('material_sha256', 'replay_of', 'review_binding'):
        assert omitted not in current
    report.validate(current)

    conn = db.migrate_database(tmp_path / 'current.db')
    try:
        run_id = db.create_run(conn, current['code'])
        db.save_report(conn, run_id, current['code'], current['name'], current['period'],
                       True, current['verdict'], current)
        raw = conn.execute('SELECT body FROM reports WHERE run_id = ?', (run_id,)).fetchone()[0]
    finally:
        conn.close()
    loaded = report.load_report_body(raw)
    assert loaded['stored'] == current
    assert 'material_sha256' not in loaded and 'replay_of' not in loaded and 'review_binding' not in loaded

    historical = current | {
        'schema_version': 1,
        'material_sha256': 'a' * 64,
        'replay_of': 42,
        'review_binding': {
            'draft_sha256': 'b' * 64,
            'material_sha256': 'a' * 64,
            'completed': True,
            'pending_issue_ids': [],
        },
    }
    loaded_hist = report.load_report_body(json.dumps(historical, ensure_ascii=False))
    assert loaded_hist['stored']['material_sha256'] == 'a' * 64
    assert loaded_hist['stored']['replay_of'] == 42
    assert loaded_hist['stored']['review_binding']['completed'] is True


def test_report_schema_describes_public_views():
    from a_share_research.contract import JUDGMENT_CONTRACT, MIN_INDEPENDENT_SECOND_CHECK_CONTRACT
    assert report.SCHEMA_VERSION == 3 and JUDGMENT_CONTRACT >= MIN_INDEPENDENT_SECOND_CHECK_CONTRACT == 26
    properties = set(report._CURRENT_ADAPTER.json_schema()['properties'])
    assert {'summary', 'risks', 'checkpoints'} <= properties and set(report.FAILED_FIELDS) <= properties
    assert set(report.CARD_FIELDS) <= set(report.COMPACT_FIELDS)
    for view in (report.COMPACT_FIELDS, report.CARD_FIELDS, report.FAILED_FIELDS):
        assert view and len(set(view)) == len(view)
