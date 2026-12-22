"""Scenario arithmetic on production report 37 and captured 603606 sell-side estimates."""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
import json

import pytest
from pydantic import ValidationError

from a_share_research import checking, drafts, memo, research_mcp, research, stance, valuation
from a_share_research.material import Material
from a_share_research.research_tools import ResearchTools
from a_share_research.sources import Document
from support import memos
from support.reports import MATERIAL, report
from support.valuation import BODY, ROWS, STORED, assumptions, with_probabilities
from support.valuation import material


@pytest.mark.parametrize('record', [r for r in STORED if not r['valuation_calc'].get('not_priced')])
def test_at_reproduces_real_stored_compute_exactly(record):
    calc = record['valuation_calc']
    original = deepcopy(calc)
    computed = valuation.compute(with_probabilities(record['valuation']), record['table'], record['market_date'])
    rolled = valuation.at(calc, calc['close'], calc['as_of'])
    assert rolled['annual_returns'] == {n: calc['scenarios'][n]['annual_return'] for n in valuation.SCENARIOS}
    assert rolled['annual_returns'] == {n: computed['scenarios'][n]['annual_return'] for n in valuation.SCENARIOS}
    assert {k: rolled[k] for k in calc['zones']} == computed['zones'] == calc['zones']
    assert rolled['zone'] == computed['zone'] == calc['zone']
    assert rolled['horizon'] == calc['horizon']
    assert (rolled['as_of'], rolled['close']) == (calc['as_of'], calc['close'])
    assert calc == original
    json.dumps(rolled, allow_nan=False)


def test_at_rolls_lines_and_returns_without_changing_terminal_totals():
    calc = STORED[2]['valuation_calc']  # Captured 600900 report, initially stretched.
    rolled = valuation.at(calc, calc['close'], '2027-10-30')
    assert rolled['support_below'] > calc['zones']['support_below']
    assert rolled['stretched_above'] > calc['zones']['stretched_above']
    assert calc['zone'] == '测算透支区' and rolled['zone'] == '中性区'
    assert rolled['horizon'] < calc['horizon']
    assert rolled['annual_returns']['中性'] > calc['scenarios']['中性']['annual_return']
    # Price mutation isolates cap scaling from the date roll; zone lines do not move with price.
    lower = valuation.at(calc, calc['close'] / 2, '2027-10-30')
    assert lower['support_below'] == rolled['support_below']
    assert lower['stretched_above'] == rolled['stretched_above']
    assert lower['zone'] == '测算支持区'
    for name, scenario in calc['scenarios'].items():
        expected = ((scenario['exit_cap'] + scenario['dividends']) / (calc['market_cap'] / 2)) ** (1 / rolled['horizon']) - 1
        assert lower['annual_returns'][name] == pytest.approx(expected, abs=1e-14)
    for offset in (0, 1):
        day = (date.fromisoformat(calc['exit_date']) + timedelta(days=offset)).isoformat()
        expired = valuation.at(calc, calc['close'], day)
        assert expired['zone'] is None and expired['annual_returns'] is None
        assert '退出日' in expired['reason']


@pytest.mark.parametrize('mutation', ['missing', 'error', 'not_priced', 'negative_total', 'bad_rate', 'bad_close', 'bad_date'])
def test_at_uncomputable_real_record_mutations(mutation):
    calc = deepcopy(STORED[0]['valuation_calc'])
    close, day = calc['close'], calc['as_of']
    if mutation == 'missing':
        del calc['scenarios']['中性']['exit_cap']
    elif mutation == 'error':
        calc['error'] = '缺少行情'
    elif mutation == 'not_priced':
        calc = STORED[1]['valuation_calc']
    elif mutation == 'negative_total':
        calc['scenarios']['保守']['exit_cap'] *= -1
    elif mutation == 'bad_rate':
        calc['r'] = -1
    elif mutation == 'bad_close':
        close = float('nan')
    else:
        day = 'invalid'
    result = valuation.at(calc, close, day)
    assert all(result[k] is None for k in ('annual_returns', 'support_below', 'stretched_above', 'inverted', 'zone', 'horizon'))
    assert result['reason']
    json.dumps(result, allow_nan=False)


