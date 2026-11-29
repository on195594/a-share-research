"""After-close decisions through the real queue, submission MCP, adjudicator and ledger."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from a_share_research import api_keys, capital_decide, capital_recommendations, db, deploy
from a_share_research.account import evidence, ledger, nav, position_store
from a_share_research.account.reconciliation import Opening
from a_share_research.policy import registry
from a_share_research.policy.v0 import account_store, commands_holdings, domain
from a_share_research.policy.v0.market_quotes import PriceQuote
from a_share_research.tools.registry import Context, ToolError, invoke
from support.policy import scoped_parameters

CLOSE = datetime.fromisoformat('2026-11-27T16:47:00+08:00')
KEEP = dict(decision='keep', holdings={}, changes=[], keep_reason='等待下份订单披露')


def buy(shares):
    return dict(decision='change', holdings={}, changes=[dict(
        legs=[dict(side='buy', code='600991', shares=shares, framework='A')],
        funding_source='账户现金', destination='买入候选公司', reason_vs_keep='订单回款改善',
        invalidating_evidence='下季应收款增幅超过营收', valid_until='2026-12-07')])


@pytest.fixture
def account(tmp_path, bind_account, monkeypatch):
    with closing(db.connect(tmp_path / 'app.db')) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'fictional owner', role='owner'))
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fictional assistant', role='assistant'))
        directory = tmp_path / 'evidence'
        sha = evidence.store(directory, b'fictional opening')
        ledger.initialize(conn, assistant, 'fictional-asset-book', Opening(positions={}, cash=5000),
                          CLOSE.replace(hour=9), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fictional-asset-book', [], directory, [sha])
        account_store.initialize(conn, assistant, 'fictional-asset-book', directory, [sha])
        bind_account(conn, 'fictional-asset-book')
        params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18, max_trial_principal=20000,
                                   drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, owner, params)
        registry.activate(conn, owner, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
        conn.execute("""INSERT INTO batches(status,created_at,as_of,rule,q5,q20)
            VALUES ('researching',?,'20261127','{}','["600991.SH"]','[{"code":"600991.SH","name":"候选"}]')""",
                     (CLOSE.isoformat(),))
        monkeypatch.setattr(domain, 'cst_now', lambda: CLOSE)
        monkeypatch.setattr(db, 'now', lambda: CLOSE.isoformat())
        monkeypatch.setattr(nav.CloseHistory, 'trading_days', lambda self, start, end: {CLOSE.date()})
        quote = PriceQuote(10, '2026-11-27', '15:00:00', 'fixture')
        monkeypatch.setattr(commands_holdings, 'fetch_monitor_price_quotes',
                            lambda codes: ({code: quote for code in codes}, None))
        yield Context(conn, tmp_path / 'app.db', assistant, account_shadow_enabled=True), owner


def scripted(monkeypatch, proposals):
    feedback = []

    async def compare(session):
        async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
            group.start_soon(session.serve, *server_io)
            async with ClientSession(*client_io) as client:
                await client.initialize()
                declared = {t.name: t.input_schema for t in (await client.list_tools()).tools}
                assert declared['submit_proposal'] == capital_recommendations.Proposal.model_json_schema()
                task = (await client.call_tool('next_comparison', {})).structured_content
                assert (task['task'], task['tool'], task['max_attempts']) == ('capital_decide', 'submit_proposal', 2)
                messages = [dict(role='system', content=task['system_prompt']), dict(role='user', content=task['prompt'])]
                tools = [dict(name=task['tool'], parameters=declared[task['tool']])]
                for n, proposal in enumerate(proposals, 1):
                    call = dict(step=task['task'], messages=messages, tools=tools, response=proposal,
                                error_kind=None, identity={}, usage=None, seconds=0, stop_reason='toolUse')
                    audit = await client.call_tool('record_call', call)
                    assert audit.structured_content == {'attempt': n}
                    reply = await client.call_tool(task['tool'], proposal)
                    feedback.append(reply)
                    messages.extend([dict(role='assistant', content=proposal),
                                     dict(role='toolResult', content=reply.structured_content)])
                assert (await client.call_tool('next_comparison', {})).structured_content == {'status': 'done'}
            await client_io[1].aclose()

    monkeypatch.setattr(capital_decide.runner_process, 'run_capital', lambda session: anyio.run(compare, session))
    return feedback


def test_keep_freezes_once_across_manual_and_scheduled_triggers(account, monkeypatch):
    ctx, owner = account
    first = invoke(ctx, 'capital_decision_request', {})['data']
    scheduled = invoke(ctx, 'schedule_run', dict(job='capital_decide', slot='2026-11-27'))['data']
    assert scheduled['status'] == 'ready' and scheduled['text'] == '' and scheduled['result'] == first
    replies = scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(ctx.connection) and not replies[0].is_error
    monkeypatch.setattr(domain, 'cst_now', lambda: CLOSE + timedelta(days=1))
    replay = invoke(replace(ctx, principal=owner), 'capital_decision_request', {})['data']
    assert replay == first | dict(status='done', recommendation_id=1)
    assert not capital_decide.tick(ctx.connection)
    record = capital_recommendations.get(ctx.connection, replay['recommendation_id'])
    assert record['proposal'] == KEEP and record['ruling']['legs'] == []
    assert record['request_id'] == 'capital:structural-scope:2026-11-27'
    assert ctx.connection.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == 1


@pytest.mark.parametrize('initial,corrected,problem,last_status', [
    (buy(700), buy(100), 'insufficient_cash', 'executable'),
    (buy(700), buy(600), 'insufficient_cash', 'rejected'),
    (buy(101), buy(100), 'rounded_to_lot', 'executable'),
    (buy('bad'), buy(100), 'changes.0.legs.0.shares', 'executable'),
])
def test_submission_correction_and_final_ruling(account, monkeypatch, initial, corrected, problem, last_status):
    ctx, _ = account
    first = invoke(ctx, 'capital_decision_request', {})['data']
    replies = scripted(monkeypatch, [initial, corrected])
    assert capital_decide.tick(ctx.connection)
    assert len(replies) == 2 and replies[0].is_error and not replies[1].is_error
    feedback = replies[0].structured_content
    if 'legs' in feedback:
        assert feedback['legs'][0]['reason_code'] == problem
        assert '600991' in feedback['legs'][0]['detail']
    else:
        assert problem in feedback['error']
    final = capital_recommendations.get(ctx.connection, replies[1].structured_content['recommendation_id'])
    assert final['proposal'] == corrected
    leg, = final['ruling']['legs']
    assert leg['status'] == last_status
    if last_status == 'rejected':
        assert leg['reason_code'] == 'insufficient_cash' and leg['executed_shares'] == 0
        assert final['ruling']['cash_after'] == 5000
    calls, = ctx.connection.execute('SELECT calls FROM capital_decision_tasks WHERE id=?', (first['task_id'],)).fetchone()
    assert json.loads(calls)[1]['messages'][-1]['content'] == feedback


def test_pending_capital_task_blocks_release_after_migration(account, monkeypatch):
    ctx, _ = account
    ctx.connection.execute("UPDATE batches SET status='failed'")
    with db.transaction(ctx.connection):
        db._migrate_v28(ctx.connection)
    invoke(ctx, 'capital_decision_request', {})
    with pytest.raises(RuntimeError, match='资金决定'):
        deploy.idle(ctx.database)
    scripted(monkeypatch, [KEEP])
    capital_decide.tick(ctx.connection)
    deploy.idle(ctx.database)


def test_request_before_close_reports_conflict_without_queuing(account, monkeypatch):
    ctx, _ = account
    monkeypatch.setattr(domain, 'cst_now', lambda: CLOSE.replace(hour=14))
    with pytest.raises(ToolError, match='收盘行情') as exc:
        invoke(ctx, 'capital_decision_request', {})
    assert exc.value.code == 'conflict'
    assert not capital_decide.tick(ctx.connection)
