"""Ledger collector/persistence contracts use invented structural accounts, never broker evidence."""
from contextlib import closing
from datetime import timedelta
import json
import os
import sqlite3
import threading

import pandas as pd
import pytest

from a_share_research import api_keys, db, overview
from a_share_research.account import evidence
from a_share_research.core.market_data import EMPTY_RESPONSE, MarketDataResult
from a_share_research.policy import account_input, benchmark, capture, daily_brief, holdings_check, monitor, registry, stop_alert
from a_share_research.policy.v0.market_quotes import PriceQuote
from support.policy import NOW, bind_empty_ledger, observe, scoped_parameters
from support.policy import run_monitor as run


@pytest.mark.parametrize(('entry', 'extra'), [
    (monitor, ()), (daily_brief, ()), (stop_alert, ({},)), (holdings_check, ()),
    (benchmark, ('2026-11-01',)),
], ids=['monitor', 'daily_brief', 'stop_alert', 'holdings_check', 'benchmark'])
def test_hash_once_across_real_collector_then_detect_tamper_at_next_entry(tmp_path, monkeypatch, entry, extra):
    path = tmp_path / 'app.db'
    with closing(db.migrate_database(path)) as conn:
        principal = api_keys.authenticate(conn, api_keys.create(conn, 'integrity-test'))
        bind_empty_ledger(conn, principal, tmp_path)
        manifest = registry.register(conn, scoped_parameters())
        active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='activate', reason='test')
        sha, = conn.execute('SELECT opening_evidence FROM account_books').fetchone()
        original = tmp_path / 'account-evidence' / sha
        metadata = original.stat()
        hash_file = evidence._hash_file
        hashed = []

        def count(fd, digest):
            hashed.append(digest)
            return hash_file(fd, digest)

        transport = monitor.bounded_capture

        def mutate_then_collect(*args, **kwargs):
            with original.open('r+b') as stream:
                first = stream.read(1)
                stream.seek(0)
                stream.write(bytes([first[0] ^ 1]))
            return transport(*args, **kwargs)

        monkeypatch.setattr(evidence, '_hash_file', count)
        monkeypatch.setattr(monitor, 'bounded_capture', mutate_then_collect)
        receipt = entry.run(conn, principal, path, 'first', active['id'], *extra)
        assert hashed == [sha]
        assert original.stat().st_size == metadata.st_size and original.stat().st_mode == metadata.st_mode
        if entry is monitor:
            # The optional card reader can degrade on a failed holdings verification.
            assert receipt['input']['research_result'] == {'status': 'ok', 'cards': [], 'missing': []}
        with pytest.raises(registry.PolicyError, match='证据无法核对') as error:
            entry.run(conn, principal, path, 'second', active['id'], *extra)
        assert error.value.status == 409 and hashed == [sha, sha]
        assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0] == 1


def test_ledger_collection_reads_scoped_projection_and_never_legacy_asset_file(ledger_monitor):
    configured = ledger_monitor
    book,_,_,calls=configured
    path,conn,principal,_,_=book
    (path.parent/'account-snapshot.json').write_text('deliberately invalid old asset file')
    receipt=run(configured)
    assert len(receipt['input']['local']['holdings'])==1
    assert receipt['input']['portfolio_value'] is None
    assert receipt['capture_context']['schema_version']==2
    assert receipt['capture_context']['source']['mode']=='ledger'
    assert receipt['capture_context']['source']['watermark']['account_id']=='a'
    assert run(configured)==receipt and len(calls)==1
    assert registry.evaluation(conn,principal,receipt['id'])==receipt
    assert registry.inspect(conn)==[]
    assert not [key for key in os.environ if key.startswith('POLICY_V0_')]


def test_total_only_observation_cannot_value_an_unpriced_holding(ledger_monitor):
    configured = ledger_monitor
    book,_,_,_=configured
    observe(book)
    receipt=run(configured)
    assert receipt['capture_context']['source']['asset']['portfolio_value']=='11200'
    assert receipt['input']['portfolio_value'] is None
    denominator=receipt['input']['denominator_evidence']
    assert denominator['ledger_cash']==10000.
    assert denominator['portfolio_value_as_of'] is None
    assert denominator['denominator_freshness_status']=='unknown'


def test_observation_during_network_collection_rejects_even_when_book_version_unchanged(ledger_monitor,monkeypatch):
    configured = ledger_monitor
    book,_,_,_=configured
    _,conn,_,_,_=book
    original=monitor.capture
    def changed(*args,**kwargs):
        bundle=original(*args,**kwargs)
        observe(book)
        assert conn.execute("SELECT version FROM account_books WHERE account_id='a'").fetchone()[0]==0
        return bundle
    monkeypatch.setattr(monitor,'capture',changed)
    with pytest.raises(registry.PolicyError,match='账户来源改变'):run(configured)
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0]==0