def test_at_inverted_and_zero_total_mutations():
    calc = deepcopy(STORED[0]['valuation_calc'])
    calc['scenarios']['保守']['exit_cap'] = calc['scenarios']['乐观']['exit_cap']
    result = valuation.at(calc, calc['close'], calc['as_of'])
    assert result['inverted'] is True and result['zone'] is None
    assert result['annual_returns'] is not None and 'reason' not in result
    calc['scenarios']['保守']['exit_cap'] = -calc['scenarios']['保守']['dividends']
    result = valuation.at(calc, calc['close'], calc['as_of'])
    assert result['annual_returns']['保守'] == -1 and result['support_below'] == 0


def test_complete_hand_calculation():
    value = assumptions()
    calc = valuation.compute(value, BODY['table'], BODY['market_date'])
    # Independent worksheet: report37 close=36.03, cap=297.18亿元, 2025 profit=12.71亿元.
    # 2026-10-26 -> 2029-04-30 is 917 days, hence 917/365.25 = 2.510609171800137 years.
    # Neutral: 22.43*14.6=327.478; only Y1+Y2 dividends=(16.5+17.13)*.0129=.433827.
    # Total=327.911827; annual=(327.911827/297.18)^(365.25/917)-1=.03997467111448931.
    # Required price at 10%=36.03*327.911827/(297.18*1.1^(917/365.25))=31.29542902910213.
    assert calc['rule'] == 'valuation-v1'
    assert (calc['as_of'], calc['close'], calc['market_cap']) == ('2026-10-26', 36.03, 297.18)
    assert (calc['basis'], calc['base_year'], calc['base_profit'], calc['years']) == ('net_profit', 2025, 12.71, [2026, 2027, 2028])
    assert calc['exit_date'] == '2029-04-30'
    assert calc['horizon'] == pytest.approx(917 / 365.25, rel=1e-13)
    for name, expected in {
        '保守': [302.5242, .37797, .007625436113148957, 28.908543649436677],
        '中性': [327.478, .433827, .03997467111448931, 31.29542902910213],
        '乐观': [319.232, .465432, .029518635700347698, 30.511459087879146],
    }.items():
        assert list(calc['scenarios'][name].values()) == pytest.approx(expected, rel=1e-12)
    assert calc['zones']['support_below'] == pytest.approx(28.908543649436677)
    assert calc['zones']['stretched_above'] == pytest.approx(36.91241930826684)
    assert calc['zones']['inverted'] is False and calc['zone'] == '中性区'
    # Implied: (297.18*1.1^(917/365.25)-.433827)/14.6 = 25.827847994457166; table peak is 2025's 12.71.
    assert calc['implied'] == pytest.approx({'profit': 25.827847994457166, 'cagr': .2666235458671805, 'year': 2028,
                                            'history_peak': 12.71, 'history_peak_year': 2025,
                                            'vs_peak': 25.827847994457166 / 12.71})
    assert calc['bridge'] == pytest.approx({'profit_change': 22.43/12.71,
                                           'pe_change': 14.6/(297.18/12.71), 'dividend_share': .433827/297.18})
    assert calc['sensitivity']['profit_factors'] == [.8, .9, 1, 1.1, 1.2]
    assert calc['sensitivity']['exit_pe'] == [13.89, 14.6, 12.8]
    for factor, row in zip([.8, .9, 1, 1.1, 1.2], calc['sensitivity']['returns']):
        assert row == pytest.approx([((22.43*factor*pe+.433827)/297.18)**(365.25/917)-1
                                    for pe in (13.89, 14.6, 12.8)], abs=1e-14)
    # These explicit alternative calculations expose the two requested mutations.
    wrong_dividend = sum(value['scenarios']['中性']['profit']) * .0129
    assert calc['scenarios']['中性']['dividends'] != pytest.approx(wrong_dividend)
    assert calc['scenarios']['中性']['annual_return'] != pytest.approx((327.911827/297.18)**(1/3)-1)
    assert any('股本不变' in s for s in calc['assumptions'])
    assert calc['pe_reference'] is None and calc['consensus']['status'] == 'none'
    json.dumps(calc, allow_nan=False)


