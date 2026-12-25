"""Research stance (V4): structure, the program-owned wait price, and frozen scoring inputs.

Tables are the captured 603606 report 37 and 600519 annual-report material; scenario inputs come from
support.valuation (real report_rc estimates used as test-only hypotheses).
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from support.continuation import insert_captured_report
from a_share_research import checking, db, research_mcp, reading, research, research_queries, service, stance, valuation
from a_share_research.material import Material
from a_share_research.sources import Document
from support.reports import MATERIAL, report
from support.valuation import BODY, assumptions, with_probabilities
from support.stance import ADD, EVIDENCE, FLIP_SAMPLES

BOUNDARY_RUNS = json.loads((Path(__file__).parent / "data/stance-boundary-20261105.json").read_text())


def material(table=None):
    return Material(BODY['code'], BODY['name'], Document(**BODY['document']), {}, {},
                    deepcopy(table or BODY['table']), BODY['market_date'])


def stance_problems(value, table=None, valuation_value=None):
    return stance.problems(value, table or BODY['table'], valuation_value or assumptions(), BODY['market_date'])


def test_fixture_stance_passes_and_schema_names_next_period():
    assert not [p for p in checking.check(report(), MATERIAL) if p['where'] == 'stance']
    assert stance_problems(ADD) == []
    assert stance_problems(EVIDENCE)  # Legacy trigger stays read-only.
    pending = {k: v for k, v in EVIDENCE.items() if k != "trigger"}
    assert stance_problems(pending) == []
    draft = report()
    draft["stance"] = {k: draft["stance"][k] for k in ("text", "cites")} | {"action": "等证据"}
    draft["gaps"] = [" "]
    assert any(p["where"] == "gaps" for p in checking.check(draft, MATERIAL))
    draft["gaps"] = ["尚无下半年经营现金流数据"]
    assert not any(p["where"] in ("stance", "gaps") for p in checking.check(draft, MATERIAL))
    assert research.stance_calc(pending, None, MATERIAL.market_date) == {"action": "等证据"}
    schema = research_mcp.author_prompt(material())["prompt"]
    assert '"stance"' in schema and '"period": "2026-09-30"' in schema and 'probability' in schema


@pytest.mark.parametrize('change,needle', [
    ({'action': '持有'}, 'stance.action'),
    ({'trigger': None}, 'trigger'),
    ({'trigger': {'metric': 'T.nope', 'period': '2026-09-30', 'op': '>=', 'value': 0}}, 'T.* 行标识'),
    ({'trigger': {'metric': 'T.op_cash', 'period': '2026-12-31', 'op': '>=', 'value': 0}}, '2026-09-30'),
    ({'trigger': {'metric': 'T.op_cash', 'period': '2026-09-30', 'op': '>', 'value': 0}}, '>= 或 <='),
    ({'trigger': {'metric': 'T.op_cash', 'period': '2026-09-30', 'op': '>=', 'value': '0'}}, '有限数字'),
    ({'trigger': {'metric': 'T.op_cash', 'period': '2026-09-30', 'op': '>=', 'value': True}}, '有限数字'),
])
def test_evidence_trigger_contract(change, needle):
    change = {('add_trigger' if k == 'trigger' else k): v for k, v in change.items()}
    assert any(needle in p for p in stance_problems(ADD | change))


def test_wait_price_is_program_owned_and_must_be_coherent():
    wait = {'action': '等价格', 'text': '期望回报尚未达到门槛。', 'cites': [{'ref': 'T.op_cash', 'period': '2026-06-30'}]}
    # Captured close 36.03 is above the v2 hurdle price (~30.50 at 25/50/25): a coherent price wait.
    price, problem = stance.wait_price(assumptions(), BODY['table'], BODY['market_date'])
    assert problem is None and price == pytest.approx(30.502715198880022)
    assert stance_problems(wait) == []
    assert any('price' in p for p in stance_problems(wait | {'price': 30}))
    assert any('未定价' in p for p in stance_problems(wait, valuation_value=report()['valuation']))
    # Mutation: the same close against a 30% smaller market value clears the hurdle, so waiting is incoherent.
    cheap = deepcopy(BODY['table'])
    row = next(r for r in cheap if r['id'] == 'M.total_mv')
    row['values'] = {k: str(round(float(v) * .7, 2)) for k, v in row['values'].items()}
    assert any('等价格不成立' in p for p in stance_problems(wait, table=cheap))
    # The hurdle follows the probabilities: weight on the richest case (中性 here) raises it.
    low, _ = stance.wait_price(with_probabilities(assumptions(), (90, 5, 5)), BODY['table'], BODY['market_date'])
    high, _ = stance.wait_price(with_probabilities(assumptions(), (5, 90, 5)), BODY['table'], BODY['market_date'])
    assert low is not None and high is not None and high > price > low


def test_stance_text_figures_still_need_sources():
    draft = report()
    draft['stance']['text'] = '经营现金流需恢复到888.88亿元以上。'
    assert any(p['where'] == 'stance' and '888.88' in p['problem'] for p in checking.check(draft, MATERIAL))
    draft['stance']['cites'] = []
    assert any(p['where'] == 'stance' and '没有出处' in p['problem'] for p in checking.check(draft, MATERIAL))


def test_stance_calc_freezes_scoring_inputs():
    calc = valuation.compute(assumptions(), BODY['table'], BODY['market_date'])
    frozen = research.stance_calc({'action': '等价格', 'text': 't', 'cites': []}, calc, '2026-10-26')
    assert frozen == {'action': '等价格', 'price': calc['v2']['support_below'], 'valid_until': '2027-04-26'}
    assert research.stance_calc({'action': '等价格'}, calc, '2026-08-31')['valid_until'] == '2027-02-28'
    frozen_add = research.stance_calc(ADD, calc, '2026-10-26')
    assert frozen_add == {'action': '现在分批', 'add_trigger': ADD['add_trigger']}
    assert frozen_add['add_trigger'] is not ADD['add_trigger']
    assert research.stance_calc({'action': '现在分批'}, calc, '2026-10-26') == {'action': '现在分批'}


# --- Boundary Stance Tests ---

def test_flipping_reruns_against_the_five_percent_band():
    xinru = [r for r in BOUNDARY_RUNS if r["code"] == "002946.SZ"]
    assert [r["action"] for r in xinru] == ["现在分批", "等价格", "等价格"]
    assert [stance.on_boundary(r["valuation_calc"]) for r in xinru] == [True, True, False]
    assert all(stance.on_boundary(r["valuation_calc"]) for r in BOUNDARY_RUNS if r["code"] == "601899.SH")


def test_edges_of_the_band():
    assert stance.on_boundary({"close": 105, "v2": {"support_below": 100}}) is True
    assert stance.on_boundary({"close": 105.01, "v2": {"support_below": 100}}) is False
    assert stance.on_boundary({"close": 94.99, "v2": {"support_below": 100}}) is False


# --- Stance Flip Sensitivity Tests ---

@pytest.mark.parametrize('sample', FLIP_SAMPLES, ids=lambda s: str(s['report_id']))
def test_real_distance_reaches_close_and_matches_hurdle_side(sample):
    calc = sample['valuation_calc']
    original = deepcopy(calc)
    distance = stance.flip_distance(calc)
    assert distance is not None
    margin = calc["close"] / calc["v2"]["support_below"] - 1
    assert (distance > 0) == (margin > 0)
    assert (distance < 0) == (margin < 0)
    assert (sample['action'] == '等价格') == (distance > 0)
    total = sum(weight * (calc['scenarios'][name]['exit_cap'] * (1 + distance)
                          + calc['scenarios'][name]['dividends'])
                for name, weight in calc['v2']['probabilities'].items())
    hurdle = calc['close'] * total / (calc['market_cap'] * (1 + calc['r']) ** calc['horizon'])
    assert hurdle == pytest.approx(calc['close'], rel=1e-6)
    assert calc == original
    view = reading.stance_decision({'text': '', 'cites': [], 'action': sample['action']}, {}, calc)
    assert view['flip_distance'] == distance


@pytest.mark.parametrize('price_factor,day', [(1, '2026-11-05'), (1.2, '2027-01-30')])
def test_service_projects_report_and_current_basis_without_writing(tmp_path, price_factor, day):
    sample = FLIP_SAMPLES[0]
    calc = sample['valuation_calc']
    conn = db.migrate_database(tmp_path / 'flip.db')
    code = sample['code'][:6]
    run = service.submit(conn, code, 'flip-sample')
    body = {'valuation_calc': calc, 'stance': {'action': sample['action'], 'text': '', 'cites': []}}
    insert_captured_report(conn, run, sample['code'], code, '2026-09-30', True, '需要谨慎', body)
    db.update_run(conn, run, status='done')
    close = calc['close'] * price_factor
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)",
                 (day, json.dumps({'closes': {code: {'last_close': close, 'last_close_date': day}}})))
    conn.execute('PRAGMA query_only=ON')
    before = conn.total_changes
    card = research_queries.company_card(conn, code)
    assert card['valuation_calc']['flip_distance'] == stance.flip_distance(calc)
    current = card['current']['valuation']
    distance = current['flip_distance']
    assert distance is not None
    total = sum(w * (s['exit_cap'] * (1 + distance) + s['dividends'])
                for name, w in calc['v2']['probabilities'].items() for s in [calc['scenarios'][name]])
    new_hurdle = calc['close'] * total / (calc['market_cap'] * (1 + calc['r']) ** current['horizon'])
    assert new_hurdle == pytest.approx(close, rel=1e-6)
    assert (distance > 0) == (close > current['v2']['support_below'])
    assert json.loads(conn.execute('SELECT body FROM reports').fetchone()[0]) == body
    assert conn.total_changes == before
    conn.close()