def test_wrong_bound_scope_rejects_before_collection(ledger_monitor):
    configured = ledger_monitor
    book,_,_,calls=configured
    _,conn,_,_,_=book
    binding=json.loads(conn.execute('SELECT watermark FROM account_source').fetchone()[0])
    binding['account_scope']='another-scope'
    conn.execute('UPDATE account_source SET watermark=?',(json.dumps(binding),))
    with pytest.raises(registry.PolicyError,match='账户范围'):run(configured)
    assert calls==[]


def test_source_change_during_quote_collection_is_rejected(ledger_monitor,monkeypatch):
    configured = ledger_monitor
    book,_,_,_=configured
    path,conn,_,_,_=book
    source=monitor._source(conn,path.parent)
    def quotes(codes, industry_cache, quote_day=None):
        observe(book)
        return {code:None for code in codes},None
    monkeypatch.setattr(capture.commands_holdings,'fetch_monitor_price_quotes',quotes)
    with pytest.raises(capture.CaptureError,match='source changed'):
        capture.collect(path,scoped_parameters(),source=source)


def test_projection_verifies_evidence_once_and_rechecks_binding_on_exit(ledger_monitor, monkeypatch):
    (path, conn, *_), *_ = ledger_monitor
    source = monitor._source(conn, path.parent)
    reads = []
    wm_checks = []
    read = account_input.read
    watermarks = account_input.watermarks

    def traced(*args, verify_evidence=True):
        reads.append(verify_evidence)
        return read(*args, verify_evidence=verify_evidence)

    def traced_wm(c):
        wm_checks.append(True)
        return watermarks(c)

    monkeypatch.setattr(account_input, 'read', traced)
    monkeypatch.setattr(account_input, 'watermarks', traced_wm)
    with pytest.raises(capture.CaptureError, match='source changed'):
        with capture.ledger_session(path, scoped_parameters(), source, lambda _: None):
            assert reads == [True] and wm_checks == []
            conn.execute("UPDATE account_source SET updated_at='2026-11-11T12:00:00+08:00' WHERE id=1")
    assert reads == [True] and wm_checks == [True]


def _temp_tables(conn):
    return {name for name, in conn.execute("SELECT name FROM temp.sqlite_master WHERE type='table'")}


def test_projection_lives_only_on_the_capture_connection(ledger_monitor):
    (path, conn, *_), *_ = ledger_monitor
    source = monitor._source(conn, path.parent)
    with capture.ledger_session(path, scoped_parameters(), source, _temp_tables) as (_, _, analysed):
        pass
    with capture.ledger_session(path, scoped_parameters(), source, _temp_tables, include_analysis=False) as (_, _, plain):
        pass
    assert {'holdings', 'holding_events'} <= plain < analysed
    assert _temp_tables(conn) == set()


def test_concurrent_captures_of_two_ledgers_never_cross(ledger_monitor, monkeypatch):
    """Two in-process captures overlap inside their projections and quote fetches without sharing state."""
    (first, conn, *_), *_ = ledger_monitor
    second = first.parent / 'other' / 'app.db'
    second.parent.mkdir()
    with closing(db.migrate_database(second)) as other:
        principal = api_keys.authenticate(other, api_keys.create(other, 'second-ledger'))
        bind_empty_ledger(other, principal, second.parent, account_id='b', cash='20000')
        sources = {first: monitor._source(conn, first.parent), second: monitor._source(other, second.parent)}
    overlap = threading.Barrier(2, timeout=10)
    snapshot = capture.commands_monitor._load_monitor_local_snapshot

    def read(projected):
        overlap.wait()  # both TEMP projections are open at once
        return snapshot(projected)

    def quotes(codes, industry_cache, quote_day=None):
        overlap.wait()  # both captures are past their reads and between source checks
        return {code: None for code in codes}, None

    monkeypatch.setattr(capture.commands_monitor, '_load_monitor_local_snapshot', read)
    monkeypatch.setattr(capture.commands_holdings, 'fetch_monitor_price_quotes', quotes)
    results = {}

    def collect(database):
        try:
            results[database] = monitor.capture(database, scoped_parameters(), source=sources[database])
        except BaseException as exc:
            results[database] = exc

    workers = [threading.Thread(target=collect, args=(database,)) for database in sources]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    one, two = results[first], results[second]
    assert [row['code'] for row in one['local']['holdings']] == ['600001']
    assert two['local'] == {'holdings': [], 'closed_count': 0}
    assert one['denominator_evidence']['ledger_cash'] == 10000.
    assert two['denominator_evidence']['ledger_cash'] == 20000. and two['portfolio_value'] == 20000.
    assert not [key for key in os.environ if key.startswith('POLICY_V0_')]