def test_consensus_real_rows_unit_deduplication_and_point_in_time():
    result = valuation.consensus(ROWS, [2026, 2027, 2028], '2026-10-31')
    assert result['status'] == 'ok'
    assert result['years'] == {
        '2026': {'median': 15.815, 'n_orgs': 14, 'min': 13.72, 'max': 19.49, 'oldest_days': 87},
        '2027': {'median': 20.065, 'n_orgs': 14, 'min': 15.58, 'max': 24.69, 'oldest_days': 87},
        '2028': {'median': 24.16, 'n_orgs': 13, 'min': 21.78, 'max': 28.95, 'oldest_days': 87},
    }
    # Same institution's October update supersedes August; input order/duplicates cannot count twice.
    assert valuation.consensus(list(reversed(ROWS)) + ROWS, [2026, 2027, 2028], '2026-10-31') == result
    earlier = valuation.consensus(ROWS, [2026, 2027, 2028], '2026-10-26')
    assert earlier['years']['2028'] == {'median': 24.485, 'n_orgs': 12, 'min': 22.43, 'max': 28.95, 'oldest_days': 82}
    huatai = [r for r in ROWS if r['org_name'] == '华泰证券']
    assert valuation.consensus(huatai, [2028], '2026-10-31')['years']['2028']['median'] == 21.78
    assert valuation.consensus(huatai, [2028], '2026-10-26')['years']['2028']['median'] == 24.03
    newest = next(r for r in huatai if r['quarter'] == '2028Q4' and r['report_date'] == '20261030')
    assert newest['np'] / newest['eps'] / 10000 == pytest.approx(8.25)
    assert valuation.consensus(ROWS, [2029], '2026-10-31') == {'status': 'none', 'years': {}, 'coverage': None}
    assert valuation.consensus(ROWS, [2026], '2027-02-01')['status'] == 'none'
    assert valuation.consensus([newest], [2028], '2027-01-28')['status'] == 'ok'  # day 90
    assert valuation.consensus([newest], [2028], '2027-01-29')['status'] == 'none'


def test_comparison_does_not_change_valuation_inputs():
    compare = valuation.consensus(ROWS, [2026, 2027, 2028], BODY['market_date'])
    frozen = deepcopy(compare)
    result = valuation.compute(assumptions(), BODY['table'], BODY['market_date'], consensus=compare)
    plain = valuation.compute(assumptions(), BODY['table'], BODY['market_date'])
    assert compare == frozen
    assert result['scenarios'] == plain['scenarios'] and result['zones'] == plain['zones']
    assert result['consensus']['neutral_vs_median']['2028'] == pytest.approx(22.43 / 24.485 - 1)
    unavailable = valuation.compute(assumptions(), BODY['table'], BODY['market_date'],
                                    consensus={'status': 'unavailable', 'reason': '限频'})
    assert unavailable['consensus']['status'] == 'unavailable'
    assert unavailable['scenarios'] == plain['scenarios']


