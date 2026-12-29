"""A day's record over a structural ledger; evaluations and advice are invented and prove only the reading."""
from types import SimpleNamespace

import pytest

from a_share_research import daily_review, db, gate
from a_share_research.policy import account_view, models, registry
from policy.test_monitor import facts, monitor, quote, seeded
from support.policy import scoped_parameters
from test_cycle_review import account  # noqa: F401

DAYS = ['2026-11-06', '2026-11-09', '2026-11-10', '2026-11-11']


def advise(conn, principal, day, proposal, legs=()):
    policy = conn.execute('SELECT id, identity FROM policy_activations').fetchone()
    if policy is None:
        identity = registry.register(conn, scoped_parameters())['identity']
        policy = registry.activate(conn, identity, expected_id=0, request_id='policy', reason='fixture')
    return conn.execute("""INSERT INTO capital_recommendations(request_id,close_day,created_at,created_by,snapshot,proposal,ruling)
                            VALUES (?,?,?,?,?,?,?) RETURNING id""", (
        f'r{conn.execute("SELECT count(*) FROM capital_recommendations").fetchone()[0]}', day, f'{day}T21:00:00+08:00', principal.key_id,
        gate.canonical(dict(account_scope='real', identity=policy['identity'], activation_id=policy['id'], as_of=f'{day}T21:00:00+08:00', holdings={}, total_assets='1', cash='1')),
        gate.canonical(proposal), gate.canonical(dict(legs=list(legs))))).fetchone()[0]


def test_yesterdays_advice_is_set_against_todays_trades(account, monkeypatch):  # noqa: F811
    conn, principal, _, _ = account
    monkeypatch.setattr(db, 'now', lambda: '2026-11-11T16:00:00+08:00')
    leg = dict(side='sell', code='600001', shares=60)
    change = dict(decision='change', holdings={}, changes=[dict(legs=[leg], reason_vs_keep='降仓', valid_until='2026-11-30')])
    advice = advise(conn, principal, '2026-11-09', change, [dict(leg, index=0, requested_shares=60, executed_shares=60, status='executable')])

    def read(day):
        return daily_review.read(conn, 'real', 'a', day, [d for d in DAYS if d < day])

    day = read('2026-11-10')
    assert (day['advice']['id'], day['advice']['status']) == (advice, 'change')
    # 100 sold where 60 were advised, and a fund sale nobody advised.
    assert {(t['code'], t['shares'], t['advised']) for t in day['trades']} == {('600001', 100, 60), ('515800', 1000, 0)}
    assert day['advice']['legs'][0]['order'] is None  # Advice frozen before orders carried prices.
    assert day['codes'] == {'600001', '515800'}
    # A past day without a decision is a hole in the record; today it is still to come.
    assert day['decision']['status'] == 'missing' and read('2026-11-11')['decision']['status'] == 'pending'
    assert day['evaluation'] == dict(status='missing', brief=None)

    refused = [dict(leg, index=0, requested_shares=60, executed_shares=0, status='rejected', detail='上限')]
    advise(conn, principal, '2026-11-10', change, refused)
    assert read('2026-11-10')['decision']['status'] == 'rejected'
    advise(conn, principal, '2026-11-10', dict(decision='keep', keep_reason='等待披露', holdings={}, changes=[]))
    kept = read('2026-11-10')['decision']
    assert (kept['status'], kept['reason']) == ('keep', '等待披露')


def test_later_renewal_and_sale_do_not_change_the_day(account):  # noqa: F811
    conn, principal, _, _ = account
    leg = dict(side='sell', code='600002', shares=100)

    def suggest(day, expiry):
        change = dict(decision='change', holdings={}, changes=[dict(legs=[leg], reason_vs_keep='降仓', valid_until=expiry)])
        advise(conn, principal, day, change, [dict(leg, index=0, requested_shares=100, executed_shares=100, status='executable')])

    suggest('2026-11-09', '2026-11-10')
    before = daily_review.read(conn, 'real', 'a', '2026-11-10', DAYS[:2])
    # The existing ledger has the matching sale on Nov 20, outside the original window.
    suggest('2026-11-19', '2026-11-20')
    assert daily_review.read(conn, 'real', 'a', '2026-11-10', DAYS[:2]) == before
    assert 'execution' not in before['advice']


def test_trades_before_the_first_advice_are_not_called_unadvised(account):  # noqa: F811
    conn, principal, _, _ = account
    advise(conn, principal, '2026-11-10', dict(decision='keep', keep_reason='等', holdings={}, changes=[]))
    trades = daily_review.read(conn, 'real', 'a', '2026-11-10', DAYS[:2])['trades']
    assert len(trades) == 2 and all(t['advised'] is None for t in trades)


@pytest.mark.parametrize(('stored', 'expected'), [
    # Raised on each of the last three closes, but absent on the first.
    ({'2026-11-06': set()}, (3, False)),
    # The first close kept no structured record, so the count is only a floor.
    ({}, (3, True)),
    # A quiet close in between starts the count again.
    ({'2026-11-06': {'600001'}, '2026-11-10': set()}, (1, False)),
])
def test_a_reminder_counts_consecutive_closes_and_admits_missing_records(monkeypatch, stored, expected):
    raised = {'2026-11-09': {'600001'}, '2026-11-10': {'600001'}} | stored
    monkeypatch.setattr(daily_review, '_snapshot', lambda conn, day: raised.get(day))
    monkeypatch.setattr(models, 'reminded_escalations', lambda codes: [
        SimpleNamespace(code=code, reason_code='price_stop_1') for code in codes])
    key = ('600001', 'price_stop_1')
    assert daily_review._streaks(None, {key}, DAYS[:-1]) == {key: expected}
    # The closes kept for a later reading give the same count as the whole calendar.
    kept = daily_review.streak_closes(None, ['2026-11-04', '2026-11-05', *DAYS[:-1]])
    assert '2026-11-04' not in kept and daily_review._streaks(None, {key}, kept) == {key: expected}


@pytest.mark.parametrize(('framework', 'price', 'expected'), [
    # 2026-12-22: a holding opened that day had no framework, so neither stop line could be checked and nothing said so.
    (False, '10', {'持仓分析框架 · 核对持仓分析框架', '第一档止损参考价 · 核对第一档止损参考价', '第二档止损参考价 · 核对第二档止损参考价'}),
    # A missing quote also leaves the previous close and stop risk unknown; its own alert already says that. The total is one more.
    (True, None, {'缺少行情或时间戳', '缺少组合总资产，无法计算仓位占比和风险预算'}),
])
def test_a_check_that_could_not_be_made_is_reported_once(account, monkeypatch, framework, price, expected):  # noqa: F811
    class Saved(dict):
        snapshot = monitor([facts(policy=seeded() if framework else None)], {'000963': price and quote(price)})

    monkeypatch.setattr(account_view, 'closing_evaluation', lambda conn, day: Saved(id=1, created_at=day))
    reminders = daily_review._evaluation(account[0], '2026-12-22', [])['reminders']
    texts = [item['text'] for item in reminders if not item['text'].startswith('L3')]
    assert sorted(texts) == sorted(expected)
