"""Structural policy accounts, monitor inputs and replay helpers."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path

from a_share_research.account import cycle_store, evidence, ledger, position_store
from a_share_research.account.reconciliation import Opening
from a_share_research.policy import service
from support.positions import policy_account_book


def run_monitor(configured,request_id='ledger-capture'):
    book,_,active,_=configured
    path,conn,principal,_,_=book
    return service.evaluate_monitor(conn,principal,path,request_id,active['id'])


NOW = datetime.fromisoformat('2026-11-11T12:00:00+08:00')


def scoped_parameters(**changes):
    return dict(policy_id='structural-policy', source='policy_file', account_scope='real', currency='CNY',
                effective_from='2026-01-01T00:00:00+08:00', effective_to=None,
                confirmed_at='2026-01-01T00:00:00+08:00', confirmation_ref='structural-only',
                max_position_risk_pct=2., max_portfolio_risk_pct=8.,
                field_sources={'max_position_risk_pct':'policy_file','max_portfolio_risk_pct':'policy_file'}) | changes


def bind_empty_ledger(conn, principal, directory: Path, *, account_id: str = 'a',
                      account_scope: str = 'real', cash: str = '10000') -> dict:
    """Bind an empty economic ledger for monitor fixtures."""
    ev_dir = directory / 'account-evidence'
    sha = evidence.store(ev_dir, b'Structural empty opening evidence; no investment or broker assertion')
    opened_at = datetime.fromisoformat('2026-01-01T00:00:00+08:00')
    ledger.initialize(conn, principal, account_id, Opening(positions={}, cash=cash), opened_at,
                      ev_dir, sha, tolerance=Decimal(0), account_scope=account_scope)
    position_store.initialize(conn, principal, account_id, [], ev_dir, [sha])
    return ledger.bind_account(conn, account_id, account_scope)


def seed_baseline(book, cycle_id='legacy:1', **changes):
    conn, principal, _, sha = book
    baseline = dict(policy_identity='structural-policy', framework='C资源', framework_confident=True,
                    stop_loss_pct=['0.82','0.75'], main_entry_ratio='0.5', seed_reference_cost='10',
                    seed_stop_loss=['8.5','8'], seed_initial_shares=100, seed_main_entry_basis='1000') | changes
    return cycle_store.initialize_baseline(conn, 'a', cycle_id, baseline, [sha], expected_account_version=0,
                                           actor_key_id=principal.key_id)


def policy_input_book(tmp_path):
    for book in policy_account_book(tmp_path):
        ledger.bind_account(book[0], 'a')
        seed_baseline(book)
        yield tmp_path / 'app.db', *book


def observe(book,total='11200'):
    _,conn,principal,directory,sha=book
    return ledger.observe(conn,principal,'a',ledger.Observation(observed_at='2026-11-01T15:00:00+08:00',total_assets=total),directory,sha)


def initialize_open_baselines(conn, principal, account_id, sha, framework='A'):
    """Freeze framework metadata after posting economic trades in a test account."""
    book = position_store.state(conn, principal, account_id)
    for cycle in book['projection']['cycles']:
        cycle_id = cycle['cycle_id']
        if (cycle['exit_date'] is None and cycle['code'] != '515800'
                and cycle_store.current(conn, account_id, cycle_id) is None):
            service.initialize_cycle_baseline(conn, principal, account_id, cycle_id,
                dict(expected_account_version=book['version'], evidence_hashes=[sha],
                     framework=framework, framework_confident=True))
