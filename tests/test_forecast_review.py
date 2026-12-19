"""Read-only review diagnostics on captured report 103; boundary variants are tests, not performance evidence."""
import copy
import hashlib
import json
import sqlite3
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


def test_model_metadata_does_not_create_new_sample_slots(tmp_path):
    items = frozen(tmp_path / 'capture.db')
    original = copy.deepcopy(items)
    # Metadata-only variants of the captured forecasts exercise changed model routes.
    roles = offline.model_roles({'judgment': {'author': {'provider': 'openai-codex', 'model': 'gpt-6.1-sol', 'reasoning': 'high'},
                                                'reviewer': {'provider': 'google', 'model': 'gemini-3.8-flash'}}})
    changed = [dict(i, report=104, created='2026-11-06T09:13:05+08:00', models=roles, profile_sha256="b" * 64) for i in items]
    review = offline.forecast_review(offline.mark_first(items + changed))
    assert len(review['model_groups']) == 1  # A rerun under another model does not earn a new score.
    assert review['summary']['total'] == 2 and review['summary']['updates'] == 2
    assert review['model_groups'][0]['profile_sha256'] == '未记录'
    assert review['shadowed_model_groups'][0]['profile_sha256'] == 'b' * 64
    assert review['shadowed_model_groups'][0]['author'] == 'openai-codex / gpt-6.1-sol / high'
    assert len(review['items']) == 4
    assert items == original  # No diagnostics or altered score written back to frozen source records.
    # A later contract selection still precedes first-sample marking, preserving the existing contract semantics.
    selected = offline.mark_first(offline.filter_contract([dict(i, contract=1) for i in items] +
                                                                 [dict(i, contract=2) for i in changed], 2))
    group, = offline.forecast_review(selected)['model_groups']
    assert group['contract'] == 2 and group['author'].startswith('openai-codex')
    assert group['reviewer'].endswith('未记录')  # Never infer missing reasoning from current settings.


def test_offline_groups_follow_research_roles_not_capital_profile(tmp_path):
    from a_share_research.model_profile import judgment_identity

    first, second = frozen(tmp_path / 'capture.db')
    judgment = judgment_identity()
    a, b = [dict(item, **offline.scoring_identity({'judgment': judgment | {'profile_sha256': sha * 64}}))
            for item, sha in [(first, 'a'), (second, 'b')]]
    group, = offline.forecast_review([a, b])['model_groups']
    assert group['profile_sha256s'] == ['a' * 64, 'b' * 64] and group['total'] == 2
    assert len(list(offline.profile_groups([a, b]))) == 1
    for role in ('author', 'reviewer'):
        changed = copy.deepcopy(b)
        changed['models'][role]['max_tokens'] += 1
        assert len(offline.forecast_review([a, changed])['model_groups']) == 2
    legacy = [dict(row, models=offline.model_roles({})) for row in (a, b)]
    assert len(list(offline.profile_groups(legacy))) == 2
    zones = offline.summarize_zones([dict(r, rule='rule', zone='low', returns={}) for r in (a, b)])
    assert len(zones) == len(offline.ZONE_HORIZONS)
    assert zones[0]['observations'] == 2 and zones[0]['profile_sha256s'] == group['profile_sha256s']


def test_width_zero_missing_and_negative_denominators_are_explicit(tmp_path):
    item = frozen(tmp_path / 'capture.db')[0]
    # Minimal boundary variants, deliberately not production forecasts or financial observations.
    missing = dict(item, written=dict(item['written'], exact_values={}, values={}))
    assert offline.forecast_diagnostics(missing)['width_to_baseline'] is None
    written = dict(item['written'], unit='%', exact_values={item['base']: '0'})
    zero = dict(item, written=written, result={'status': 'scored', 'actual': 0})
    result = offline.forecast_diagnostics(zero)
    assert result['width_to_baseline'] is None and result['width_to_actual'] is None
    assert result['midpoint_absolute_error'] == 230
    negative = dict(zero, written=dict(written, exact_values={item['base']: '-100'}),
                    forecast=dict(item['forecast'], low=-110, high=-90), result={'status': 'scored', 'actual': -100})
    d = offline.forecast_diagnostics(negative)
    assert d['width_to_baseline'] == .2 and d['width_to_actual'] == .2
    assert d['midpoint_absolute_error'] == d['baseline_absolute_error'] == 0
    assert d['unit'] == '%' and d['difference_unit'] == '百分点'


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


