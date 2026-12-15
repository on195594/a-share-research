"""Versioned analysis belongs to an economic cycle and its bound account."""
import pytest

from a_share_research import api_keys
from a_share_research.account import cycle_store, ledger
from a_share_research.policy import registry, service
from support.account_analysis import append, open_alert, request, rewrite
from support.policy import scoped_parameters, seed_baseline
from support.positions import batch, event, submit


@pytest.mark.parametrize(('parameters', 'ratio'), [({}, '0.5'), ({'main_entry_ratio': 0.35}, '0.35')])
def test_owner_policy_baseline_freezes_identity_and_stops(policy_book, parameters, ratio):
    conn, principal, _, sha = policy_book
    ledger.bind_account(conn, 'a')
    manifest = registry.register(conn, scoped_parameters(**parameters))
    registry.activate(conn, manifest['identity'], expected_id=0, request_id='first', reason='test')
    inputs = dict(expected_account_version=0, evidence_hashes=[sha], framework='C', framework_confident=True)
    first = service.initialize_cycle_baseline(conn, principal, ' a ', 'legacy:1', inputs)
    assert first['version'] == 0 and first['evidence_hashes'] == [sha]
    baseline = first['snapshot']['policy_baseline']
    assert baseline['policy_identity'] == manifest['identity']
    assert baseline['main_entry_ratio'] == ratio
    assert baseline['framework'] == 'C资源' and baseline['stop_loss_pct'] == ['0.82','0.75']
    assert service.initialize_cycle_baseline(conn, principal, 'a', 'legacy:1', inputs) == first
    with pytest.raises(ledger.LedgerError, match='不能覆盖'):
        service.initialize_cycle_baseline(conn, principal, 'a', 'legacy:1', inputs | {'framework':'B'})
    api_keys.revoke(conn, principal.key_id)
    with pytest.raises(registry.PolicyError) as denied:
        service.initialize_cycle_baseline(conn, principal, 'a', 'legacy:1', inputs)
    assert denied.value.status == 403


def test_new_cycle_appends_without_a_policy_baseline(policy_book):
    conn, _, _, _ = policy_book
    change = request(policy_book, [rewrite(retire_l3_ids=[]), open_alert()])
    first = append(policy_book, change)
    assert first['version'] == 1 and first['snapshot']['policy_baseline'] is None
    assert append(policy_book, change) == first
    rows = cycle_store.history(conn, 'a', 'legacy:1')['revisions']
    assert [r['version'] for r in rows] == [0,1]
    assert not rows[0]['snapshot']['theses'] and rows[1]['snapshot']['active_thesis_version'] == 1
    assert cycle_store.current(conn, 'another', 'legacy:1') is None
    assert cycle_store.history(conn, 'a', 'legacy:1', after_version=0, limit=1)['revisions'] == [first]


def test_closed_cycle_keeps_its_history_and_refuses_new_writes(policy_book):
    first = seed_baseline(policy_book)
    assert submit(policy_book, batch(policy_book, [event('sell')], shares=0, cash='11200'))['status'] == 'posted'
    with pytest.raises(ledger.LedgerError):
        append(policy_book, request(policy_book, [open_alert()]))
    assert cycle_store.current(policy_book[0], 'a', 'legacy:1') == first


@pytest.mark.parametrize('cycle,version', [('missing',0), ('legacy:1',1)])
def test_baseline_rejects_absent_cycle_or_stale_account_version(policy_book, cycle, version):
    conn, principal, _, sha = policy_book
    first = seed_baseline(policy_book)
    with pytest.raises(ledger.LedgerError):
        cycle_store.initialize_baseline(conn, 'a', cycle, first['snapshot']['policy_baseline'], [sha],
                                       expected_account_version=version, actor_key_id=principal.key_id)
    assert cycle_store.current_all(conn, 'a') == {'legacy:1':first}


@pytest.mark.parametrize('limit', [-1, 0, 1001, True])
def test_history_rejects_invalid_page_limit(policy_book, limit):
    conn, _, _, _ = policy_book
    seed_baseline(policy_book)
    with pytest.raises(ledger.LedgerError) as exc:
        cycle_store.history(conn, 'a', 'legacy:1', limit=limit)
    assert exc.value.status == 422