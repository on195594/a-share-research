"""Isolated synthetic regression tests for batch freeze and rule snapshots."""
import copy
import json
from datetime import datetime

import pandas as pd
import pytest

from a_share_research import db, screening as s, service


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    monkeypatch.setattr(socket.socket, 'connect', lambda *a, **k: pytest.fail('network forbidden'))


def test_queued_batch_uses_saved_rule_through_screen(tmp_path, monkeypatch):
    from a_share_research.batches import NEW_RULE
    worker = db.migrate_database(tmp_path / 'app.db')
    codes = [f'{i:06d}.SZ' for i in (1, 2, 3, 4)]
    monkeypatch.setitem(NEW_RULE, 'weights', {'roe': 1.0, 'cash': 0.0, 'growth': 0.0, 'pe': 0.0})
    monkeypatch.setitem(NEW_RULE, 'momentum_days', 2)
    month = datetime.now(db.SHANGHAI).strftime('%Y-%m')
    assert service.monthly_batch(worker, month, submit=True)['created']
    saved = json.loads(worker.execute('SELECT rule FROM batches').fetchone()[0])
    monkeypatch.setitem(s.RULE, 'min_total_mv_yi', 200)
    monkeypatch.setitem(s.RULE, 'q20_per_industry', 1)
    monkeypatch.setitem(s.RULE, 'picks', 1)
    monkeypatch.setitem(s.RULE, 'weights', {'roe': 0.0, 'cash': 0.0, 'growth': 0.0, 'pe': 1.0})
    monkeypatch.setitem(s.RULE, 'windfall_flag', {'min_growth': .9, 'max_pe': 10})
    monkeypatch.setitem(s.RULE, 'momentum_days', 100)

    class Replay:
        def query(self, api, **params):
            if api == 'stock_basic':
                return pd.DataFrame([{'ts_code': c, 'name': c, 'industry': 'industrial', 'market': '主板',
                                      'list_date': '20100101'} for c in codes])
            if api == 'daily_basic':
                return pd.DataFrame([{'ts_code': c, 'close': 10, 'pe_ttm': 7 + i,
                                      'total_mv': (50 if c == codes[-1] else 150) * 10000} for i, c in enumerate(codes)])
            if api == 'suspend_d':
                return pd.DataFrame(columns=['ts_code'])
            if api == 'index_member_all':
                return pd.DataFrame([{'ts_code': c, 'l1_name': '煤炭'} for c in codes])
            if api == 'daily':
                return pd.DataFrame([{'ts_code': c, 'amount': 200000} for c in codes])
            if api == 'fina_indicator':
                return pd.DataFrame([{'synthetic': 1}])
            if api in ('income', 'cashflow'):
                return pd.DataFrame()
            raise AssertionError(api)

    monkeypatch.setattr(s.market, 'client', lambda: Replay())
    monkeypatch.setattr(s, 'latest_session', lambda pro: '20261103')
    monkeypatch.setattr(s.market, 'trade_days', lambda *a: ['20261102', '20261103'])
    monkeypatch.setattr(s, 'indicator_check', lambda *a: {'status': 'ok'})
    monkeypatch.setattr(s, 'evaluate', lambda base, *a: base | {'status': 'ok', 'roe': float(codes.index(base['code'])),
                                                                 'cash': 1., 'growth': .5, 'profit_dedt': [1., 2., 3., 4.]})
    seen = []
    def momentum(pro, as_of, selected, rule=None):
        seen.append(copy.deepcopy(rule if rule is not None else s.RULE))
        return {c: {'return_60d': 0.0, 'drawdown': False} for c in selected}
    monkeypatch.setattr(s, 'momentum', momentum)
    assert s.tick(worker)
    batch = s.load(worker.execute('SELECT * FROM batches').fetchone())
    assert batch['status'] == 'frozen' and batch['rule'] == saved == seen[0]
    assert batch['marks'] is None and batch['selection'] is None and batch['l5'] is None
    assert batch['small_selection'] is None and batch['sl3'] is None
    assert [r['code'] for r in batch['s10']] == batch['sq3'] == codes[-1:]
    assert batch['universe']['small']['rows'][0]['code'] == codes[-1]
    assert worker.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
    assert '生效政策尚未启用' in batch['universe']['research_gaps'][0]
    assert [r['code'] for r in batch['q20']] == list(reversed(codes[:-1]))
    assert batch['q5'] == list(reversed(codes[:-1]))[:2]
    assert all(r['windfall'] == saved['windfall_flag'] for r in batch['q20'])
    assert {r['code'] for r in batch['q20'] if r['cycle_peak']} == {codes[0]}
    assert batch['s10'][0]['cycle_peak'] is False

    worker.close()


@pytest.mark.parametrize('change', [
    {'version': 'screen-v99'}, {'industry': 'other'}, {'windfall_flag': None},
])
def test_unsupported_or_incomplete_rules_fail_before_market_calls(monkeypatch, change):
    rule = copy.deepcopy(s.RULE)
    for key, value in change.items():
        if value is None:
            rule.pop(key)
        else:
            rule[key] = value
    monkeypatch.setattr(s.market, 'client', lambda: pytest.fail('market must not be called'))
    with pytest.raises(s.ScreenError):
        s.screen(rule=rule)


def test_legacy_rule_without_warning_and_momentum_settings(monkeypatch):
    legacy = copy.deepcopy(s.RULE)
    legacy['version'] = 'screen-v1'
    for key in ('windfall_flag', 'momentum_days', 'drawdown_flag'):
        legacy.pop(key)
    assert s.windfall({'growth': .5, 'pe': 9}, legacy) is None
    dates = [f'{i:08d}' for i in range(61)]
    monkeypatch.setattr(s.market, 'trade_days', lambda *args: dates)
    class Replay:
        def query(self, api, **params):
            return pd.DataFrame([{'ts_code': '000001.SZ', 'close': 10., 'adj_factor': 1.}])
    result = s.momentum(Replay(), '20261103', ['000001.SZ'], legacy)
    assert result['000001.SZ']['return_60d'] == 0 and result['000001.SZ']['drawdown'] is False