def test_html_snapshot_is_escaped_readable_and_has_no_automatic_actions(tmp_path):
    items = frozen(tmp_path / 'capture.db')
    items[0]['name'] = '<script>alert(1)</script>'  # Explicit malicious-text variant.
    review = offline.forecast_review(items)
    path = tmp_path / 'review.html'
    offline.write_forecast_html(review, str(path))
    html = path.read_text()
    assert '&lt;script&gt;' in html and '<script>' not in html
    assert '未查询兑现' in html
    assert '<form' not in html and 'http-equiv="refresh"' not in html


def test_cli_frozen_has_no_provider_calls_and_emits_additive_json(tmp_path, monkeypatch):
    import sys
    path = database(tmp_path / 'capture.db')
    before = Path(path).read_bytes()
    def unexpected(*args, **kwargs):
        raise AssertionError('frozen review must not query financial or model providers')
    monkeypatch.setattr(offline, 'score_forecasts', unexpected)
    monkeypatch.setattr(offline.market, 'client', unexpected)
    output, page = tmp_path / 'review.json', tmp_path / 'review.html'
    monkeypatch.setattr(sys, 'argv', ['validation', '--database', path, '--forecasts', '--frozen',
                                    '--json', str(output), '--html', str(page)])
    offline.main()
    result = json.loads(output.read_text())
    assert result['summary']['scored'] == 0
    assert result['model_groups'][0]['total'] == 2
    assert result['forecasts'][0]['diagnostics']['width'] == 30
    assert Path(path).read_bytes() == before and page.exists()


def test_cli_all_compared_baselines_distorted(tmp_path, monkeypatch, caplog):
    import sys
    from a_share_research import material, sources
    from support.financials import CAPTURES, frames

    # Retrospective test on 卫星化学. Its captured 2021 operating cash flow
    # changed sign year over year, distorting the Q1 proportional baseline.
    captured = CAPTURES["002648"]
    financials = frames(captured)

    def through(period):
        return {k: frame[frame["end_date"] <= period] for k, frame in financials.items()}

    written = material.financial_table(through("2021-12-31"), {})
    forecast = {"metric": "T.op_cash", "period": "2022-03-31", "low": 10, "high": 15, "confidence": 75}
    body = {"table": written, "checkpoints": [{"text": "经营现金流", "forecast": forecast}]}
    path = database(tmp_path / "capture.db")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE reports SET code=?, name=?, body=?",
                     (captured["code"], "卫星化学", json.dumps(body)))
    monkeypatch.setattr(sources, "financials", lambda code: through(forecast["period"]))
    output, page = tmp_path / "review.json", tmp_path / "review.html"
    monkeypatch.setattr(sys, "argv", ["validation", "--database", path, "--forecasts",
                                     "--json", str(output), "--html", str(page)])
    with caplog.at_level("INFO", logger=offline.__name__):
        offline.main()

    summary = json.loads(output.read_text())["summary"]
    assert summary["scored"] == summary["compared"] == summary["distorted_compared"] == 1
    assert summary["clean_compared"] == 0 and summary["clean_beat_baseline"] is None
    assert "外推失真基线后胜过朴素预测：—（n=0）" in caplog.text
    assert "外推失真基线后 —，0 条" in page.read_text()


def test_percentage_differences_render_as_points_in_html(tmp_path):
    item = frozen(tmp_path / 'capture.db')[0]
    # Explicit percentage-unit boundary variant; not investment performance evidence.
    item = dict(item, written=dict(item['written'], unit='%', exact_values={item['base']: '20'}),
                forecast=dict(item['forecast'], low=20, high=30),
                result={'status': 'scored', 'actual': 24, 'baseline': 20, 'hit': True,
                        'beat_baseline': True, 'base_restated': False})
    page = tmp_path / 'points.html'
    offline.write_forecast_html(offline.forecast_review([item]), str(page))
    assert '10.0 百分点' in page.read_text()