def test_contract_reuses_citation_and_number_checks_and_requires_years():
    draft = report(valuation=assumptions())
    mat = material()
    assert not [p for p in checking.check(draft, mat) if p['where'].startswith('valuation')]
    # The rationale may restate its own scenario parameters; any other figure still needs a source.
    neutral = draft['valuation']['scenarios']['中性']
    own = f"中性情景2028年利润{neutral['profit'][2]:.2f}亿元、退出{neutral['exit_pe']:g}倍、概率{neutral['probability']}%。"
    draft['valuation']['rationale'][0]['text'] = own
    assert not [p for p in checking.check(draft, mat) if p['where'].startswith('valuation')]
    draft['valuation']['rationale'][0]['text'] = '基期归母净利润为9999.99亿元。'
    errors = checking.check(draft, mat)
    assert any(p['where'] == 'valuation.rationale[0]' and '9999.99' in p['problem'] for p in errors)
    draft['valuation']['rationale'][0]['cites'][0]['period'] = '2022-12-31'
    assert any(p['type'] == 'citation_calculation' for p in checking.check(draft, mat) if p['where'].startswith('valuation'))
    wrong = assumptions()
    wrong['years'] = [2025, 2026, 2027]
    assert any('[2026, 2027, 2028]' in p for p in valuation.problems(wrong, mat.table))
    wrong = assumptions()
    wrong['scenarios']['保守']['profit'][2] = wrong['scenarios']['乐观']['profit'][2] + 1
    assert any('保守 ≤ 中性 ≤ 乐观' in p for p in valuation.problems(wrong, mat.table))
    assert valuation.problems(assumptions(), mat.table) == []  # exit_pe need not be monotone
    draft = report(valuation=assumptions())
    draft['valuation']['rationale'] = []
    assert {p['where'] for p in checking.check(draft, MATERIAL)} == {'valuation', 'valuation.rationale'}


@pytest.mark.parametrize('field,value', [('payout_pct', -1), ('payout_pct', 101), ('payout_pct', True),
                                         ('basis', 'tp'), ('years', None), ('rationale', [])])
def test_bad_structure(field, value):
    draft = assumptions()
    draft[field] = value
    assert valuation.problems(draft, BODY['table'])


@pytest.mark.parametrize('value', [0, 201, float('nan'), float('inf'), True, '14.6'])
def test_invalid_exit_pe(value):
    draft = assumptions()
    draft['scenarios']['中性']['exit_pe'] = value
    assert any('exit_pe' in p for p in valuation.problems(draft, BODY['table']))


def test_missing_valuation_contract_is_rejected():
    draft = report()
    del draft['valuation']
    assert any(p['where'] == 'valuation' for p in checking.check(draft, MATERIAL))
    schema = research_mcp.author_prompt(material())["prompt"]
    assert '"years": [2026, 2027, 2028]' in schema
    assert 'report_rc' not in schema


def test_publish_and_review_target():
    mat = material()
    value = assumptions()
    value.pop("rationale")
    decision = memos.decision(mat) | {"valuation": value}
    result = drafts.published(memo.parse(memos.TEXT, decision, mat).draft)
    assert {key: result["valuation"][key] for key in value} == value
    paragraph, = [item for item in result["evidence_index"] if item["section"] == "valuation"]
    assert result["valuation"]["rationale"] == [{k: paragraph[k] for k in ("text", "cites")}]
    with pytest.raises(KeyError):
        drafts.published({"summary": "旧报告"})


def test_not_priced_and_error_degrade_without_fetching(caplog, monkeypatch):
    value = report()['valuation']
    result = valuation.compute(value, BODY['table'], BODY['market_date'])
    assert result == {'rule': 'valuation-v1', 'not_priced': True, 'as_of': '2026-10-26', 'close': 36.03}
    assert research.calculate_valuation(value, material()) == result  # not_priced needs no report_rc call
    monkeypatch.setattr(research.sources, 'report_rc_window',
                        lambda *a, **k: (_ for _ in ()).throw(research.sources.ReportRCUnavailable('offline')))
    degraded = research.calculate_valuation(assumptions(), material())
    assert degraded['consensus']['status'] == 'unavailable' and 'error' not in degraded
    mat = material()
    mat.table = [r for r in mat.table if r['id'] != 'M.total_mv']
    error = research.calculate_valuation(assumptions(), mat)
    assert error['rule'] == 'valuation-v1' and 'M.total_mv' in error['error']
    assert 'valuation 603606.SH failed' in caplog.text


