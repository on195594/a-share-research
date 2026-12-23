"""V3 uses captured production records and prices; only eligibility metadata is mutated."""
import json
import sqlite3
from copy import deepcopy
from pathlib import Path

import pytest

from a_share_research import valuation
from support import offline_scoring
from support.batches import ranked_groups

offline = offline_scoring.load()

DATA = Path(__file__).with_name('data')
CAPTURE = json.loads((DATA / 'hypotheses_v3.json').read_text())
CAPTURE['batch']['h1_meta'] = CAPTURE['batch'].pop('selection')['ranking']
CAPTURE['batch']['groups'] = ranked_groups(CAPTURE['batch']['h1_meta']['order'])
V0 = json.loads((DATA / 'validation_v0.json').read_text())
OLD = json.loads((DATA / 'valuation-stored-20261101.json').read_text())['records'][2]['valuation_calc']
NEW = json.loads(next(r['body'] for r in CAPTURE['reports'] if r['id'] == 70))['valuation_calc']


@pytest.fixture
def conn():
    database = sqlite3.connect(':memory:')
    database.row_factory = sqlite3.Row
    for table in ('runs', 'reports', 'scan_events'):
        rows = CAPTURE[table]
        columns = list(rows[0])
        generated = "company_key TEXT GENERATED ALWAYS AS (substr(code,1,6)) VIRTUAL"
        if table == 'runs':
            generated += ", is_feedback INTEGER GENERATED ALWAYS AS (json_extract(request, '$.feedback') IS NOT NULL) VIRTUAL"
        database.execute(f"CREATE TABLE {table} ({','.join(columns)},{generated})")
        database.executemany(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                             [[r[c] for c in columns] for r in rows])
    yield database
    database.close()


def test_direction_uses_two_real_600900_calcs_at_one_real_close():
    # Old calc is the 11-01 evaluation capture, not asserted to be the live prior card.
    day, close = '2026-11-02', NEW['close']
    result = offline.h3_direction(OLD, NEW, close, day)
    expected = valuation.at(NEW, close, day)['annual_returns']['中性'] - valuation.at(OLD, close, day)['annual_returns']['中性']
    assert result['delta'] == pytest.approx(expected)
    assert result['direction'] == '下调'
    assert offline.h3_direction(NEW, OLD, close, day)['direction'] == '上调'
    assert offline.h3_direction(NEW, NEW, close, day)['direction'] == '不变'


def test_prior_card_excludes_feedback_replay_and_completion_at_cutoff(conn):
    original = offline.load_h3_samples(conn)[0]
    # Eligibility mutations of real records. Feedback report 10 is newer than report 4.
    conn.execute('UPDATE runs SET replay_of=1 WHERE id=(SELECT run_id FROM reports WHERE id=48)')
    assert offline.load_h3_samples(conn)[0]['prior_report'] == 4
    conn.execute('UPDATE runs SET replay_of=NULL, finished_at=? WHERE id=(SELECT run_id FROM reports WHERE id=48)',
                 (original['created'],))
    assert offline.load_h3_samples(conn)[0]['prior_report'] == 4  # strictly before, not <=
    conn.execute("UPDATE runs SET kind='correction' WHERE id=(SELECT run_id FROM reports WHERE id=4)")
    assert offline.load_h3_samples(conn)[0]['prior_report'] != 4


def market(batch):
    mark = batch['marks']['latest']
    return [mark['date']], {mark['date']: mark['benchmarks']['H00906.CSI']['value']}, {
        code: {mark['date']: value['close'] * value['adj']} for code, value in mark['prices'].items()}