def test_width_groups_never_mix_confidence_metric_or_unit(tmp_path):
    item = frozen(tmp_path / 'capture.db')[0]
    # Explicit cohort-boundary variants, not additional observed research outcomes.
    rows = [dict(item, forecast=dict(item['forecast'], confidence=c, metric=m),
                 written=dict(item['written'], unit=u))
            for c, m, u in [(60, 'T.profit', '亿元'), (75, 'T.profit', '亿元'),
                            (90, 'T.profit', '亿元'), (75, 'T.cash', '亿元'), (75, 'T.profit', '%')]]
    rows.append(dict(rows[0], first=False))
    group, = offline.forecast_review(rows)['model_groups']
    assert 'median_width_to_baseline' not in group and 'width_compared' not in group
    assert len(group['width_groups']) == 5
    for stratum in group['width_groups']:
        assert stratum['total'] == stratum['width_compared'] == 1
        assert stratum['scored'] == stratum['compared'] == 0
        assert stratum['pending'] == 1


def test_distorted_baseline_shadowed_models_and_confidence_coverage(tmp_path):
    item = frozen(tmp_path / 'capture.db')[0]
    base = item['base']
    prior_base, prior_period = f"{int(base[:4]) - 1}{base[4:]}", f"{int(item['forecast']['period'][:4]) - 1}{item['forecast']['period'][4:]}"
    sign_flip = dict(item, report=201, code='300475.SZ',
                     written=dict(item['written'], unit='亿元',
                                  exact_values={prior_base: '-0.5', prior_period: '14', base: '50'}),
                     forecast=dict(item['forecast'], metric='T.op_cash', low=40, high=70, confidence=60))
    neg_prior = dict(item, report=202, code='000657.SZ',
                     written=dict(item['written'], unit='亿元',
                                  exact_values={prior_base: '-0.2', prior_period: '4', base: '-5'}),
                     forecast=dict(item['forecast'], metric='T.op_cash', low=0, high=7, confidence=60))
    clean = dict(item, report=203, code='600938.SH',
                 written=dict(item['written'], unit='亿元',
                              exact_values={prior_base: '100', prior_period: '120', base: '110'}),
                 forecast=dict(item['forecast'], metric='T.op_cash', low=125, high=145, confidence=60))
    shadowed = dict(clean, report=204, first=False, contract=2,
                    models=offline.model_roles({'judgment': {'author': {'provider': 'openai-codex', 'model': 'gpt-6.1-sol', 'reasoning': 'high'},
                                                                'reviewer': {'provider': 'openai-codex', 'model': 'gpt-6.1-sol', 'reasoning': 'high'}}}))
    review = offline.forecast_review([sign_flip, neg_prior, clean, shadowed])
    assert review['items'][0]['diagnostics']['baseline_note'] == '基期与上年同期异号，比例外推失真'
    assert review['items'][1]['diagnostics']['baseline_note'] == '上年同期基期为负，比例外推失真'
    assert review['items'][2]['diagnostics']['baseline_note'] is None
    stratum, = review['model_groups'][0]['width_groups']
    assert stratum['width_compared'] == 3 and stratum['distorted_baselines'] == 2
    assert stratum['clean_width_compared'] == 1
    assert stratum['clean_median_width_to_baseline'] == pytest.approx(20 / 132)
    sg, = review['shadowed_model_groups']
    assert (sg['contract'], sg['reports'], sg['companies'], sg['updates']) == (2, 1, 1, 1)
    partitions = review['contract_summaries']
    assert {g['contract']: g['summary']['total'] for g in partitions} == {None: 3, 2: 0}
    assert [sum(level['total'] for level in g['confidence_coverage']) for g in partitions] == [
        g['summary']['total'] for g in partitions]
    cs, = review['contract_independent_first']
    assert (cs['contract'], cs['total'], cs['companies']) == (2, 1, 1)
    assert {c['confidence']: c['total'] for c in review['confidence_coverage']} == {60: 3, 75: 0, 90: 0}

    # Scored comparison keeps original beat_baseline while exposing distortion-excluded comparison.
    scored_distorted = dict(sign_flip, result={'status': 'scored', 'actual': 55.0, 'hit': True,
                                                'baseline': -1400.0, 'beat_baseline': True, 'restated': False})
    scored_clean = dict(clean, result={'status': 'scored', 'actual': 140.0, 'hit': True,
                                       'baseline': 132.0, 'beat_baseline': False, 'restated': False})
    scored_review = offline.forecast_review([scored_distorted, scored_clean])
    assert scored_review['summary']['compared'] == 2
    assert scored_review['summary']['beat_baseline'] == pytest.approx(0.5)
    assert scored_review['summary']['distorted_compared'] == 1
    assert scored_review['summary']['clean_compared'] == 1
    assert scored_review['summary']['clean_beat_baseline'] == pytest.approx(0.0)

    html_path = tmp_path / 'diag.html'
    offline.write_forecast_html(review, str(html_path))
    assert '外推失真基线' in html_path.read_text()

    # When a newer contract has both a new-company first forecast and a shadowed update under the same
    # model identity, shadowed_model_groups is empty while contract_independent_first must still render in HTML.
    c1_first = dict(clean, contract=1)
    c2_update = dict(c1_first, report=205, contract=2, created='2026-11-13T12:00:00+08:00')
    c2_new = dict(c2_update, report=206, code='000001.SZ')
    mixed = offline.forecast_review(offline.mark_first([c1_first, c2_update, c2_new]))
    assert mixed['shadowed_model_groups'] == []
    assert [(x['contract'], x['total']) for x in mixed['contract_independent_first']] == [(2, 2)]
    mixed_html = tmp_path / 'mixed.html'
    offline.write_forecast_html(mixed, str(mixed_html))
    assert '按契约独立去重' in mixed_html.read_text()