def test_busy_report_cache_does_not_block_valuation(monkeypatch):
    import sqlite3

    def busy():
        error = sqlite3.OperationalError('database is locked')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    monkeypatch.setattr(research.market, 'report_rc_status', busy)
    result = research.calculate_valuation(assumptions(), material())
    assert result['consensus']['status'] == 'unavailable' and '繁忙' in result['consensus']['reason']
    assert result['v2'] == valuation.compute(assumptions(), material().table, material().market_date)['v2']

    def broken():
        raise RuntimeError('internal')

    # Only the source boundary's known gaps degrade; an internal error fails the run.
    monkeypatch.setattr(research.market, 'report_rc_status', broken)
    with pytest.raises(RuntimeError, match='internal'):
        research.calculate_valuation(assumptions(), material())


def test_zero_base_core_basis_and_inverted_zones():
    value = assumptions()
    value['basis'] = 'core_profit'
    result = valuation.compute(value, BODY['table'], BODY['market_date'])
    assert result['base_profit'] == 12.54
    assert any('口径不同' in s for s in result['assumptions'])
    table = deepcopy(BODY['table'])
    next(r for r in table if r['id'] == 'T.core_profit')['values']['2025-12-31'] = '0'
    result = valuation.compute(value, table, BODY['market_date'])
    assert result['implied']['cagr'] is None
    assert result['bridge']['profit_change'] is None and result['bridge']['pe_change'] is None
    # Swap real recorded multiples to force overlap without imposing PE monotonicity.
    value = assumptions()
    value['scenarios']['保守']['exit_pe'] = next(r['pe'] for r in ROWS if r['quarter'] == '2026Q4' and r['pe'])
    result = valuation.compute(value, BODY['table'], BODY['market_date'])
    assert result['zones']['inverted'] is True and result['zone'] is None


def test_zone_boundaries_use_report_close():
    # Mutation of the real market cap tests classification on either side of the reference range.
    for factor, zone in [(Decimal('.8'), '测算支持区'), (Decimal('1.2'), '测算透支区')]:
        table = deepcopy(BODY['table'])
        row = next(r for r in table if r['id'] == 'M.total_mv')
        row['values'][BODY['market_date']] = str(Decimal('297.18') * factor)
        assert valuation.compute(assumptions(), table, BODY['market_date'])['zone'] == zone


def test_neutral_dividend_sensitivity_preserves_real_roll_and_rejects_negative_cash():
    calc = deepcopy(STORED[2]['valuation_calc'])
    result = valuation.at(calc, calc['close'], calc['as_of'])
    expected = (calc['scenarios']['中性']['exit_cap'] / calc['market_cap']) ** (1 / result['horizon']) - 1
    assert result['neutral_return_without_dividends'] == pytest.approx(expected)
    assert expected < result['annual_returns']['中性']
    calc['scenarios']['中性']['dividends'] = 0  # Zero-payout boundary of the captured calc.
    zero = valuation.at(calc, calc['close'], calc['as_of'])
    assert zero['neutral_return_without_dividends'] == zero['annual_returns']['中性']
    calc['scenarios']['中性']['dividends'] = -1
    negative = valuation.at(calc, calc['close'], calc['as_of'])
    assert negative['neutral_return_without_dividends'] is None
    assert negative['annual_returns'] is not None


