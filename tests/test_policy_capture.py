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
    def quotes(codes, industry_cache, quote_day=None):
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
    def quotes(codes, industry_cache, quote_day=None):
        asked.append(codes)
        return {'515800': PriceQuote(1.1, NOW.date().isoformat(), NOW.strftime('%H:%M:%S'), 'fixture')}, None
    monkeypatch.setattr(capture.commands_holdings, 'fetch_monitor_price_quotes', quotes)
    bundle = capture.collect(DATABASE, scoped_parameters(), source=SOURCE)
    assert asked == [['515800']] and bundle['quotes'] == {} and bundle['local']['holdings'] == []
    assert bundle['portfolio_value'] == pytest.approx(1200.)
    assert bundle['denominator_evidence']['ledger_cash'] == 100. and bundle['denominator_evidence']['benchmark_sleeve_shares'] == 1000


class Calendar:
    """Cached SSE calendar stand-in: Friday 2026-12-04 is the last session before the weekend."""

    def __init__(self, status='ok', empty=False):
        self.status, self.empty, self.calls = status, empty, []

    def fetch_trading_calendar(self, start, end):
        import pandas as pd
        from a_share_research.core.market_data import MarketDataResult
        self.calls.append((start, end))
        if self.status != 'ok':
            return MarketDataResult(None, 'failed', 'tushare.trade_cal', NOW.isoformat(), error_code='TIMEOUT')
        days = pd.date_range(start, end).date
        frame = pd.DataFrame({'cal_date': days, 'is_open': ['1' if day.weekday() < 5 else '0' for day in days]})
        return MarketDataResult(frame.iloc[:0] if self.empty else frame, 'ok', 'tushare.trade_cal', NOW.isoformat())


@pytest.mark.parametrize('stamp, expected', [
    ('2026-12-06T10:00:00+08:00', '2026-12-04'),  # Sunday
    ('2026-12-07T09:25:00+08:00', '2026-12-04'),  # Monday call auction, before the open
    ('2026-12-07T09:30:00+08:00', '2026-12-07'),
    ('2026-12-07T16:00:00+08:00', '2026-12-07'),
])
def test_quote_day_is_the_last_session_until_the_open(monkeypatch, stamp, expected):
    calendar = Calendar()
    monkeypatch.setenv('TUSHARE_TOKEN', 'structural')
    monkeypatch.setattr(capture.market, 'market_data_provider', lambda: calendar)
    assert capture._quote_day(datetime.fromisoformat(stamp)) == expected
    assert [end for _, end in calendar.calls] == [stamp[:10]]


@pytest.mark.parametrize('calendar', [Calendar(status='failed'), Calendar(empty=True), None])
def test_quote_day_falls_back_to_the_calendar_day(monkeypatch, calendar):
    if calendar is None:
        monkeypatch.delenv('TUSHARE_TOKEN', raising=False)
    else:
        monkeypatch.setenv('TUSHARE_TOKEN', 'structural')
    monkeypatch.setattr(capture.market, 'market_data_provider', lambda: calendar or pytest.fail('no token, no calendar'))
    assert capture._quote_day(datetime.fromisoformat('2026-12-06T10:00:00+08:00')) == '2026-12-06'


@pytest.mark.parametrize('stamp, quote_day, quote_time, accepted', [
    ('2026-12-06T10:00:00+08:00', '2026-12-04', '15:00:03', True),
    ('2026-12-06T10:00:00+08:00', '2026-12-04', '14:30:00', False),  # unfinished Friday session
    ('2026-12-07T10:00:00+08:00', '2026-12-07', '15:00:03', False),  # Friday close after Monday's open
    ('2026-12-06T10:00:00+08:00', '2026-12-06', '15:00:03', False),  # calendar unavailable
])
def test_holding_quote_values_only_the_completed_quote_session(stamp, quote_day, quote_time, accepted):
    from a_share_research.policy.v0.market_quotes import PriceQuote
    quote = PriceQuote(10., '2026-12-04', quote_time, 'sina')
    assert (capture.holding_quote('600001', quote, datetime.fromisoformat(stamp), quote_day) is quote) is accepted


@pytest.mark.parametrize('quote_time, value', [('15:00:03', 1200.), ('14:30:00', None)])
def test_weekend_collection_values_friday_close_and_records_its_session(collector, monkeypatch, quote_time, value):
    from a_share_research.policy.v0.market_quotes import PriceQuote
    sunday = datetime.fromisoformat('2026-12-06T10:00:00+08:00')
    monkeypatch.setattr(capture.domain, 'cst_now', lambda: sunday)
    monkeypatch.setenv('TUSHARE_TOKEN', 'structural')
    monkeypatch.setattr(capture.market, 'market_data_provider', Calendar)
    monkeypatch.setattr(capture, '_sleeve_shares', lambda conn, source: 1000)
    asked = []
    def quotes(codes, industry_cache, quote_day=None):
        asked.append(quote_day)
        return {'515800': PriceQuote(1.1, '2026-12-04', quote_time, 'sina')}, None
    monkeypatch.setattr(capture.commands_holdings, 'fetch_monitor_price_quotes', quotes)
    bundle = capture.collect(DATABASE, scoped_parameters(), source=SOURCE)
    assert asked == ['2026-12-04'] and bundle['quote_day'] == '2026-12-04'
    assert bundle['portfolio_value'] == (None if value is None else pytest.approx(value))
    evaluation.Bundle.model_validate(bundle)


def test_replayed_quote_day_must_be_an_iso_session_not_after_capture():
    parameters = scoped_parameters()
    base = dict(local={'holdings': [], 'closed_count': 0}, quotes={}, portfolio_value=100., industry_result=None,
                now=NOW.isoformat(), risk_policy=parameters, denominator_evidence={}, account_scope_required=False,
                research_result={'status': 'not_configured'})
    assert evaluation.validate_bundle(base | {'quote_day': '2026-11-10'}, parameters, evaluation.Bundle)[0].quote_day
    for bad in ('20261110', '2026-11-12', '2026-1-10', '2026-11-10T00:00'):
        with pytest.raises(evaluation.EvaluationError, match='quote_day'):
            evaluation.validate_bundle(base | {'quote_day': bad}, parameters, evaluation.Bundle)


def test_replay_reads_the_capture_day_in_shanghai_time():
    parameters = scoped_parameters()
    base = dict(local={'holdings': [], 'closed_count': 0}, quotes={}, portfolio_value=100., industry_result=None,
                risk_policy=parameters, denominator_evidence={}, account_scope_required=False,
                research_result={'status': 'not_configured'}, quote_day='2026-11-10')
    # 2026-11-10T18:00Z is 2026-11-11 02:00 in Shanghai: a prior-session capture in either spelling.
    for now in ('2026-11-11T02:00:00+08:00', '2026-11-10T18:00:00+00:00'):
        snapshot = evaluation.evaluate(base | {'now': now}, parameters)
        assert snapshot['as_of'].startswith('2026-11-11T02:00') and snapshot['stop_reason'] is None
