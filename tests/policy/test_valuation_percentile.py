"""Holding valuation percentiles: the ratio each framework reads, and no effect on the monitor verdict."""
from datetime import date, timedelta
from threading import Event

import pandas as pd
import pytest

from a_share_research import sources
from a_share_research.policy import service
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
    found = service._percentiles(stocks, {'601012': '化学制药', '600570': '软件服务'}, END)
    release.set()
    assert sorted(asked) == [('000963', 'pe_ttm', 5), ('600000', 'pb', 10), ('600570', 'ps_ttm', 5),
                             ('601012', 'ps_ttm', 5)]
    assert {code: (item.status, item.reason) for code, item in found.items()} == {
        '000963': ('ready', None), '601012': ('ready', None),
        '600000': ('unavailable', '估值历史读取超时'), '600570': ('unavailable', '估值历史读取失败')}


@pytest.mark.parametrize('status', ['ready', 'unavailable'])
def test_percentile_is_reported_without_changing_the_verdict(status):
    cycles, quotes = [facts(policy=baseline())], {'000963': quote()}
    item = service.models.ValuationPercentile(status=status, metric='pe_ttm', window_years=5,
                                              percentile=99 if status == 'ready' else None)
    plain = monitor(cycles, quotes).model_dump(mode='json')
    observed = monitor(cycles, quotes, valuation_percentiles={'000963': item}).model_dump(mode='json')
    assert observed['holdings'][0].pop('valuation_percentile') == item.model_dump(mode='json')
    assert plain['holdings'][0].pop('valuation_percentile') is None
    assert observed == plain