def test_v2_expected_return_hand_calculation_and_v1_independence():
    calc = valuation.compute(assumptions(), BODY['table'], BODY['market_date'])
    # Worksheet (25/50/25): totals 302.90217, 327.911827, 319.697432 → expected 319.605814亿元.
    h = 917 / 365.25
    total = .25 * 302.90217 + .5 * 327.911827 + .25 * 319.697432
    assert total == pytest.approx(319.605814)
    v2 = calc['v2']
    assert v2['rule'] == 'valuation-v2'
    assert v2['probabilities'] == {'保守': .25, '中性': .5, '乐观': .25}
    assert v2['annual_return'] == pytest.approx((total / 297.18) ** (1 / h) - 1, rel=1e-12)
    assert v2['support_below'] == pytest.approx(36.03 * total / (297.18 * 1.1 ** h), rel=1e-12)
    assert v2['stretched_above'] == pytest.approx(36.03 * total / (297.18 * 1.03 ** h), rel=1e-12)
    assert v2['annual_return'] < .03 and v2['zone'] == '测算透支区'  # 2.9% expected < r_low, v1 says 中性区
    assert calc['zone'] == '中性区'
    # Mutation: moving probability changes only v2; every v1 field stays byte-identical.
    shifted = valuation.compute(with_probabilities(assumptions(), (10, 30, 60)), BODY['table'], BODY['market_date'])
    assert {k: v for k, v in shifted.items() if k not in ('v2',)} == {k: v for k, v in calc.items() if k not in ('v2',)}
    assert shifted['v2']['annual_return'] != pytest.approx(v2['annual_return'])
    # The expected-value line sits above v1's conservative-only line whenever the other cases are richer.
    assert v2['support_below'] > calc['zones']['support_below']
    json.dumps(calc, allow_nan=False)


def test_v2_rolls_with_close_and_date_like_v1():
    calc = valuation.compute(assumptions(), BODY['table'], BODY['market_date'])
    same = valuation.at(calc, calc['close'], calc['as_of'])
    numeric = ('annual_return', 'support_below', 'stretched_above')
    assert {k: same['v2'][k] for k in numeric} == pytest.approx({k: calc['v2'][k] for k in numeric}, rel=1e-13)
    assert {k: same['v2'][k] for k in ('rule', 'probabilities', 'zone')} == {
        k: calc['v2'][k] for k in ('rule', 'probabilities', 'zone')}
    cheap = valuation.at(calc, calc['v2']['support_below'] * .99, calc['as_of'])
    assert cheap['v2']['zone'] == '测算支持区' and cheap['v2']['annual_return'] > .10
    assert cheap['zone'] == '中性区'  # v1 still demands the conservative case alone clears 10%
    later = valuation.at(calc, calc['close'], '2027-10-26')
    assert later['v2']['support_below'] > calc['v2']['support_below']
    # Stored pre-v2 reports keep rolling without inventing probabilities.
    assert valuation.at(STORED[2]['valuation_calc'], 30, '2026-11-03')['v2'] is None


def test_v2_probability_contract():
    assert not valuation.problems(with_probabilities(assumptions(), (5, 90, 5)), BODY['table'])
    wrong_sum = with_probabilities(assumptions(), (25, 50, 30))
    assert any('之和须为 100' in p for p in valuation.problems(wrong_sum, BODY['table']))
    for weights in ((0, 50, 50), (95, 3, 2), (25.0, 50, 25), ('25', 50, 25)):
        draft = with_probabilities(assumptions(), weights)
        assert any('保守.probability' in p for p in valuation.problems(draft, BODY['table'])), weights
    missing = assumptions()
    del missing['scenarios']['乐观']['probability']
    assert any('probability' in p for p in valuation.problems(missing, BODY['table']))


# --- Valuation Tool & Integration Tests ---

def _tool_material():
    mat = Material(BODY['code'], BODY['name'], Document(**BODY['document']), {}, {},
                   deepcopy(BODY['table']), BODY['market_date'])
    return mat


def _tool_price():
    price = assumptions()
    del price['rationale']
    return price


def _tool_draft(rows, text):
    return {'verdict': '值得继续研究', 'summary': '测试。', 'valuation': assumptions(),
            'answer': [{'text': text, 'cites': [{'ref': r['id']} for r in rows]}]}


def _answer_problems(rep, mat):
    return [p for p in checking.check(rep, mat) if p['where'] == 'answer[0]']


