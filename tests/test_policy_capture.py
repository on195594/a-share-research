"""Collector boundaries use explicit empty-account structural fixtures, not financial evidence."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest

from a_share_research.policy import capture, evaluation
from support.policy import NOW, scoped_parameters

DATABASE = Path('unused-structural.db')
SOURCE = {
    'mode': 'ledger',
    'source_sha256': 'a' * 64,
    'updated_at': NOW.isoformat(),
    'watermark': {'schema_version': 1, 'account_id': 'a', 'account_scope': 'structural-scope', 'mirror_watermark': {}},
    'state_sha256': 'b' * 64,
    'account_version': 1,
    'asset': None,
}


@pytest.fixture
def collector(monkeypatch):
    calls = []
    monkeypatch.setattr(capture.domain, 'cst_now', lambda: NOW)
    @contextmanager
    def session(database, *, account_id=None, analysis=False):
        assert database == DATABASE
        yield (account_id, analysis)
    monkeypatch.setattr(capture.db, 'read_only_db_session', session)
    monkeypatch.setattr(capture, '_verify_ledger', lambda conn, database, source, *, verify_evidence: 100.0)
    monkeypatch.setattr(capture, '_sleeve_shares', lambda conn, source: 0)
    def local(conn):
        assert conn == ('a', True)
        calls.append('local')
        return {'holdings': [], 'closed_count': 0}
    def research(database, *, verify_evidence):
        assert database == DATABASE and verify_evidence is False
        calls.append('research')
        return {'status': 'not_configured', 'cards': []}
    def quotes(codes, industry_cache):
        assert codes == [] and industry_cache.parent.parent.parent == DATABASE.parent
        calls.append('quotes')
        return {}, None
    monkeypatch.setattr(capture.commands_monitor, '_load_monitor_local_snapshot', local)
    monkeypatch.setattr(capture.monitor_research, 'fetch_cards', research)
    monkeypatch.setattr(capture.commands_holdings, 'fetch_monitor_price_quotes', quotes)
    return calls


def test_collection_retains_ledger_denominator(collector):
    parameters = scoped_parameters(off_account_strategy_cash=30.)
    parameters['field_sources']['off_account_strategy_cash'] = 'policy_file'
    before = deepcopy(parameters)
    bundle = capture.collect(DATABASE, parameters, source=SOURCE)
    assert collector == ['local', 'research', 'quotes']
    assert parameters == before
    assert bundle['portfolio_value'] == 130.
    evidence = bundle['denominator_evidence']
    assert evidence['denominator_components'] == {'account_value': 100., 'off_account_strategy_cash': 30.}
    assert evidence['portfolio_value_source'] == 'ledger_cash_and_quotes'
    assert evidence['ledger_cash'] == 100.
    assert bundle['research_result']['status'] == 'not_configured'
    assert bundle['industry_result'] is None
    evaluation.Bundle.model_validate(bundle)


def test_collection_requires_ledger_source(collector):
    with pytest.raises(capture.CaptureError):
        capture.collect(DATABASE, scoped_parameters())
    assert collector == []


def test_scope_mismatch_rejected_before_market_call(collector):
    with pytest.raises(capture.CaptureError):
        capture.collect(DATABASE, scoped_parameters(account_scope='another-scope'), source=SOURCE)
    assert collector == []


@pytest.mark.parametrize('changes', [
    {'effective_from': '2027-01-01T00:00:00+08:00'},
    {'confirmed_at': '2027-01-01T00:00:00+08:00'},
    {'effective_to': '2026-02-01T00:00:00+08:00'},
])
def test_invalid_policy_window_rejected_before_market_call(collector, changes):
    with pytest.raises(capture.CaptureError):
        capture.collect(DATABASE, scoped_parameters(**changes), source=SOURCE)
    assert collector == []


def test_unconfirmed_scope_cannot_collect_live_inputs(collector):
    marker = 'not_applied_account_scope_required'
    parameters = dict(policy_id='structural', source=marker, status=marker, max_position_risk_pct=None,
                      max_portfolio_risk_pct=None, field_sources=dict(max_position_risk_pct=marker, max_portfolio_risk_pct=marker))
    with pytest.raises(capture.CaptureError):
        capture.collect(DATABASE, parameters, source=SOURCE)
    assert collector == []


def test_policy_expiring_during_collection_is_not_returned(collector, monkeypatch):
    clocks = iter((NOW, datetime.fromisoformat('2026-11-11T12:00:02+08:00')))
    monkeypatch.setattr(capture.domain, 'cst_now', lambda: next(clocks))
    with pytest.raises(ValueError, match='effective'):
        capture.collect(DATABASE, scoped_parameters(effective_to='2026-11-11T12:00:01+08:00'), source=SOURCE)
    assert collector == ['local', 'research', 'quotes']


def test_benchmark_sleeve_counts_in_the_denominator_without_becoming_a_holding(collector, monkeypatch):
    from a_share_research.policy.v0.market_quotes import PriceQuote
    monkeypatch.setattr(capture, '_sleeve_shares', lambda conn, source: 1000)
    asked = []
    def quotes(codes, industry_cache):
        asked.append(codes)
        return {'515800': PriceQuote(1.1, NOW.date().isoformat(), NOW.strftime('%H:%M:%S'), 'fixture')}, None
    monkeypatch.setattr(capture.commands_holdings, 'fetch_monitor_price_quotes', quotes)
    bundle = capture.collect(DATABASE, scoped_parameters(), source=SOURCE)
    assert asked == [['515800']] and bundle['quotes'] == {} and bundle['local']['holdings'] == []
    assert bundle['portfolio_value'] == pytest.approx(1200.)
    assert bundle['denominator_evidence']['ledger_cash'] == 100. and bundle['denominator_evidence']['benchmark_sleeve_shares'] == 1000