def test_monitor_overview_validates_capture_without_reading_input(ledger_monitor):
    (_, conn, *_), *_ = ledger_monitor
    receipt = run(ledger_monitor)

    def deny_input(action, table, column, *args):
        if action == sqlite3.SQLITE_READ and (table, column) == ('policy_evaluations', 'input'):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny_input)
    try:
        saved = overview._saved_monitor(conn)
        assert saved['capture_context'] == receipt['capture_context'] and saved['result'] == receipt['result']
    finally:
        conn.set_authorizer(None)
    assert overview.monitor_detail(conn, receipt['id']) == receipt


def test_saved_ledger_context_remains_valid_after_later_observation(ledger_monitor):
    configured = ledger_monitor
    receipt=run(configured)
    book,_,_,_=configured
    observe(book)
    assert registry.inspect(book[1])==[]
    assert run(configured)==receipt


def test_recorded_valuation_time_is_preserved_only_on_the_original_source(ledger_monitor):
    configured = ledger_monitor
    from a_share_research.account import ledger
    book,_,_,_=configured
    _,conn,principal,directory,sha=book
    stamp='2026-11-01T15:00:00+08:00'
    ledger.observe(conn,principal,'a',ledger.Observation(observed_at='2026-11-01T16:00:00+08:00',
        total_assets='11200',portfolio_value_as_of=stamp),directory,sha)
    receipt=run(configured)
    assert receipt['capture_context']['source']['asset']['portfolio_value_as_of']==stamp
    assert receipt['input']['denominator_evidence']['portfolio_value_as_of'] is None
    assert receipt['input']['denominator_evidence']['denominator_freshness_status']=='unknown'
    assert registry.evaluation(conn,principal,receipt['id'])==receipt
    assert registry.inspect(conn)==[]


def test_ledger_valuation_uses_same_batch_closing_quotes(ledger_monitor, monkeypatch):
    book, *_ = ledger_monitor
    observe(book, total='11200')
    close = NOW.replace(hour=15)
    monkeypatch.setattr(capture.domain, 'cst_now', lambda: close + timedelta(hours=1))

    def account_at(stamp, request_id):
        quote = PriceQuote(120., stamp.date().isoformat(), stamp.time().isoformat(), source='sina')
        monkeypatch.setattr(capture.commands_holdings, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None: ({'600001': quote}, None))
        return run(ledger_monitor, request_id)['result']['account']

    account = account_at(close, 'closing-quote')
    assert account['portfolio_value'] == 10000 + 100 * 120
    assert account['stock_weight_pct'] <= 100
    assert account['portfolio_value_as_of'] == close.isoformat()

    assert account_at(close - timedelta(days=1), 'previous-close')['portfolio_value'] is None
    assert account_at(close - timedelta(seconds=1), 'before-close')['portfolio_value'] is None


class Bars:
    """Cached daily-bar gateway stand-in: answers each requested window from a fixed result list."""

    def __init__(self, *results):
        self.results, self.windows = list(results), []

    def fetch_daily_bars(self, code, start, end):
        self.windows.append((code, start, end))
        return self.results.pop(0)


def test_suspended_holding_uses_last_daily_close_in_denominator(ledger_monitor, monkeypatch):
    frame = pd.DataFrame({'date': ['2026-09-29', '2026-09-30'], 'close': [9.0, 10.0]})
    bars = Bars(MarketDataResult(frame, 'ok', 'tushare.daily', NOW.isoformat(), source_as_of='2026-09-30'))
    monkeypatch.setattr(capture.market, 'market_data_provider', lambda: bars)
    bundle = run(ledger_monitor)['input']
    assert bundle['portfolio_value'] == 10000 + 100 * 10
    assert bundle['denominator_evidence']['portfolio_value_as_of'] == '2026-09-30T15:00:00+08:00'
    assert bundle['quotes']['600001'] is None
    assert bars.windows == [('600001', '2025-10-06', '2026-11-10')]


def test_last_close_falls_back_to_full_history_only_for_an_empty_window(monkeypatch):
    frame = pd.DataFrame({'date': ['2024-01-05'], 'close': [7.5]})
    empty = MarketDataResult(None, 'failed', 'tushare.daily', NOW.isoformat(), error_code=EMPTY_RESPONSE)
    bars = Bars(empty, MarketDataResult(frame, 'ok', 'tushare.daily', NOW.isoformat(), source_as_of='2024-01-05'))
    monkeypatch.setattr(capture.market, 'market_data_provider', lambda: bars)
    quote = capture.last_close('600001', NOW)
    assert (quote.price, quote.quote_as_of, quote.suspended) == (7.5, '2024-01-05T15:00:00', True)
    assert [start for _, start, _ in bars.windows] == ['2025-10-06', '1990-12-01']

    failed = Bars(MarketDataResult(None, 'failed', 'tushare.daily', NOW.isoformat(), error_code='TIMEOUT'))
    monkeypatch.setattr(capture.market, 'market_data_provider', lambda: failed)
    assert capture.last_close('600001', NOW) is None and len(failed.windows) == 1