def test_tool_prices_only_the_machine_inputs_accepted_in_decision():
    mat = _tool_material()
    tool = ResearchTools(mat, None)
    decision = memos.decision(mat)
    price = _tool_price()
    parsed = research_mcp.Decision.model_validate(decision | {'valuation': price})
    rows = tool.run('valuation', {'valuation': price})
    assert rows[0]['calculation']['valuation'] == parsed.valuation.model_dump()
    frozen = deepcopy(mat.table)
    for extra in ({'unknown': 0}, {'rationale': assumptions()['rationale']}, {'not_priced': True}):
        with pytest.raises(ValidationError):
            research_mcp.Decision.model_validate(decision | {'valuation': price | extra})
        with pytest.raises(ValueError, match=next(iter(extra))):
            tool.run('valuation', {'valuation': price | extra})
    assert research_mcp.Decision.model_validate(decision).valuation.not_priced
    with pytest.raises(ValueError, match='not_priced'):
        tool.run('valuation', {'valuation': decision['valuation']})
    assert valuation.problems(price, mat.table)  # Published valuations also need the memo's rationale.
    assert mat.table == frozen


@pytest.mark.parametrize('change', [{'not_priced': 1}, {'next_evidence': ' '}, report()['valuation']])
def test_unpriced_marker_and_explanation_are_separate_inputs(change):
    mat = _tool_material()
    decision = memos.decision(mat)
    unpriced = decision['valuation']
    assert valuation.problems(unpriced, mat.table)
    with pytest.raises(ValidationError):
        research_mcp.Decision.model_validate_json(json.dumps(decision | {'valuation': unpriced | change}))
    assert valuation.problems(report()['valuation'] | {'next_evidence': ' '}, mat.table)


def test_cached_price_still_checks_the_fiscal_years():
    mat = _tool_material()
    tool = ResearchTools(mat, None)
    price = _tool_price()
    rows = tool.run('valuation', {'valuation': price})
    before = deepcopy(rows)
    price['scenarios']['中性']['profit'][0] = 0
    assert rows == before
    # Retain the old calculations but move the table's latest annual period forward.
    profit = next(row for row in mat.table if row['id'] == 'T.net_profit')
    profit['values']['2026-12-31'] = profit['values']['2025-12-31']
    with pytest.raises(valuation.CalculationError, match='years'):
        tool.run('valuation', {'valuation': _tool_price()})
    assert mat.table[-len(rows):] == before


def test_nonpositive_historical_peak_keeps_only_the_implied_profit_anchor():
    mat = _tool_material()
    row = next(r for r in mat.table if r['id'] == 'T.net_profit')
    for cells in (row['values'], row.get('exact_values', {})):
        for period in cells:
            if period.endswith('-12-31'):
                cells[period] = '0'
    rows = ResearchTools(mat, None).run('valuation', {'valuation': _tool_price()})
    metrics = {r['calculation'].get('metric') for r in rows}
    assert 'implied_profit' in metrics and 'implied_vs_peak' not in metrics


def test_tool_rows_equal_program_wait_price_and_are_citable():
    mat = _tool_material()
    rows = ResearchTools(mat, None).run('valuation', {'valuation': _tool_price()})
    price, _ = stance.wait_price(assumptions(), BODY['table'], BODY['market_date'])
    calc = valuation.compute(assumptions(), BODY['table'], BODY['market_date'])
    assert [r['id'] for r in rows] == [f'C.{n}' for n in range(4, 14)] and rows == mat.table[-10:]
    implied, vs_peak = rows[-2:]
    assert float(implied['exact_values']['result']) == pytest.approx(calc['implied']['profit'])
    assert float(vs_peak['exact_values']['result']) == pytest.approx(calc['implied']['vs_peak'] * 100)
    assert implied['unit'] == '亿元' and '2025年' in vs_peak['label']
    assert float(rows[0]['exact_values']['result']) == pytest.approx(price) == pytest.approx(30.502715198880022)
    assert float(rows[1]['exact_values']['result']) == pytest.approx(calc['v2']['annual_return'] * 100)
    annual = rows[1]['values']['result']
    good = _tool_draft(rows, f'参考买入上限约为30.50元；按现价36.03元期望年化回报为{annual}%。')
    assert _answer_problems(good, mat) == []
    good['valuation']['rationale'][0]['text'] = '改写理由措辞。'
    assert _answer_problems(good, mat) == []
    assert any('30.8' in p['problem'] for p in _answer_problems(_tool_draft(rows, '参考买入上限约为30.80元。'), mat))


