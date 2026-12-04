"""Daily replay over recorded Huadong dividend history and explicit boundary variants.

The surrounding monitor account uses an existing structural fixture; this is not
new market, broker or investment evidence. No upstream calls are made.
"""
from copy import deepcopy

import pytest

from a_share_research.policy import daily_evaluation
from a_share_research.policy.daily_evaluation import implemented_rows
from a_share_research.policy.v0 import commands_holdings, commands_monitor
from support.evaluations import provider
from support.policy_replay import HUADONG_DIVIDENDS, HUADONG_EVENTS, _seed_holding


def evaluate(value):
    return daily_evaluation.evaluate(value, value['risk_policy'])


def test_recorded_entitlement_280_and_stdout(daily_bundle):
    bundle = daily_bundle
    before = deepcopy(bundle)
    result = evaluate(bundle)
    assert bundle == before
    assert result['stderr'] == '' and result['exit_code'] == 0 and result['status'] == 'ready'
    assert [(row['item']['shares'], row['item']['cash']) for row in result['dividends']['findings']] == [(800, 280.)]
    assert '登记日2026-09-17 应收280.00元（通过 a-share 核对券商流水）' in result['stdout']
    assert bundle == before


@pytest.mark.parametrize('day', ['2026-09-17', '2026-09-18'])
def test_existing_dividend_on_record_or_pay_day_suppresses_missing_claim(daily_bundle, day):
    bundle = daily_bundle
    bundle['dividends'][0]['events'].append(['dividend', day, None, None, 0., 0., 280., 0])
    result = evaluate(bundle)
    assert result['dividends']['findings'] == []
    assert '应收280.00元' not in result['stdout']


def test_entitlement_uses_the_record_date_position_even_after_a_later_sale():
    def missing(sale_day, as_of):
        events = [*HUADONG_EVENTS, ('sell', sale_day, 800, 26., 0., 10.4, None, 0)]
        return commands_holdings.unrecorded_dividends(events, HUADONG_DIVIDENDS, as_of)

    assert missing('2026-09-17', '2026-10-22') == []
    assert missing('2026-10-08', '2026-09-16') == []
    [item] = missing('2026-10-08', '2026-10-22')
    assert (item['record_date'], item['shares'], item['cash']) == ('2026-09-17', 800, 280.)


def test_bonus_shares_match_a_positive_share_adjustment(daily_bundle):
    dividend = daily_bundle['dividends'][0]
    dividend['provider']['rows'][1].update(cash_div_tax=0., stk_div=.3)
    [finding] = evaluate(daily_bundle)['dividends']['findings']
    assert finding['item']['split_ratio'] == .3
    dividend['events'].append(['adjustment', '2026-09-17', 240, 22.7, 0., 0., None, 0])
    assert evaluate(daily_bundle)['dividends']['findings'] == []


def test_cash_plus_split_partial_entry_retains_cash_message(daily_bundle):
    bundle = daily_bundle
    bundle['dividends'][0]['provider']['rows'][1]['stk_div'] = .3  # Explicit bonus-share boundary variant.
    bundle['dividends'][0]['events'].append(['dividend', '2026-09-17', None, None, 0., 0., 280., 0])
    result = evaluate(bundle)
    assert result['dividends']['findings'][0]['item']['partially_recorded'] is True
    assert '登记日2026-09-17 应收280.00元' in result['stdout']


def test_empty_success_and_provider_failure_remain_distinct(daily_bundle):
    bundle = daily_bundle
    bundle['dividends'][0]['provider'] = provider([])
    empty = evaluate(bundle)
    assert empty['dividends'] == dict(checked=1, findings=[], failures=[])
    assert '分红未核对' not in empty['stdout'] and '应收' not in empty['stdout']
    bundle['dividends'][0]['provider'] = provider(None)
    failed = evaluate(bundle)
    assert len(failed['dividends']['failures']) == 1
    assert failed['dividends']['failures'][0]['error_code'] == 'TIMEOUT'
    assert '000963 分红未核对：数据获取失败' in failed['stdout']


def test_failure_does_not_hide_other_holdings_findings(daily_bundle, tmp_path):
    bundle = daily_bundle
    second_id = _seed_holding(tmp_path / 'app.db', '600036', shares=500)
    bundle['local'] = commands_monitor._load_monitor_local_snapshot()
    second = next(row for row in bundle['local']['holdings'] if row['id'] == second_id)
    bundle['dividends'].append(dict(holding_id=second_id, code=second['code'], name=second['name'],
        current_shares=second['shares'], events=[], provider=provider(None)))
    bundle['quotes']['600036'] = None
    result = evaluate(bundle)
    assert len(result['dividends']['findings']) == len(result['dividends']['failures']) == 1
    assert '280.00元' in result['stdout'] and '600036 分红未核对' in result['stdout']


def test_no_today_quote_is_silent_but_retains_dividend_evidence(daily_bundle):
    bundle = daily_bundle
    bundle['quotes']['000963']['quote_date'] = '2026-10-21'
    result = evaluate(bundle)
    assert result['status'] == 'silent' and result['stdout'] == ''
    assert result['dividends']['findings'][0]['item']['cash'] == 280.


@pytest.mark.parametrize('mutate', [
    lambda b: b.update(dividend_today='2026-02-30'),
    lambda b: b['dividends'].clear(),
    lambda b: b['dividends'][0].update(holding_id=99),
    lambda b: b['dividends'][0]['events'][0].__setitem__(3, float('inf')),
    lambda b: b['dividends'][0]['provider']['rows'][0].update(record_date='2026-02-30'),
])
def test_invalid_capture_is_rejected_not_rendered_as_complete(daily_bundle, mutate):
    bundle = daily_bundle
    mutate(bundle)
    with pytest.raises(ValueError): evaluate(bundle)


def test_parameter_mismatch_rejected(daily_bundle):
    bundle = daily_bundle
    with pytest.raises(ValueError, match='does not match'):
        daily_evaluation.evaluate(bundle, bundle['risk_policy'] | {'max_position_risk_pct': 3.})


def test_duplicate_local_code_still_keeps_distinct_holding_checks(daily_bundle):
    bundle = daily_bundle
    second = deepcopy(bundle['local']['holdings'][0])
    second['id'] = 2
    bundle['local']['holdings'].append(second)
    check = deepcopy(bundle['dividends'][0])
    check['holding_id'] = 2
    bundle['dividends'].append(check)
    result = evaluate(bundle)
    assert [row['holding_id'] for row in result['dividends']['findings']] == [1, 2]
    bundle['dividends'].reverse()
    with pytest.raises(ValueError, match='code/id order'): evaluate(bundle)


def test_implemented_filter_matches_recorded_rows_and_missing_numeric_variants(daily_bundle):
    bundle = daily_bundle
    rows = bundle['dividends'][0]['provider']['rows']
    assert implemented_rows(rows) == HUADONG_DIVIDENDS
    base = rows[1]
    assert implemented_rows([base | {'div_proc': '预案'}, base | {'record_date': None},
                             base | {'cash_div_tax': None}, base | {'cash_div_tax': '0.35'}]) == []
    assert implemented_rows([base | {'cash_div_tax': None, 'stk_div': .3}]) == [
        HUADONG_DIVIDENDS[1] | {'cash_div': 0., 'split_ratio': .3}]
