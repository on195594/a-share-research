"""Real localhost HTTP, isolated database and disposable web process; no worker or provider calls."""
import json

import httpx
import pytest

from a_share_research import api_keys, service
from support.batches import groups
from support.delivery import saved
from support.mcp import rpc, tool_data, tool_error


@pytest.fixture
def mcp(live_server):
    _, browser, url = live_server
    with httpx.Client(base_url=url, trust_env=False) as client:
        yield client, browser.headers['Authorization'].removeprefix('Bearer ')


def test_request_recovery_and_report_compaction_without_writes(live_server, mcp):
    conn, _, _ = live_server
    client, token = mcp
    run, report = saved(conn)
    _, failed = saved(conn, passed=False)
    caller = service.requester(conn, api_keys.authenticate(conn, token))
    queued = service.submit(conn, "600519", "lost-http-response", question="现金流", requester=caller)
    counts = [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("runs", "calls", "reports")]
    for name, args in (("research_status", {"request_id": "lost-http-response"}),
                       ("research_report", {"report_id": report})):
        assert rpc(client, "invalid", "tools/call", {"name": name, "arguments": args}).status_code == 401
    recovered = tool_data(client, token, "research_status", {"request_id": "lost-http-response", "compact": False})
    assert recovered["data"]["id"] == queued
    assert tool_error(client, token, "research_status", {"request_id": "unknown"})["code"] == "not_found"
    full = tool_data(client, token, "research_report", {"report_id": report, "compact": False})["data"]
    small = tool_data(client, token, "research_report", {"report_id": report, "compact": True})["data"]
    assert small["run_id"] == run and small["view"] == "compact"
    assert "pages" in full["evidence"]["sources"]["D0"]
    assert "pages" not in small["evidence"]["sources"]["D0"]
    rejected = tool_data(client, token, "research_report", {"report_id": failed, "compact": True})["data"]
    assert not rejected["passed"] and "summary" not in rejected["report"]
    assert rejected["diagnostics"]["problems"]
    assert counts == [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("runs", "calls", "reports")]


def test_annual_admission_and_polling_are_authenticated_and_idempotent(reading_server, mcp_tools, annual_clock):
    conn, browser, *_ = reading_server
    client, token = mcp_tools, browser.headers['Authorization'].removeprefix('Bearer ')
    year = '2026'
    request = {'name': 'research_batch_annual_request', 'arguments': {'year': year}}
    assert rpc(client, None, 'tools/call', request).status_code == 401
    result = tool_data(client, token, 'research_batch_annual_request', {'year': year})['data']
    assert result['created'] and result['status'] == 'queued'
    replay = tool_data(client, token, 'research_batch_annual_request', {'year': year})['data']
    assert not replay['created'] and replay['batch_id'] == result['batch_id']
    assert tool_error(client, token, 'research_batch_annual_request', {'year': '2020'})['code'] == 'conflict'
    # Inline frozen lists verify that expanded status exposes only mechanical members.
    frozen_groups = groups([{'code': '600519.SH'}], small=[])
    conn.execute("UPDATE batches SET status='frozen',as_of='20261127',frozen_at=?,groups=? WHERE id=?",
                 (result['created_at'], json.dumps(frozen_groups), result['batch_id']))
    status = tool_data(client, token, 'research_batch_annual_status', {'year': year, 'compact': False})['data']
    assert status['batch'] == {
        'id': result['batch_id'], 'status': 'frozen', 'created_at': result['created_at'],
        'error': None, 'frozen_at': result['created_at'], 'as_of': '20261127',
        'groups': frozen_groups, 'h1_meta': None, 'research_gaps': [],
    }
    assert conn.execute('SELECT COUNT(*) FROM batches').fetchone()[0] == 1


def test_historical_diagnostics_remain_read_only_and_labeled(live_server):
    from pathlib import Path
    conn, _, url = live_server
    run, report = saved(conn)
    # Captured diagnostic row; controller metadata is an explicit compatibility variant.
    captured = json.loads((Path(__file__).parent / 'data/evolution-note-plan-20261106.json').read_text())
    original = captured['diagnostic_runs'][0] | {'intent': 'diagnostic'}
    keys = tuple(original)
    conn.execute(f"INSERT INTO runs({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})", tuple(original.values()))
    root = original['id']
    conn.execute("UPDATE runs SET request=?,identity=? WHERE id=?",
                 (json.dumps({'source': {'event': 'evolution'}}),
                  json.dumps({'evolution': {'phase': 'rejected'}}), root))
    # The captured successful report exercises the historical diagnostic case reading path.
    conn.execute("UPDATE runs SET kind='diagnostic',intent='diagnostic',request=? WHERE id=?",
                 (json.dumps({'source': {'event': 'evolution_case', 'evolution_id': root}}), run))
    with httpx.Client(trust_env=False, follow_redirects=True) as browser:
        assert browser.post(url + '/auth/dev', headers={'Origin': url}, timeout=3).status_code == 200
        before = conn.total_changes
        for run_id in (root, run):
            with pytest.raises(service.RequestError, match='该类任务已下线') as error:
                service.run_summary(conn, run_id)
            assert error.value.status == 410
            page = browser.get(url + f'/runs/{run_id}', timeout=3)
            assert page.status_code == 410 and '该类任务已下线' in page.text
        assert service.report_view(conn, report)['purpose'] == 'diagnostic'
        page = browser.get(url + f'/reports/{report}', timeout=3)
        assert page.status_code == 200 and '历史已下线类型记录' in page.text
        assert conn.total_changes == before


def test_report_schema_describes_public_views():
    from a_share_research import report
    from a_share_research.contract import JUDGMENT_CONTRACT, MIN_INDEPENDENT_SECOND_CHECK_CONTRACT
    assert report.SCHEMA_VERSION == 3 and JUDGMENT_CONTRACT >= MIN_INDEPENDENT_SECOND_CHECK_CONTRACT == 26
    properties = set(report._CURRENT_ADAPTER.json_schema()['properties'])
    assert {'summary', 'risks', 'checkpoints'} <= properties and set(report.FAILED_FIELDS) <= properties
    assert set(report.CARD_FIELDS) <= set(report.COMPACT_FIELDS)
    for view in (report.COMPACT_FIELDS, report.CARD_FIELDS, report.FAILED_FIELDS):
        assert view and len(set(view)) == len(view)


def test_persistent_roles_cannot_use_owner_token_for_research(live_server, mcp):
    conn, _, _ = live_server
    client, _ = mcp
    for role in ('assistant', 'owner'):
        token = api_keys.create(conn, 'role-' + role, role=role)
        assert rpc(client, token, 'tools/list').status_code == (401 if role == 'owner' else 200)
        key = api_keys.authenticate(conn, token)
        assert api_keys.revoke(conn, key.key_id)
        assert rpc(client, token, 'tools/list').status_code == 401


def test_web_app_declares_no_legacy_api_routes(web):
    assert not any(getattr(r, 'path', '').startswith(('/api/', '/tools')) for r in web.app.routes)
