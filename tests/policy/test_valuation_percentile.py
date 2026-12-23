"""Holding valuation percentiles: the ratio each framework reads, and no effect on the monitor verdict."""
from datetime import date, timedelta
from threading import Event

import pandas as pd
import pytest

from a_share_research import market, sources
from a_share_research.policy import monitor_engine as engine, service
from policy.test_monitor import NOW, baseline, facts, monitor, quote

END = date(2026, 12, 23)


def history(latest, code='600036.SH'):
    """300 daily rows whose three ratios rank the same latest value differently."""
    days = [str(END - timedelta(days=i)) for i in range(1, 301)][::-1]
    frame = pd.DataFrame(dict(ts_code=code, trade_date=days, pe_ttm=[float(i) for i in range(1, 301)],
                              pb=[float(i * 2) for i in range(1, 301)], ps_ttm=[float(i) / 2 for i in range(1, 301)]))
    for column, value in latest.items():
        frame.loc[frame.index[-1], column] = value
    return frame


@pytest.mark.parametrize('column,expected', [('pe_ttm', 30.10), ('pb', 15.05), ('ps_ttm', 60.20)])
def test_percentile_ranks_the_latest_value_of_the_requested_ratio(monkeypatch, column, expected):
    frame = history({column: 90.5})
    monkeypatch.setattr(sources, '_valuation_history', lambda *a: frame)
    found = sources.valuation_percentile('600036', column, 5, end=END)
    assert float(found['percentile']) == expected
    assert (found['current'], found['samples'], found['market_date']) == (90.5, 300, '2026-12-22')


@pytest.mark.parametrize('latest', [-4.0, float('nan')])
def test_loss_today_does_not_fall_back_to_an_earlier_ratio(monkeypatch, latest):
    monkeypatch.setattr(sources, '_valuation_history', lambda *a: history({'pe_ttm': latest}))
    with pytest.raises(sources.SourceError, match='分位不可比'):
        sources.valuation_percentile('600036', 'pe_ttm', 5, end=END)


def test_stale_or_foreign_history_is_refused(monkeypatch):
    monkeypatch.setattr(sources, '_valuation_history', lambda *a: history({}))
    with pytest.raises(sources.SourceError, match='超过 14 天'):
        sources.valuation_percentile('600036', 'pb', 10, end=END + timedelta(days=30))
    with pytest.raises(sources.SourceError, match='其他公司'):
        sources.valuation_percentile('600519', 'pb', 10, end=END)


def holding(code, framework):
    return facts(code=code, policy=baseline().model_copy(update={'framework': framework}))


def test_framework_picks_ratio_and_one_failure_stays_local(monkeypatch):
    asked, release = [], Event()

    def fetch(code, column, years, *, end):
        asked.append((code, column, years))
        if code == '600000':
            release.wait(5)
        if code == '600570':
            raise RuntimeError('provider broke')
        return dict(current=1, percentile=90, samples=300, first_sample_date='2021-12-23', market_date=str(end))

    monkeypatch.setattr(sources, 'valuation_percentile', fetch)
    monkeypatch.setattr(service, 'PERCENTILE_TIMEOUT', 0.2)
    stocks = [holding('000963', 'A通用'), holding('600000', 'B银行'), holding('600570', 'F科技'),
              holding('601899', 'C资源'), holding('601012', 'F科技'), facts(code='601138')]
    # A stop-only industry keeps A's valuation exits.
    found = service._percentiles(stocks, {'601012': '电气设备', '600570': '软件服务'}, END)
    release.set()
    assert sorted(asked) == [('000963', 'pe_ttm', 5), ('600000', 'pb', 10), ('600570', 'ps_ttm', 5),
                             ('601012', 'pe_ttm', 5)]
    assert {code: (item.status, item.reason) for code, item in found.items()} == {
        '000963': ('ready', None), '601012': ('ready', None),
        '600000': ('unavailable', '估值历史读取超时'), '600570': ('unavailable', '估值历史读取失败')}


def observed(percentile=None, *, status='ready', metric='pe_ttm'):
    return service.models.ValuationPercentile(status=status, metric=metric, window_years=5,
                                              percentile=percentile, market_date='2026-12-09')


@pytest.mark.parametrize('item', [observed(85), observed(status='unavailable')])
def test_percentile_at_the_line_or_unavailable_leaves_the_verdict(item):
    cycles, quotes = [facts(policy=baseline())], {'000963': quote()}
    plain = monitor(cycles, quotes).model_dump(mode='json')
    seen = monitor(cycles, quotes, valuation_percentiles={'000963': item}).model_dump(mode='json')
    assert seen['holdings'][0].pop('valuation_percentile') == item.model_dump(mode='json')
    assert plain['holdings'][0].pop('valuation_percentile') is None
    assert seen == plain


@pytest.mark.parametrize('percentile,reminded', [(75, {'B银行'}), (82, {'B银行', 'F科技'}), (90, {'A通用', 'B银行', 'F科技'})])
def test_each_framework_is_reminded_above_its_own_sell_line(percentile, reminded):
    labels = {'000963': 'A通用', '600036': 'B银行', '600570': 'F科技'}
    cycles = [holding(code, label) for code, label in labels.items()]
    result = monitor(cycles, {code: quote() for code in labels},
                     valuation_percentiles={code: observed(percentile) for code in labels})
    assert {labels[e.code] for e in result.escalations if e.reason_code == 'valuation_exit_review'} == reminded


def test_sell_line_reminder_reaches_the_review_status_and_the_daily_brief(monkeypatch):
    plain = monitor([facts(policy=baseline())], {'000963': quote()})
    result = monitor([facts(policy=baseline())], {'000963': quote()}, valuation_percentiles={'000963': observed(92.3)})
    assert (result.action_status, result.stop_reason) == ('review_candidate', None)
    assert (result.data_status, result.data_gaps) == (plain.data_status, plain.data_gaps)
    brief = engine.format_daily_brief(result.model_dump(), [], NOW.date().isoformat())
    assert 'PE TTM 近 5 年分位 92.30%（2026-12-09 收盘），超过卖出线 85%' in brief.split('今日需处理')[1]


@pytest.mark.parametrize('action', ['monitor', 'daily_brief'])
def test_both_collecting_actions_capture_percentiles(monkeypatch, tmp_path, action):
    stock = holding('000963', 'A通用')
    monkeypatch.setattr(market, 'quote_session', lambda now: NOW.date().isoformat())
    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', lambda codes, *a, **kw: ({'000963': None}, None))
    monkeypatch.setattr(market, 'session_halts', lambda day: set())
    monkeypatch.setattr(market, 'holding_quote', lambda *a, **kw: None)
    monkeypatch.setattr(service, '_history', lambda code: None)
    monkeypatch.setattr(service, '_percentiles', lambda stocks, *a: {s.cycle.code: observed(90) for s in stocks})
    capture = engine.Capture(risk_policy={}, account_scope='paper', ledger_cash=0, cycles=[stock], now=NOW,
                             quote_day=NOW.date())
    assert set(service._collect(capture, action, tmp_path / 'app.db').valuation_percentiles) == {'000963'}
