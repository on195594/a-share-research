import json
from datetime import datetime
from decimal import Decimal

from starlette.testclient import TestClient

from a_share_research import api_keys, db
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Opening
from a_share_research.industry import industry_cache_path
from a_share_research.policy import registry
from support.mcp import ORIGIN, tool_data
from support.policy import scoped_parameters


def test_posting_a_new_buy_registers_its_industry_framework(tmp_path, bind_account, mcp_app):
    path = tmp_path / 'app.db'
    conn = db.migrate_database(path)
    token = api_keys.create(conn, 'tool-caller')
    cache = industry_cache_path(tmp_path)
    cache.parent.mkdir(parents=True)
    # 600519 has a known industry, 600036 sits in no map entry.
    cache.write_text(json.dumps({'fetched_at': db.now(), 'industry_map': {'600519': '元器件'}}))
    directory = tmp_path / 'account-evidence'
    sha = evidence.store(directory, b'Structural new position evidence')
    principal = api_keys.authenticate(conn, token)
    ledger.initialize(conn, principal, 'test', Opening(positions={}, cash='3000'), datetime(2026, 11, 1),
                      directory, sha, tolerance=Decimal(0))
    position_store.initialize(conn, principal, 'test', [], directory, [sha])
    bind_account(conn, 'test', 'real')
    manifest = registry.register(conn, scoped_parameters())
    registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
    buys = [dict(kind='buy', code=code, shares=100, price='10', fees='0', tax='0',
                 occurred_at='2026-11-11T10:00:00+08:00') for code in ('600519', '600036')]
    args = dict(account_id='test', batch=dict(
        expected_version=0, evidence_hashes=[sha], events=buys,
        position_entries={str(i): dict(name=name) for i, name in enumerate(('甲', '乙'))},
        snapshot=dict(positions={'600519': 100, '600036': 100}, cash='1000',
                      market_values={'600519': '1000', '600036': '1000'}, total_assets='3000')))

    with TestClient(mcp_app(path), base_url=ORIGIN) as client:
        first = tool_data(client, token, 'account_submit', args)['data']
        assert first['status'] == 'posted'
        assert first['frameworks'] == [{'code': '600519', 'framework': 'F科技', 'stop_lines': ['8.000', '7.200']}]
        assert first['framework_pending'] == ['600036']
        # Resending an unknown outcome reports the same registration and writes nothing more.
        assert tool_data(client, token, 'account_submit', args)['data'] == first
    rows = conn.execute("SELECT company_key, snapshot ->> '$.policy_baseline.framework' FROM account_analysis_history"
                        ).fetchall()
    assert [tuple(row) for row in rows] == [('600519', 'F科技')]
    conn.close()
