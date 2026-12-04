"""Ledger collector/persistence contracts use invented structural accounts, never broker evidence."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3

import pandas as pd
import pytest

from a_share_research import api_keys, db, overview
from a_share_research.account import evidence
from a_share_research.core.market_data import MarketDataResult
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

        def count(fd, digest, content=None):
            hashed.append(digest)
            return hash_file(fd, digest, content)

        transport = monitor._capture

        def mutate_then_collect(*args, **kwargs):
            with original.open('r+b') as stream:
                first = stream.read(1)
                stream.seek(0)
                stream.write(bytes([first[0] ^ 1]))
            return transport(*args, **kwargs)

        monkeypatch.setattr(evidence, '_hash_file', count)
        monkeypatch.setattr(monitor, '_capture', mutate_then_collect)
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


def test_ledger_collection_reads_scoped_projection_and_never_legacy_asset_file(ledger_monitor,monkeypatch):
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
    assert 'POLICY_V0_ACCOUNT_SHADOW' not in capture.os.environ
    assert 'POLICY_V0_ANALYSIS_SHADOW' not in capture.os.environ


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


def test_child_detects_source_change_and_restores_projection_environment(ledger_monitor,monkeypatch):
    configured = ledger_monitor
    book,_,_,_=configured
    _,conn,_,_,_=book
    source=monitor._source(conn,book[0].parent)
    monkeypatch.setenv('POLICY_V0_ACCOUNT_SHADOW','previous-account')
    monkeypatch.setenv('POLICY_V0_ANALYSIS_SHADOW','previous-analysis')
    def quotes(codes):
        assert capture.os.environ['POLICY_V0_ACCOUNT_SHADOW']=='a'
        assert capture.os.environ['POLICY_V0_ANALYSIS_SHADOW']=='1'
        observe(book)
        return {code:None for code in codes},None
    monkeypatch.setattr(capture.commands_holdings,'fetch_monitor_price_quotes',quotes)
    with pytest.raises(capture.CaptureError,match='source changed'):
        capture.collect(scoped_parameters(),source=source)
    assert capture.os.environ['POLICY_V0_ACCOUNT_SHADOW']=='previous-account'
    assert capture.os.environ['POLICY_V0_ANALYSIS_SHADOW']=='previous-analysis'


def test_projection_verifies_evidence_once_and_rechecks_binding_on_exit(ledger_monitor, monkeypatch):
    (path, conn, *_), *_ = ledger_monitor
    source = monitor._source(conn, path.parent)
    reads = []
    read = account_input.read

    def traced(*args, verify_evidence=True):
        reads.append(verify_evidence)
        return read(*args, verify_evidence=verify_evidence)

    monkeypatch.setattr(account_input, 'read', traced)
    with pytest.raises(capture.CaptureError, match='source changed'):
        with capture._ledger_projection(source):
            assert reads == [True]
            conn.execute('UPDATE account_source SET source_sha256=? WHERE id=1', ('b' * 64,))
    assert reads == [True, False]


def test_projection_without_analysis_clears_and_restores_analysis_shadow(ledger_monitor, monkeypatch):
    (path, conn, *_), *_ = ledger_monitor
    source = monitor._source(conn, path.parent)
    monkeypatch.setenv('POLICY_V0_ACCOUNT_SHADOW', 'previous-account')
    monkeypatch.setenv('POLICY_V0_ANALYSIS_SHADOW', 'previous-analysis')
    with capture._ledger_projection(source, include_analysis=False):
        assert capture.os.environ['POLICY_V0_ACCOUNT_SHADOW'] == 'a'
        assert 'POLICY_V0_ANALYSIS_SHADOW' not in capture.os.environ
    assert capture.os.environ['POLICY_V0_ACCOUNT_SHADOW'] == 'previous-account'
    assert capture.os.environ['POLICY_V0_ANALYSIS_SHADOW'] == 'previous-analysis'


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
                            lambda codes: ({'600001': quote}, None))
        return run(ledger_monitor, request_id)['result']['account']

    account = account_at(close, 'closing-quote')
    assert account['portfolio_value'] == 10000 + 100 * 120
    assert account['stock_weight_pct'] <= 100
    assert account['portfolio_value_as_of'] == close.isoformat()

    assert account_at(close - timedelta(days=1), 'previous-close')['portfolio_value'] is None
    assert account_at(close - timedelta(seconds=1), 'before-close')['portfolio_value'] is None


def test_suspended_holding_uses_last_daily_close_in_denominator(ledger_monitor, monkeypatch):
    def daily_bars(self, code, start, end):
        assert code == '600001' and start < '2026-09-30' and end == '2026-11-10'
        frame = pd.DataFrame({'date': ['2026-09-29', '2026-09-30'], 'close': [9.0, 10.0]})
        return MarketDataResult(frame, 'ok', 'tushare.daily', NOW.isoformat(), source_as_of='2026-09-30')

    monkeypatch.setattr(capture.TushareMarketDataProvider, 'fetch_daily_bars', daily_bars)
    bundle = run(ledger_monitor)['input']
    assert bundle['portfolio_value'] == 10000 + 100 * 10
    assert bundle['denominator_evidence']['portfolio_value_as_of'] == '2026-09-30T15:00:00+08:00'
    assert bundle['quotes']['600001'] is None