FEEDBACK = json.loads(Path(__file__).with_name('data').joinpath('research-methods.json').read_text())['reports'][0]['request']


@pytest.mark.parametrize('request_json', [None, '{}', json.dumps({'question': '', 'feedback': None, 'parent_report_id': None})],
                         ids=['legacy-null', 'empty', 'current'])
def test_corrections_are_dropped_before_first_forecast_marking(tmp_path, request_json):
    assert FEEDBACK['feedback'] and FEEDBACK['parent_report_id']  # Real correction request of production run 17.

    def stored(name, correction_request):
        path = tmp_path / f'{name}.db'
        conn = db.migrate_database(path)
        # Marked variant: a correction finished an hour before report 103 and carries its captured checkpoints.
        earlier = '2026-11-05T08:13:05+08:00'
        for run_id, created, request in ((90, earlier, json.dumps(correction_request, ensure_ascii=False)),
                                         (CAPTURE['id'], CAPTURE['created_at'], request_json)):
            conn.execute('INSERT INTO runs(id,kind,code,status,created_at,intent,request) VALUES (?,?,?,?,?,?,?)',
                         (run_id, 'research', CAPTURE['code'], 'done', created,
                          'feedback' if run_id == 90 and correction_request.get('feedback') else 'user_question', request))
            conn.execute('INSERT INTO reports(id,run_id,code,name,period,passed,body,created_at) VALUES (?,?,?,?,?,?,?,?)',
                         (run_id, run_id, CAPTURE['code'], CAPTURE['body']['name'], CAPTURE['period'], 1,
                          json.dumps(CAPTURE['body'], ensure_ascii=False), created))
        conn.commit()
        conn.close()
        return str(path)

    path = stored('correction', FEEDBACK)
    for contract in (None, 0):
        items = offline.load_forecasts(path, contract)
        assert [(i['report'], i['first']) for i in items] == [(CAPTURE['id'], True)] * 2
    # Mutual check: the same earlier run without feedback is ordinary research and takes the first slot.
    plain = offline.load_forecasts(stored('plain', FEEDBACK | {'feedback': None}))
    assert sorted((i['report'], i['first']) for i in plain) == [(90, True)] * 2 + [(CAPTURE['id'], False)] * 2
