"""Read-only review diagnostics on captured report 103; boundary variants are tests, not performance evidence."""
import copy
import hashlib
import json
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from a_share_research import db
from support import offline_scoring

offline = offline_scoring.load()

CAPTURE = json.loads(Path(__file__).with_name('data').joinpath('k7a-forecast-report.json').read_text())['report']


def database(path):
    with closing(db.migrate_database(path)) as conn, conn:
        run_id = db.create_run(conn, CAPTURE['code'], status='done')
        conn.execute('INSERT INTO reports (id,run_id,code,name,period,created_at,body,passed) VALUES (?,?,?,?,?,?,?,1)',
                     (CAPTURE['id'], run_id, CAPTURE['code'], CAPTURE['body']['name'], CAPTURE['period'],
                      CAPTURE['created_at'], json.dumps(CAPTURE['body'])))
    return str(path)


def frozen(path):
    return offline.frozen_forecasts(offline.load_forecasts(database(path)), date(2026, 11, 12))


def test_captured_forecasts_keep_width_units_and_pending_outcomes(tmp_path):
    path = tmp_path / 'capture.db'
    items = frozen(path)
    before = path.read_bytes()
    review = offline.forecast_review(items)
    assert path.read_bytes() == before
    # Frozen complete blind output from HEAD e0e45dc on report 103, excluding the rendering clock.
    historical = {k: v for k, v in review.items() if k != 'generated_at'}
    assert hashlib.sha256(json.dumps(historical, sort_keys=True, ensure_ascii=False).encode()).hexdigest() == (
        '269b1d8f0e72da466946baf49d3071799afeac67a49d067a0b77aeaf9236dc31')
    assert review['summary']['scored'] == 0
    assert review['summary']['pending'] == 2
    assert [i['diagnostics']['width'] for i in review['items']] == [30, 60]
    for i in review['items']:
        d = i['diagnostics']
        assert d['unit'] == d['difference_unit'] == '亿元'
        assert d['width_to_baseline'] == pytest.approx(d['width'] / abs(d['baseline']))
        assert d['midpoint_absolute_error'] is None and d['width_to_actual'] is None
    group, = review['model_groups']
    assert group['author'] == '未记录 / 未记录 / 未记录'
    assert group['reviewer'] == group['author']
    assert (group['reports'], group['companies'], group['periods'], group['total']) == (1, 1, 1, 2)
    assert group['beat_baseline'] is None and group['compared'] == 0
    # An ended period without lookup must not be declared still pending or unavailable.
    ended = offline.frozen_forecasts(items, date(2027, 1, 1))
    assert offline.forecast_review(ended)['summary']['unchecked'] == 2


def test_scored_diagnostics_use_real_disclosed_quarter_without_changing_score():
    rows = {r['id']: r for r in json.loads(Path(__file__).with_name('data').joinpath('validation_v0.json').read_text())['forecast_table']}
    # Same retrospective deterministic test as test_validation; not prospective model success evidence.
    f = {'metric': 'T.revenue', 'period': '2026-09-30', 'low': 95, 'high': 105, 'confidence': 75}
    score = offline.score_forecast(f, '2026-06-30', rows['T.revenue'], rows['T.revenue'])
    original = copy.deepcopy(score)
    d = offline.forecast_diagnostics({'forecast': f, 'base': '2026-06-30', 'written': rows['T.revenue'], 'result': score})
    assert d['width'] == 10
    assert d['midpoint_absolute_error'] == pytest.approx(abs(100 - score['actual']))
    assert d['baseline_absolute_error'] == pytest.approx(abs(score['baseline'] - score['actual']))
    assert score == original