def test_h1_real_open_to_close_and_bottom_minus_top():
    batch = CAPTURE['batch']
    result = offline.score_h1_batch(batch, *market(batch))
    groups = result['horizons']['latest']
    top, bottom = offline.ranking_halves(batch)
    mark = batch['marks']['latest']
    def mean(codes):
        return sum(mark['prices'][code]['close'] * mark['prices'][code]['adj'] /
                   (batch['entry']['prices'][code]['open'] * batch['entry']['prices'][code]['adj']) - 1
                   for code in codes) / len(codes)
    assert groups['difference'] == pytest.approx(mean(bottom) - mean(top))
    assert groups['difference'] > 0  # frozen real 11-02 open/close capture
    assert groups['TOP']['n'] == len(top) and groups['BOTTOM']['n'] == len(bottom)
    assert all(set(row['returns']) == {'latest'} for row in result['rows'])
    benchmark_return = mark['benchmarks']['H00906.CSI']['value'] / batch['entry']['benchmarks']['H00906.CSI']['value'] - 1
    assert groups['TOP']['mean'] == pytest.approx(mean(top) - benchmark_return)


def test_h1_unfilled_counted_not_treated_as_zero_return():
    batch = deepcopy(CAPTURE['batch'])
    code = offline.ranking_halves(batch)[0][0]
    batch['entry']['prices'][code]['filled'] = False  # execution eligibility, prices unchanged
    result = offline.score_h1_batch(batch, *market(batch))
    assert result['unfilled'] == {'TOP': 1, 'BOTTOM': 0}
    assert code not in [row['code'] for row in result['rows']]
    assert result['horizons']['latest']['TOP']['n'] == 8


def test_h3_mature_outcome_direction_and_rate_denominator(conn):
    # Real 61-session stock/CSI300 capture tests the pure scoring clock/sign only;
    # this is NOT a production H00906 outcome, nor an investment validation sample.
    capture = json.loads((DATA / '600900-61d.json').read_text())
    raw = {r['trade_date']: r['close'] for r in capture['stock']}
    bench = {r['trade_date']: r['close'] for r in capture['benchmark']}
    days = sorted(raw)
    sample = offline.load_h3_samples(conn)[0] | {
        'prior_calc': OLD, 'followup_calc': NEW,
        'completed': '2026-07-20T09:00:00+08:00', 'announced': '2026-07-10'}
    row = offline.score_h3_sample(sample, days, bench, raw, raw)  # no ex-rights in capture
    assert row['result']['date'] == days[60]
    assert row['result']['excess'] > 0 and row['direction'] == '下调'
    assert row['consistent'] is False
    up = offline.score_h3_sample(sample | {'prior_calc': NEW, 'followup_calc': OLD}, days, bench, raw, raw)
    assert up['direction'] == '上调' and up['consistent'] is True
    late = offline.score_h3_sample(sample | {'announced': '2026-07-09'}, days, bench, raw, raw)
    flat = offline.score_h3_sample(sample | {'prior_calc': NEW}, days, bench, raw, raw)
    assert late['result'] is not None and late['consistent'] is None
    assert flat['direction'] == '不变' and flat['consistent'] is None
    summary = {g['direction']: g for g in offline.summarize_h3([row, up, late, flat])}
    assert summary['下调']['n'] == summary['下调']['matured'] == 2
    assert summary['下调']['eligible'] == 1 and summary['下调']['consistency'] == 0
    assert summary['上调']['consistency'] == 1
    assert summary['不变']['eligible'] == 0 and summary['不变']['consistency'] is None
    # A lagging benchmark prevents maturation even when the stock calendar has 61 bars.
    pending = offline.score_h3_sample(sample, days, {d: v for d, v in bench.items() if d < days[-1]}, raw, raw)
    assert pending['result'] is None
    # Unequal direction counts: two misses and one hit, not the mean of the two rates.
    assert offline.overall_h3([row, row, up, late, flat, pending]) == {
        'consistent': 1, 'eligible': 3, 'consistency': pytest.approx(1 / 3)}
    assert offline.overall_h3([late, flat, pending]) == {'consistent': 0, 'eligible': 0, 'consistency': None}