@pytest.mark.parametrize('change', [
    lambda v: with_probabilities(v, (40, 40, 20)),
    lambda v: v | {'payout_pct': 10},
    lambda v: v | {'basis': 'core_profit'},
])
def test_changed_scenarios_cannot_keep_old_price(change):
    mat = _tool_material()
    rows = ResearchTools(mat, None).run('valuation', {'valuation': _tool_price()})
    rep = _tool_draft(rows, '参考买入上限约为30.50元。')
    rep['valuation'] = change(rep['valuation'])
    problems = _answer_problems(rep, mat)
    assert any(rows[0]['id'] in p['problem'] and '不一致' in p['problem'] for p in problems)
    assert all('重新调用' not in p['problem'] for p in problems)


def test_stale_price_through_a_derived_calculation_is_caught():
    mat = _tool_material()
    tools = ResearchTools(mat, None)
    hurdle = tools.run('valuation', {'valuation': _tool_price()})[0]
    gap = tools.run('calculate', {'label': '现价高于门槛价', 'operation': 'difference',
                                  'left': {'ref': 'M.close', 'period': BODY['market_date']}, 'right': {'ref': hurdle['id']}})
    rep = {'verdict': '值得继续研究', 'summary': '测试。', 'valuation': assumptions(),
           'answer': [{'text': f"现价高于门槛价{gap['values']['result']}元。", 'cites': [{'ref': gap['id']}]}]}
    assert _answer_problems(rep, mat) == []
    rep['valuation'] = with_probabilities(rep['valuation'], (5, 90, 5))
    assert any(hurdle['id'] in p['problem'] for p in _answer_problems(rep, mat))


def test_tool_errors_are_actionable():
    mat = _tool_material()
    with pytest.raises(ValueError, match='not_priced'):
        ResearchTools(mat, None).run('valuation', {'valuation': {'not_priced': {'text': 'x', 'cites': []}}})
    broken = _tool_price()
    broken['scenarios']['保守']['probability'] = 80
    with pytest.raises(ValueError, match='probability'):
        ResearchTools(mat, None).run('valuation', {'valuation': broken})


@pytest.mark.parametrize('weights', [(25.0, 50, 25), (25.5, 50, 24.5), (25, 50, 30)])
def test_tool_and_report_reject_invalid_probabilities_even_on_cache_hits(weights):
    mat = _tool_material()
    tool = ResearchTools(mat, None)
    valid = with_probabilities(assumptions(), (25, 50, 25))
    tool.run('valuation', {'valuation': valuation.pricing_inputs(valid)})
    invalid = with_probabilities(assumptions(), weights)
    with pytest.raises(valuation.CalculationError, match='probability'):
        tool.run('valuation', {'valuation': valuation.pricing_inputs(invalid)})
    assert valuation.problems(invalid, mat.table)
    assert valuation.program_summary(invalid, mat.table, mat.market_date) is None


def test_program_summary_matches_the_page_price():
    mat = _tool_material()
    rep = _tool_draft([], '参考买入上限采用程序生成的门槛价。')
    summary = valuation.program_summary(rep['valuation'], mat.table, mat.market_date)
    assert summary['hurdle_price'] == 30.5 and summary['close'] == 36.03
    assert valuation.program_summary({'not_priced': {}}, mat.table, mat.market_date) is None
