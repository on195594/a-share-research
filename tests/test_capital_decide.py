"""After-close decisions through the real queue, submission MCP, adjudicator and ledger."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import json

import anyio
import jsonschema
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from support.continuation import insert_captured_report
from a_share_research.report import BlindSecondCheckRun, CapitalFollowupRun, UserQuestionRun
from a_share_research import (
    api_keys, candidates, capital_decide, capital_material, capital_recommendations, capital_scoring, contract,
    capital_simulation, db, deploy, market, overview, reading, ready_set, report as report_body, research_queries,
    service, stance,
)
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Opening
from a_share_research.evidence import material_hash
from a_share_research.core.market_data import MarketDataResult
from a_share_research.policy import registry
from support.batches import groups
from support.policy import initialize_open_baselines
from a_share_research.core.providers.sina_quotes import PriceQuote
from a_share_research.tools.registry import Context, ToolError, invoke
from support.policy import scoped_parameters

CLOSE = datetime.fromisoformat('2026-11-27T16:47:00+08:00')
MONDAY = CLOSE + timedelta(days=3)
KEEP = dict(decision='keep', holdings={}, changes=[], keep_reason='等待下份订单披露')


SAMPLES = json.loads((Path(__file__).parent / 'data/valuation-warning-reports-20261105.json').read_text())['reports']


def publish_sample(conn, report, *, request=UserQuestionRun()):
    code = report['code'][:6]
    run = db.create_run(conn, code, status='done', **request.db_fields())
    # Structural provenance for captured judgments: not an assertion about the historical author's input.
    data = dict(market_date=report['body']['market_date'], capture=report['id'], extra={'context': []})
    db.update_run(conn, run, created_at=report['created_at'], finished_at=report['finished_at'], identity='{"contract":26}')
    sha = db.save_material(conn, run, dict(version=1, data=data, sha256=material_hash(data)))
    insert_captured_report(conn, run, code, report['name'], report['period'], True, report['verdict'],
                   report['body'] | dict(material_sha256=sha))
    return run


def publish_confirmed_zijin(conn):
    publish_sample(conn, SAMPLES[0])
    return publish_sample(conn, SAMPLES[2], request=BlindSecondCheckRun())


def buy(shares, valid_until='2026-12-07'):
    return dict(decision='change', holdings={}, changes=[dict(
        legs=[dict(side='buy', code='601899', shares=shares)],
        funding_source='账户现金', destination='买入候选公司', reason_vs_keep='订单回款改善',
        invalidating_evidence='下季应收款增幅超过营收', valid_until=valid_until)])


@pytest.fixture
def account(tmp_path, bind_account, monkeypatch):
    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'fictional owner', role='owner'))
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fictional assistant'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional opening')
        ledger.initialize(conn, assistant, 'fictional-asset-book', Opening(positions={}, cash=15000),
                          CLOSE.replace(hour=9), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fictional-asset-book', [], directory, [sha])
        bind_account(conn, 'fictional-asset-book')
        params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                                   drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
        initialize_open_baselines(conn, assistant, 'fictional-asset-book', sha)
        monkeypatch.setattr(db, 'now', lambda: CLOSE.isoformat())
        for code in ('600991', '600993'):
            run = db.create_run(conn, code, status='done')
            insert_captured_report(conn, run, code, '候选', '2026-06-30', True, '值得继续研究', dict(summary='核对回款'))
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {CLOSE.date()})
        quote = PriceQuote(10, '2026-11-27', '15:00:00', 'fixture')
        # Real Tushare stock_basic label of 300750, a confirmed (F科技) industry.
        industries = MarketDataResult({code: '电气设备' for code in ('600991', '600993', '000994')}, 'ok',
                                      'tushare.stock_basic', CLOSE.isoformat())
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None: ({code: quote for code in codes}, industries))
        yield Context(conn, tmp_path / 'app.db', assistant), owner


@pytest.fixture
def ready_account(account, monkeypatch):
    ctx, _ = account
    publish_confirmed_zijin(ctx.connection)
    fetch = market.fetch_monitor_price_quotes

    def prices(codes, industry_cache, quote_day=None):
        quotes, industries = fetch(codes, industry_cache)
        for report in SAMPLES[:2]:
            quotes[report['code'][:6]] = PriceQuote(report['body']['valuation_calc']['close'], CLOSE.date().isoformat(),
                                                    '15:00:00', 'captured report close')
        return quotes, replace(industries, value=industries.value | {'601899': '铜', '002946': '食品'})

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', prices)
    return account


def scripted(monkeypatch, proposals):
    feedback = []

    async def compare(session):
        async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
            group.start_soon(session.serve, *server_io)
            async with ClientSession(*client_io) as client:
                await client.initialize()
                declared = {t.name: t.input_schema for t in (await client.list_tools()).tools}
                assert declared.keys() == {'submit_proposal', 'evaluate_legs', 'record_call'}
                held = sorted(session.snapshot.holdings)
                assert declared['submit_proposal'] == capital_decide.proposal_schema(held)
                assert declared['submit_proposal']['properties']['holdings']['required'] == held
                assert declared['evaluate_legs'] == capital_decide.EVALUATE_LEGS_SCHEMA
                assert '$defs' not in declared['evaluate_legs']
                assert '$ref' not in json.dumps(declared['evaluate_legs'])
                resource, = (await client.list_resources()).resources
                assert str(resource.uri) == 'capital://task/context' and resource.mime_type == 'application/json'
                task = json.loads((await client.read_resource(resource.uri)).contents[0].text)
                assert (task['task_id'], task['max_attempts']) == (session.task_id, 4)
                messages = [dict(role='system', content=task['system_prompt']), dict(role='user', content=task['prompt'])]
                tools = [dict(name='submit_proposal', parameters=declared['submit_proposal'])]
                for n, proposal in enumerate(proposals, 1):
                    call = dict(step='capital_decide', messages=messages, tools=tools, response=proposal,
                                error_kind=None, identity={}, usage=None, seconds=0, stop_reason='toolUse')
                    audit = await client.call_tool('record_call', call)
                    assert audit.structured_content == {'attempt': n}
                    reply = await client.call_tool('submit_proposal', proposal)
                    feedback.append(reply)
                    messages.extend([dict(role='assistant', content=proposal),
                                     dict(role='toolResult', content=reply.structured_content)])
            await client_io[1].aclose()

    monkeypatch.setattr(capital_decide.runner_process, 'run_capital', lambda session: anyio.run(compare, session))
    return feedback


def test_evaluate_legs_schema_inlines_the_leg_without_changing_its_constraints():
    expected = capital_decide.EvaluateLegsInput.model_json_schema()
    leg = expected.pop('$defs')['RequestedLeg']
    expected['properties']['legs']['items'] = leg
    assert capital_decide.EVALUATE_LEGS_SCHEMA == expected


def test_model_legs_exclude_host_framework():
    schema = capital_decide.proposal_schema(['600981'])
    decision = schema['properties']['holdings']['properties']['600981']
    assert set(decision['properties']) == {'reason'} and not decision['additionalProperties']
    trial = capital_decide.EVALUATE_LEGS_SCHEMA['properties']['legs']['items']
    assert set(trial['properties']) == set(trial['required']) == {'side', 'code', 'shares'}
    assert not trial['additionalProperties']
    for name in ('changes', 'alternatives'):
        assert schema['properties'][name]['items']['properties']['legs']['items'] == trial


def test_proposal_schema_rejects_retired_research_requests():
    schema = capital_decide.proposal_schema([])
    jsonschema.validate(KEEP, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(KEEP | dict(research=[dict(code='600991', gap_index=0)]), schema)


def publish_gap_cards(conn, code, gaps):
    # Reattach the confirmed pair to fixture codes. The later blind card owns the public questions.
    for sample, request in [(SAMPLES[0], UserQuestionRun()), (SAMPLES[2], BlindSecondCheckRun())]:
        publish_sample(conn, sample | dict(code=code + '.SH', name='候选', period='2026-12-31',
                                          body=sample['body'] | dict(gaps=gaps)), request=request)


def test_scope_ending_in_version_does_not_share_another_accounts_rerun(account):
    ctx, _ = account
    conn = ctx.connection
    day = '2026-11-27'
    base = capital_recommendations.task_key('pool#v1', day)
    rerun = capital_recommendations.task_key('pool', day, version=1)
    assert base != rerun
    for scope, version, key in (('pool#v1', None, base), ('pool', 1, rerun)):
        conn.execute("INSERT INTO capital_decision_tasks(request_id,scope,close_day,ledger_version,created_by,created_at,status,calls) "
                     "VALUES (?,?,?,?,?,?,'queued','[]')", (key, scope, day, version, ctx.principal.key_id, db.now()))
    for scope, version, key in (('pool#v1', None, base), ('pool', 1, rerun)):
        row = capital_recommendations.latest_task(conn, scope)
        assert (row['request_id'], row['scope'], row['close_day'], row['ledger_version']) == (key, scope, day, version)


def test_tick_reads_task_columns_directly(account, monkeypatch):
    ctx, _ = account
    conn = ctx.connection
    conn.execute(
        "INSERT INTO capital_decision_tasks(request_id,scope,close_day,created_by,created_at,status,calls) "
        "VALUES ('opaque-key','real','2026-11-27',?,?,'queued','[]')",
        (ctx.principal.key_id, db.now()),
    )
    replies = scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(conn) and not replies[0].is_error
    rec = capital_recommendations.get(conn, 1)
    assert (rec['request_id'], rec['account_scope'], rec['close_day'], rec['ledger_version']) == (
        'opaque-key', 'real', '2026-11-27', None
    )


def test_keep_freezes_once_across_manual_and_scheduled_triggers(account, monkeypatch):
    ctx, owner = account
    conn = ctx.connection
    publish_gap_cards(conn, '600991', CARD_GAPS)
    before = conn.execute('SELECT count(*) FROM runs').fetchone()[0]
    first = invoke(ctx, 'capital_decision_request', {})['data']
    scheduled = invoke(ctx, 'schedule_run', dict(job='capital_decide', slot='2026-11-27'))['data']
    assert scheduled['status'] == 'ready' and scheduled['text'] == '' and scheduled['result'] == first
    replies = scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(ctx.connection) and not replies[0].is_error
    monkeypatch.setattr(db, 'now', lambda: (CLOSE + timedelta(days=1)).isoformat())
    replay = invoke(replace(ctx, principal=owner), 'capital_decision_request', {})['data']
    assert replay == first | dict(status='done', recommendation_id=1)
    assert_idle_fast_path(ctx.connection, monkeypatch)
    record = capital_recommendations.get(ctx.connection, replay['recommendation_id'])
    assert record is not None and record['proposal'] == KEEP and record['ruling']['legs'] == []
    assert record['request_id'] == 'capital:real:2026-11-27'
    assert ctx.connection.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == 1
    assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == before


# Real gaps of production blind report #216 (603606 东方电缆, 2026 Q3), placed on the real 601899 sample.
CARD_GAPS = ['缺三季末主要客户的合同到期日、逾期账龄及期后实际到账，无法区分正常结算时差与信用质量恶化。',
             '缺应付票据逐月到期额、可提取授信和客户回款排期，无法判断集中到期时的资金余量。']


def test_capital_reads_blind_gaps_but_cannot_dispatch_research(account, monkeypatch):
    ctx, _ = account
    conn = ctx.connection
    publish_gap_cards(conn, '600991', CARD_GAPS)
    private = db.create_run(conn, '600991', status='done', **UserQuestionRun(holdings_context=True).db_fields())
    sample = SAMPLES[0]
    insert_captured_report(conn, private, '600991', '候选', '2026-12-31', True, sample['verdict'],
                           sample['body'] | dict(gaps=['知仓私有缺口']))
    count = conn.execute('SELECT count(*) FROM runs').fetchone()[0]
    invoke(ctx, 'capital_decision_request', {})
    legacy = KEEP | dict(research=[dict(code='600991', gap_index=0)])
    replies = scripted(monkeypatch, [legacy, KEEP])
    assert capital_decide.tick(conn)
    assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == count
    rejected, accepted = replies
    assert rejected.is_error and 'research' in rejected.structured_content['error']
    assert not accepted.is_error
    row = conn.execute('SELECT calls, recommendation_id FROM capital_decision_tasks').fetchone()
    first = json.loads(row['calls'])[0]
    assert 'research' not in first['tools'][0]['parameters']['properties']
    material = json.loads(first['messages'][1]['content'])
    assert not {'research_questions', 'research_blocked'} & material.keys()
    assert next(c for c in material['candidates'] if c['code'] == '600991')['card']['gaps'] == CARD_GAPS
    record = capital_recommendations.get(conn, row['recommendation_id'])
    assert record is not None and record['proposal'] == KEEP


@pytest.mark.parametrize('initial,corrected,problem,last_status', [
    (buy(700), buy(100), 'insufficient_cash', 'executable'),
    (buy(700), buy(600), 'insufficient_cash', 'rejected'),
    (buy(101), buy(100), 'rounded_to_lot', 'executable'),
    (dict(buy(100), changes=[dict(buy(100)['changes'][0], legs=[dict(side='buy', code='601899', shares=100, framework='A')])]),
     buy(100), 'changes.0.legs.0.framework', 'executable'),
    (KEEP | dict(alternatives=[dict(legs=[dict(side='buy', code='601899', shares=100, framework='C')], verdict='等待')]),
     buy(100), 'alternatives.0.legs.0.framework', 'executable'),
    (KEEP | dict(research=[dict(code='600991', question='账户持有100股，订单是否续签？')]), buy(100), 'research', 'executable'),
    (buy(100, valid_until='2026-11-27'), buy(100), 'valid_until', 'executable'),
    (buy('bad'), buy(100), 'changes.0.legs.0.shares', 'executable'),
])
def test_submission_correction_and_final_ruling(ready_account, monkeypatch, initial, corrected, problem, last_status):
    ctx, _ = ready_account
    first = invoke(ctx, 'capital_decision_request', {})['data']
    proposals = [initial, *([initial] * 2 if last_status == 'rejected' else []), corrected]
    replies = scripted(monkeypatch, proposals)
    assert capital_decide.tick(ctx.connection)
    assert len(replies) == len(proposals) and replies[0].is_error and not replies[-1].is_error
    feedback = replies[0].structured_content
    if 'legs' in feedback:
        assert feedback['legs'][0]['reason_code'] == problem
        assert '601899' in feedback['legs'][0]['detail']
    else:
        assert problem in feedback['error']
    final = capital_recommendations.get(ctx.connection, replies[-1].structured_content['recommendation_id'])
    assert final is not None
    change, = corrected['changes']
    bound = change['legs'][0] | dict(framework='C资源')
    assert final['proposal'] == corrected | dict(changes=[change | dict(legs=[bound])])
    assert not ctx.connection.execute("SELECT 1 FROM runs WHERE intent='capital_followup'").fetchone()
    leg, = final['ruling']['legs']
    assert leg['status'] == last_status
    if last_status == 'rejected':
        assert leg['reason_code'] == 'insufficient_cash' and leg['executed_shares'] == 0
        assert final['ruling']['cash_after'] == 15000
    calls, = ctx.connection.execute('SELECT calls FROM capital_decision_tasks WHERE id=?', (first['task_id'],)).fetchone()
    assert json.loads(calls)[1]['messages'][-1]['content'] == feedback


def test_split_opening_uses_material_framework_even_after_rejection(ready_account, monkeypatch):
    ctx, _ = ready_account
    conn = ctx.connection
    # 15,000 cash, 6% budget. At 15, 300 shares pass under A but exceed the C stop budget.
    fetch = market.fetch_monitor_price_quotes

    def prices(codes, industry_cache, quote_day=None):
        quotes, industries = fetch(codes, industry_cache, quote_day=quote_day)
        quote = quotes['601899']
        assert quote is not None
        quotes['601899'] = replace(quote, price=15)
        return quotes, industries

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', prices)
    invoke(ctx, 'capital_decision_request', {})
    proposal = buy(400)
    proposal['changes'] += buy(300)['changes'] + buy(100)['changes']
    legs = [change['legs'][0] for change in proposal['changes']]
    proposal['alternatives'] = [dict(legs=legs, verdict='核对同一组拆单')]
    trial = {}

    def exercise(session):
        for attempt in range(session.limit):
            session._record(dict(step='capital_decide', messages=[], tools=[], response=proposal,
                                 error_kind=None, identity={}, usage=None, seconds=0, stop_reason='toolUse'))
            if not attempt:
                trial.update(session._evaluate_legs({'legs': legs}).structured_content)
            reply = session._submit(proposal)
            assert reply.is_error == (attempt < session.limit - 1)

    monkeypatch.setattr(capital_decide.runner_process, 'run_capital', exercise)
    assert capital_decide.tick(conn)
    assert [leg['reason_code'] for leg in trial['legs']] == ['position_risk_limit', 'position_risk_limit', None]
    record = capital_recommendations.get(conn, 1)
    assert record is not None
    assert record['ruling']['legs'] == trial['legs'] == record['ruling']['alternatives'][0]['legs']
    assert all('framework' not in leg for leg in legs)
    for group in record['proposal']['changes'] + record['proposal']['alternatives']:
        assert all(leg['framework'] == 'C资源' for leg in group['legs'])
    pending, = capital_simulation.start(record, record['close_day'])['result']['legs']
    assert (pending['index'], pending['shares'], pending['framework']) == (2, 100, 'C资源')


def test_legacy_followup_remains_readable_but_cannot_be_dispatched(account):
    ctx, _ = account
    conn = ctx.connection
    old = CapitalFollowupRun(question=CARD_GAPS[0])
    run_id = publish_sample(conn, SAMPLES[0], request=old)
    assert service.run_input_mode(conn, run_id) == 'blind'
    code = SAMPLES[0]['code'][:6]
    report_id, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run_id,)).fetchone()
    assert service.company_card(conn, code)['report_id'] == report_id
    with pytest.raises(research_queries.RequestError, match='盲研分派'):
        research_queries.enqueue_blind_run(conn, 'retired', code=code, run_request=old)


def test_near_miss_preserves_older_veto_despite_price_and_independent_check(account, monkeypatch):
    ctx, _ = account
    sample = SAMPLES[0]
    publish_sample(ctx.connection, sample | {'body': sample['body'] | {'stance_calc': {'action': '回避'}}})
    publish_sample(ctx.connection, SAMPLES[2], request=BlindSecondCheckRun())
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(ctx.connection) and not replies[-1].is_error
    calls, = ctx.connection.execute('SELECT calls FROM capital_decision_tasks').fetchone()
    material = json.loads(json.loads(calls)[0]['messages'][1]['content'])
    near, = material['candidates']
    assert near['confirmation'] == '已独立二检' and not near['ready']
    assert min(near['thresholds']) >= float(material['snapshot']['candidate_closes'][near['code']])
    assert near['stance_actions'] == [SAMPLES[2]['body']['stance_calc']['action'], '回避']


def test_model_ranks_ready_and_watch_separately_and_does_not_promote_a_veto():
    # Dec 9 BYD and 申通, plus structural variants for the ready/veto paths.
    closes = {'002594': '71.56', '002468': '14.83', '601899': '25', '600519': '1539.8'}
    card = dict(stance_action='等价格')
    def sample(code, threshold, *, ready=False, action='等价格'):
        return dict(code=code, name=code, card=card, thresholds=[threshold, threshold], ready=ready,
                    confirmation='已独立二检' if ready or action == '回避' else '缺独立二检',
                    period_cards=[card, dict(stance_action=action)])
    items = [sample('002468', 14.15699), sample('600519', 1600, action='回避'),
             sample('002594', 70.40852), sample('601899', 26, ready=True)]
    data = dict(candidates=items, snapshot=dict(candidate_closes=closes))
    ranked = capital_material.for_model(data)['candidates']
    assert [r['code'] for r in ranked] == ['601899', '002594', '002468', '600519']
    assert ranked[1]['ready'] is False and 'card' not in ranked[1]
    assert items[0]['code'] == '002468'  # leave the host snapshot intact


def test_near_candidate_distinguishes_auto_check_from_work_in_progress(account):
    ctx, _ = account
    conn = ctx.connection
    publish_sample(conn, SAMPLES[0])

    def check_path():
        _, _, full = capital_material.prepare(conn)
        watch, = capital_material.for_model(full)['candidates']
        assert not watch['ready'] and watch['confirmation'] == '单卡待二检'
        return watch['check_path']

    assert check_path() == '可自动二检'
    run = db.create_run(conn, '601899', status='queued', intent='continuation')
    assert check_path() == '研究在途'
    db.update_run(conn, run, status='failed')
    db.create_run(conn, '601899', status='running', **BlindSecondCheckRun().db_fields())
    assert check_path() == '研究在途'


def test_near_miss_is_not_an_opening_or_a_new_research_assignment(ready_account, monkeypatch):
    # Two ordinary cards like 002594 on Dec 9, not an independent pair.
    ctx, _ = ready_account
    conn = ctx.connection
    publish_sample(conn, SAMPLES[2])
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(conn) and not replies[-1].is_error
    calls, = conn.execute('SELECT calls FROM capital_decision_tasks').fetchone()
    material = json.loads(json.loads(calls)[0]['messages'][1]['content'])
    near, = material['candidates']
    assert near['code'] == '601899' and not near['ready']
    assert near['confirmation'] == '缺独立二检' and len(near['thresholds']) == 2
    assert near['check_path'] == '需逐股确认'
    assert not {'opening', 'period_cards', 'card'} & near.keys()
    assert material['snapshot']['candidate_closes'].keys() == {'601899'}
    assert 'research_questions' not in material
    assert not conn.execute("SELECT 1 FROM runs WHERE intent='capital_followup'").fetchone()

    # Failed tasks retain their original calls on retry. Only the final attempt supplied the frozen advice.
    rec = capital_recommendations.get(conn, 1)
    assert rec['snapshot']['candidate_evidence'] == [dict(
        code='601899', name='紫金矿业', ready=False,
        thresholds=near['thresholds'], stance_actions=near['stance_actions'],
        confirmation='缺独立二检', trial='not_ready', blocker_code=None,
    )]
    assert not {'card', 'opening', 'period_cards'} & rec['snapshot']['candidate_evidence'][0].keys()
    db_path = conn.execute('PRAGMA database_list').fetchone()[2]
    before_samples, before_missing = capital_scoring.opportunity_samples(db_path)
    assert not before_missing and len(before_samples) == 1
    assert before_samples[0]['code'] == '601899.SH' and before_samples[0]['reason'] == '缺独立二检'
    # Prepending stale/reordered call messages, wiping calls, or removing the task row cannot alter replay.
    conn.execute('UPDATE capital_decision_tasks SET calls=?', (json.dumps([{'messages': []}, *json.loads(calls)]),))
    assert capital_scoring.opportunity_samples(db_path) == (before_samples, [])
    conn.execute("UPDATE capital_decision_tasks SET calls='[]'")
    assert capital_scoring.opportunity_samples(db_path) == (before_samples, [])
    conn.execute('DELETE FROM capital_decision_tasks')
    assert capital_scoring.opportunity_samples(db_path) == (before_samples, [])


def test_failed_retry_and_empty_candidate_evidence_isolation(ready_account, monkeypatch):
    ctx, _ = ready_account
    conn = ctx.connection
    db_path = conn.execute('PRAGMA database_list').fetchone()[2]
    orig_fetch = market.fetch_monitor_price_quotes
    price_override: dict[str, float] = {}
    quote_day_now = CLOSE.date().isoformat()

    def dynamic_prices(codes, industry_cache, quote_day=None):
        quotes, industries = orig_fetch(codes, industry_cache, quote_day)
        for c, q in list(quotes.items()):
            px = price_override.get(c, q.price)
            quotes[c] = replace(q, price=px, quote_date=quote_day_now)
        return quotes, industries

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', dynamic_prices)
    monkeypatch.setattr(
        market.CloseHistory,
        'trading_days',
        lambda self, start, end: {d for d in (CLOSE.date(), MONDAY.date()) if start <= d <= end},
    )

    # Attempt 1 sees 601899 as a near-miss watch candidate, but fails before freezing.
    publish_sample(conn, SAMPLES[2])
    task_info = invoke(ctx, 'capital_decision_request', {})['data']
    scripted(monkeypatch, [buy(10000)])
    assert capital_decide.tick(conn)
    assert conn.execute('SELECT status FROM capital_decision_tasks WHERE id=?', (task_info['task_id'],)).fetchone()[0] == 'failed'
    stale_calls, = conn.execute('SELECT calls FROM capital_decision_tasks WHERE id=?', (task_info['task_id'],)).fetchone()
    assert len(json.loads(stale_calls)) == 1

    # Before retry, 601899 rises well past the 10% watch band -> retry sees 0 visible candidates and freezes [].
    price_override['601899'] = 200.0
    assert invoke(ctx, 'capital_decision_request', {})['data']['task_id'] == task_info['task_id']
    replies = scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(conn) and not replies[0].is_error
    frozen = capital_recommendations.get(conn, 1)
    assert frozen['snapshot']['candidate_evidence'] == []
    # New format empty list means zero visible candidates at decision time (NOT missing), ignoring attempt 1's calls!
    assert capital_scoring.opportunity_samples(db_path) == ([], [])

    # When 002946 is confirmed ready and actually bought on another close, executed buy is excluded from opportunities.
    quote_day_now = MONDAY.date().isoformat()
    monkeypatch.setattr(db, 'now', lambda: MONDAY.isoformat())
    publish_sample(conn, SAMPLES[1])
    publish_sample(conn, SAMPLES[3], request=BlindSecondCheckRun())
    price_override['002946'] = 16.0
    invoke(ctx, 'capital_decision_request', {})
    buy_milk = dict(decision='change', holdings={}, changes=[dict(
        legs=[dict(side='buy', code='002946', shares=100)],
        funding_source='账户现金', destination='买入新乳业', reason_vs_keep='独立二检且价格达门槛',
        invalidating_evidence='毛利率下滑', valid_until='2026-12-10')])
    replies = scripted(monkeypatch, [buy_milk])
    assert capital_decide.tick(conn) and not replies[0].is_error
    bought_rec = capital_recommendations.get(conn, 2)
    assert bought_rec['snapshot']['candidate_evidence'] == [dict(
        code='002946', name='新乳业', ready=True,
        thresholds=[SAMPLES[3]['body']['stance_calc']['price'], SAMPLES[1]['body']['valuation_calc']['v2']['support_below']],
        stance_actions=[SAMPLES[3]['body']['stance_calc']['action'], SAMPLES[1]['body']['stance_calc']['action']],
        confirmation='已独立二检',
        trial='executable', blocker_code=None,
    )]
    assert capital_scoring.opportunity_samples(db_path) == ([], [])


def test_only_latest_period_blind_cards_qualify_and_all_thresholds_bind(ready_account, monkeypatch):
    ctx, _ = ready_account
    conn = ctx.connection
    zijin, milk, zijin_repeat, milk_repeat = SAMPLES[:4]
    publish_sample(conn, milk)
    publish_sample(conn, milk_repeat, request=UserQuestionRun(holdings_context=True))

    def candidate(code):
        snapshot, _, material = capital_material.prepare(conn)
        item = next(c for c in material['candidates'] if c['code'] == code)
        assert (code in snapshot.ready_codes) == item['ready']
        return item

    z_prices = [r['body']['valuation_calc']['v2']['support_below'] for r in (zijin_repeat, zijin)]
    m_price = milk['body']['valuation_calc']['v2']['support_below']
    confirmed = candidate('601899')
    assert confirmed['thresholds'] == z_prices and confirmed['ready']
    first = candidate('002946')
    assert first['thresholds'] == [m_price] and not first['ready']
    publish_sample(conn, milk_repeat, request=BlindSecondCheckRun())
    second = candidate('002946')
    assert second['thresholds'] == [milk_repeat['body']['stance_calc']['price'], m_price]
    assert not second['ready']  # The captured 16.90 close is between the two thresholds.

    invalid = buy(100)
    leg, = invalid['changes'][0]['legs']
    leg.update(code='002946')
    alternative = KEEP | dict(alternatives=[dict(legs=[leg], verdict='门槛分歧')])
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [invalid, alternative, buy(100)])
    assert capital_decide.tick(conn)
    for reply, path in zip(replies[:2], ('changes', 'alternatives'), strict=True):
        assert reply.is_error and f'{path}[0].legs[0].code' in reply.structured_content['error']
        assert 'ready=true' in reply.structured_content['error']
    assert not replies[-1].is_error
    record = capital_recommendations.get(conn, replies[-1].structured_content['recommendation_id'])
    refs = record['snapshot']['evidence_refs']['candidate_report_ids']
    blind_ids = [row[0] for row in conn.execute(
        f"SELECT r.id FROM reports r JOIN runs u ON u.id=r.run_id WHERE {research_queries.BLIND_FORMAL_REPORT}")]
    assert sorted(refs) == sorted(blind_ids)

    # Minimal variants of the same captured report isolate the veto and a new reporting period.
    publish_sample(conn, zijin | {'body': zijin['body'] | {'stance_calc': {'action': '回避'}}})
    publish_sample(conn, SAMPLES[4])
    assert not candidate('601899')['ready']
    # A same-period report without a stance (pre-contract shape) neither counts as a run nor blocks readiness.
    publish_sample(conn, zijin | {'period': '2026-12-31', 'body': zijin['body'] | {'stance_calc': None}})
    publish_sample(conn, zijin | {'period': '2026-12-31'})
    current = candidate('601899')
    assert not current['ready'] and current['thresholds'] == z_prices[-1:]
    publish_sample(conn, zijin_repeat | {'period': '2026-12-31'}, request=BlindSecondCheckRun())
    assert candidate('601899')['ready']
    # A priced first card cannot substitute for missing pricing on another run in the same period.
    publish_sample(conn, zijin | {'period': '2026-12-31', 'body': zijin['body'] | {'valuation_calc': None}})
    assert not candidate('601899')['ready']


@pytest.mark.parametrize('variant, confirmed', [
    ('ordinary', False), ('contract25', False), ('unknown_contract', False), ('boolean_contract', False),
    ('admitted_successor', True), ('overlap', False), ('tie', False),
    ('with_prior', False), ('with_parent', False), ('holdings_request', False),
    ('no_material_snapshot', True), ('later_ordinary', False),
])
def test_zijin_confirmation_is_shared_by_library_and_capital(ready_account, variant, confirmed):
    """Exercise constructed independence evidence, not the historical Zijin runs' provenance."""
    (ctx, _) = ready_account
    conn = ctx.connection
    code = '601899'
    close = SAMPLES[0]['body']['valuation_calc']['close']
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)",
                 (db.now(), json.dumps({'closes': {code: {'last_close': close, 'last_close_date': CLOSE.date().isoformat()}}})))

    def check(confirmed):
        expected_status = '已独立二检' if confirmed else '缺独立二检'
        library = candidates.library(conn)
        assert not library['gaps'], library['gaps']
        row, = (x for x in library['visible'] if x['code'] == code)
        snapshot, _, material = capital_material.prepare(conn)
        item, = (x for x in material['candidates'] if x['code'] == code)
        assert row['pair'] == item['period_cards']
        assert row['ready'] is item['ready'] is confirmed
        assert (code in snapshot.ready_codes) is confirmed
        assert row['confirmation'] == item['confirmation'] == expected_status
        assert len(item['thresholds']) == 2 and min(item['thresholds']) >= close
        # Event discovery and company profile both read the same ready_set confirmation.
        latest_card = research_queries.card_or_none(conn, code)
        assert latest_card is not None
        period_ev = ready_set.period_evidence(conn, latest_card, CLOSE.date())
        assert period_ev.status == expected_status
        assert period_ev.needs_check(close) is (not confirmed)
        assert period_ev.cards == row['pair']
        stock_reports = reading.stock_reports(conn, code)
        head = next(r for r in stock_reports if r['input_mode'] == 'blind' and not r['replay_of'] and not r['feedback_text'])
        head_record = reading.report(conn, head['id'])
        head_card = reading.card(head, report_body.load_report_body(head_record['body']), None) | {
            'coverage': head['coverage'], 'created_at': head['created_at'],
        }
        change = reading.decision_change(conn, head, head_card, None)
        if head['intent'] == 'blind_second_check':
            assert (change is not None) is confirmed
            if confirmed:
                assert change['independent'] is True and change['id'] == row['pair'][1]['report_id']
        else:
            assert change is None
        return row['pair']

    second, first = check(True)
    assert 'material_sha256' not in second and 'material_sha256' not in first
    assert second['contract'] == 26
    run = second['run_id']
    if variant == 'ordinary':
        db.update_run(conn, run, intent='user_question')
    elif variant == 'boolean_contract':
        conn.execute("UPDATE runs SET identity=json_set(identity, '$.contract', json('true')) WHERE id=?", (run,))
    elif variant in ('contract25', 'unknown_contract', 'admitted_successor'):
        version = {'contract25': 25, 'unknown_contract': None, 'admitted_successor': contract.JUDGMENT_CONTRACT + 1}[variant]
        conn.execute("UPDATE runs SET identity=json_set(identity, '$.contract', ?) WHERE id=?",
                     (version, run))
    elif variant in ('overlap', 'tie'):
        finish = datetime.fromisoformat(SAMPLES[0]['finished_at'])
        db.update_run(conn, run, created_at=(finish - timedelta(seconds=variant == 'overlap')).isoformat())
    elif variant == 'with_prior':
        conn.execute("UPDATE reports SET body=json_set(body, '$.prior', json(?)) WHERE run_id=?",
                     (json.dumps({'report_id': first['report_id'], 'period': SAMPLES[0]['period']}), run))
    elif variant == 'with_parent':
        conn.execute("UPDATE reports SET body=json_set(body, '$.parent_report_id', ?) WHERE run_id=?",
                     (first['report_id'], run))
    elif variant == 'holdings_request':
        conn.execute("UPDATE runs SET request=json_set(request, '$.holdings_snapshot', json(?)) WHERE id=?",
                     (json.dumps({'status': 'unheld'}), run))
    elif variant == 'no_material_snapshot':
        for run_id in (first['run_id'], run):
            conn.execute(
                "UPDATE runs SET material=NULL, identity=json_remove(identity, '$.material_sha256') WHERE id=?",
                (run_id,),
            )
            conn.execute("UPDATE reports SET body=json_remove(body, '$.material_sha256') WHERE run_id=?", (run_id,))
    else:
        assert variant == 'later_ordinary'
        later = publish_sample(conn, SAMPLES[2])
    pair = check(confirmed)
    if variant == 'later_ordinary':
        assert [card['run_id'] for card in pair] == [later, run]


def test_material_event_missed_by_older_card_blocks_pair_until_rechecks_cover_it(ready_account, monkeypatch):
    from a_share_research import companies

    (ctx, _) = ready_account
    conn = ctx.connection
    code = '601899'
    close = SAMPLES[0]['body']['valuation_calc']['close']
    conn.execute("INSERT INTO scans(status,requested_at,summary) VALUES ('done',?,?)",
                 (db.now(), json.dumps({'closes': {code: {'last_close': close, 'last_close_date': CLOSE.date().isoformat()}}})))
    monkeypatch.setattr(companies, 'stock_list', lambda: {code: {'code': code, 'zwjc': SAMPLES[0]['name']}})

    def cite_event(report_id: int, key: str, url: str, title: str, announced: str) -> None:
        body = json.loads(conn.execute('SELECT body FROM reports WHERE id=?', (report_id,)).fetchone()[0])
        sources = dict(body.get('sources') or {})
        sources[key] = {'document': {'code': f'{code}.SH', 'title': title, 'announced': announced, 'url': url}, 'pages': [1]}
        risks = list(body.get('risks') or [])
        risks.append({'text': f'已核查{title}披露影响。', 'cites': [{'source': key, 'page': 1, 'quote': title}]})
        body['sources'] = sources
        body['risks'] = risks
        conn.execute('UPDATE reports SET body=? WHERE id=?', (json.dumps(body, ensure_ascii=False), report_id))

    def check_state() -> tuple[str, bool, list[dict]]:
        library = candidates.library(conn)
        row, = (x for x in library['visible'] if x['code'] == code)
        snapshot, _, material = capital_material.prepare(conn)
        item, = (x for x in material['candidates'] if x['code'] == code)
        assert row['confirmation'] == item['confirmation']
        assert row['ready'] is item['ready'] is (code in snapshot.ready_codes)
        return row['confirmation'], row['ready'], row['pair']

    confirmation, ready, (second, first) = check_state()
    assert (confirmation, ready) == ('已独立二检', True)

    # Align timestamps so R1 finished on Saturday 11-07 (with Friday market_date 11-04) and R2 ran on 11-19.
    db.update_run(conn, first['run_id'], created_at='2026-11-07T14:00:00+08:00', finished_at='2026-11-07T14:30:00+08:00')
    db.update_run(conn, second['run_id'], created_at='2026-11-19T10:00:00+08:00', finished_at='2026-11-19T10:25:00+08:00')
    conn.execute("UPDATE reports SET created_at='2026-11-07T14:30:00+08:00' WHERE id=?", (first['report_id'],))
    conn.execute("UPDATE reports SET created_at='2026-11-19T10:25:00+08:00' WHERE id=?", (second['report_id'],))

    scan_id = conn.execute(
        "INSERT INTO scans(status, requested_at, started_at, finished_at) VALUES ('done', ?, ?, ?)",
        (CLOSE.isoformat(), CLOSE.isoformat(), CLOSE.isoformat()),
    ).lastrowid

    # Regression 1: Weekend forecast (announced > Friday market_date) already cited in R1 and R2 is NOT invalidated.
    weekend_url = 'https://static.cninfo.com.cn/finalpage/2026-11-07/weekend-forecast.PDF'
    cite_event(first['report_id'], 'S1', weekend_url, '2026年全年业绩预告', '2026-11-07')
    cite_event(second['report_id'], 'S1', weekend_url, '2026年全年业绩预告', '2026-11-07')
    conn.execute(
        "INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action) "
        "VALUES (?, ?, 'doc-weekend', '2026年全年业绩预告', '2026-11-07', ?, 'forecast', 2, '2026-11-07T20:00:00+08:00', 'covered')",
        (scan_id, f'{code}.SH', weekend_url),
    )
    assert check_state()[:2] == ('已独立二检', True)

    # Regression 2: severity=1 or kind='periodic' events not cited in R1 do NOT invalidate older first card.
    conn.execute(
        "INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action) "
        "VALUES (?, ?, 'doc-sev1', '股东减持计划提示', '2026-11-10', 'https://static.cninfo.com.cn/sev1.PDF', "
        "'major_risk', 1, '2026-11-10T20:00:00+08:00', 'covered')",
        (scan_id, f'{code}.SH'),
    )
    conn.execute(
        "INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action) "
        "VALUES (?, ?, 'doc-periodic', '2026年第三季度报告全文', '2026-10-25', 'https://static.cninfo.com.cn/q3.PDF', "
        "'periodic', 2, '2026-10-25T20:00:00+08:00', 'skipped')",
        (scan_id, f'{code}.SH'),
    )
    assert check_state()[:2] == ('已独立二检', True)

    # Material mid-quarter event (severity=3 major_risk / severity=2 forecast) cited by R2 ('covered') but missed by R1.
    risk_url = 'https://static.cninfo.com.cn/finalpage/2026-11-18/major-risk-601899.PDF'
    cite_event(second['report_id'], 'S2', risk_url, '关于收到监管问询函的公告', '2026-11-18')
    conn.execute(
        "INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action) "
        "VALUES (?, ?, 'doc-risk-1118', '关于收到监管问询函的公告', '2026-11-18', ?, 'major_risk', 3, '2026-11-19T20:30:00+08:00', 'covered')",
        (scan_id, f'{code}.SH', risk_url),
    )
    assert service.company_card(conn, code)['status'] == '有效'
    assert check_state()[:2] == ('首卡未覆盖重大披露', False)

    events = [('S1', weekend_url, '2026年全年业绩预告', '2026-11-07'),
              ('S2', risk_url, '关于收到监管问询函的公告', '2026-11-18')]

    def independent_recheck(label: str, day: str) -> int:
        # Owner explicitly queues an independent blind recheck (question="") that reads every event so far.
        receipt = service.request_research(conn, 'owner-recheck', f'recheck-{code}-{label}', code, independent=True)
        run = receipt['run_id']
        assert tuple(conn.execute('SELECT intent, request FROM runs WHERE id=?', (run,)).fetchone()) == ('blind_second_check', '{}')
        data = dict(market_date=day, capture=label, extra={'context': []})
        db.update_run(conn, run, status='done', created_at=f'{day}T11:00:00+08:00',
                      finished_at=f'{day}T11:25:00+08:00', identity='{"contract":26}')
        sha = db.save_material(conn, run, dict(version=1, data=data, sha256=material_hash(data)))
        insert_captured_report(conn, run, code, SAMPLES[2]['name'], SAMPLES[2]['period'], True, SAMPLES[2]['verdict'],
                       SAMPLES[2]['body'] | dict(material_sha256=sha))
        report = conn.execute('SELECT id FROM reports WHERE run_id=?', (run,)).fetchone()[0]
        conn.execute('UPDATE reports SET created_at=? WHERE id=?', (f'{day}T11:25:00+08:00', report))
        for key, url, title, announced in events:
            cite_event(report, key, url, title, announced)
        return report

    # Event between the cards: R2 already read it, so one recheck pairs with R2 and restores readiness.
    r3_report = independent_recheck('r3', '2026-11-20')
    final_confirmation, final_ready, pair = check_state()
    assert (final_confirmation, final_ready) == ('已独立二检', True)
    assert [card['report_id'] for card in pair] == [r3_report, second['report_id']]

    # Constructed variant: an event announced after both R2 and R3 first leaves the card pending review.
    late_url = 'https://static.cninfo.com.cn/finalpage/2026-11-21/late-risk-601899.PDF'
    conn.execute(
        "INSERT INTO scan_events(scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action) "
        "VALUES (?, ?, 'doc-risk-1121', '关于收到立案告知书的公告', '2026-11-21', ?, 'major_risk', 3, '2026-11-21T20:30:00+08:00', 'covered')",
        (scan_id, f'{code}.SH', late_url),
    )
    assert service.company_card(conn, code)['status'] == '待复核'
    events.append(('S3', late_url, '关于收到立案告知书的公告', '2026-11-21'))
    # The first recheck settles the card, but pairs with R3, which predates the event.
    r4_report = independent_recheck('r4', '2026-11-23')
    assert service.company_card(conn, code)['status'] == '有效'
    assert check_state()[:2] == ('首卡未覆盖重大披露', False)
    # A second recheck pairs with R4, which read the event.
    r5_report = independent_recheck('r5', '2026-11-24')
    final_confirmation, final_ready, pair = check_state()
    assert (final_confirmation, final_ready) == ('已独立二检', True)
    assert [card['report_id'] for card in pair] == [r5_report, r4_report]


def test_frozen_wait_price_and_v2_hurdle_distance_boundaries():
    card = SAMPLES[3]['body']
    wait = card['stance_calc']['price']
    # Use the other actual run's hurdle to distinguish the two price sources across expiry.
    variant = card | {'valuation_calc': SAMPLES[1]['body']['valuation_calc']}
    expiry = date.fromisoformat(card['stance_calc']['valid_until'])
    assert stance.card_threshold(variant, expiry) == wait
    assert stance.card_threshold(variant, expiry + timedelta(days=1)) == stance.hurdle_price(variant)
    assert stance.card_threshold(variant | {'valuation_calc': None}, expiry + timedelta(days=1)) is None
    for band in (Decimal(0), ready_set.RERUN_DISTANCE, stance.REFRESH_DISTANCE):
        edge = Decimal(str(wait)) * (1 + band)
        assert stance.within_distance(edge, wait, band)
        assert not stance.within_distance(edge + Decimal('0.01'), wait, band)
        assert not stance.within_distance(None, wait, band)


def test_failed_decision_requeues_only_on_request_and_keeps_calls(account, monkeypatch):
    ctx, _ = account
    conn = ctx.connection
    first = invoke(ctx, 'capital_decision_request', {})['data']
    conn.execute("""UPDATE capital_decision_tasks SET status='failed', error='服务重启',
                    calls='[{"step":"capital_decide"}]' WHERE id=?""", (first['task_id'],))
    assert not capital_decide.tick(conn)
    assert invoke(ctx, 'capital_decision_request', {})['data'] == first
    scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(conn)
    row, = conn.execute('SELECT status,calls FROM capital_decision_tasks')
    calls = json.loads(row['calls'])
    assert row['status'] == 'done' and len(calls) == 2 and calls[0] == {'step': 'capital_decide'}


def test_pending_capital_task_blocks_release_on_v32(account, monkeypatch):
    ctx, _ = account
    ctx.connection.execute("UPDATE batches SET status='failed'")
    db.check_ready(ctx.connection)
    invoke(ctx, 'capital_decision_request', {})
    with pytest.raises(RuntimeError, match='资金决定'):
        deploy.idle(ctx.database)
    scripted(monkeypatch, [KEEP])
    capital_decide.tick(ctx.connection)
    deploy.idle(ctx.database)


def test_request_before_close_reports_conflict_without_queuing(account, monkeypatch):
    ctx, _ = account
    monkeypatch.setattr(db, 'now', lambda: CLOSE.replace(hour=14).isoformat())
    with pytest.raises(ToolError, match='收盘行情') as exc:
        invoke(ctx, 'capital_decision_request', {})
    assert exc.value.code == 'conflict'
    assert not capital_decide.tick(ctx.connection)


@pytest.fixture
def pending_change(ready_account, monkeypatch):
    import pandas as pd

    ctx, _ = ready_account
    conn = ctx.connection
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [buy(100)])
    assert capital_decide.tick(conn)

    class Quotes:
        close = 11

        def query(self, api, **params):
            frames = dict(daily=[dict(ts_code='601899.SH', open=10, high=11, close=self.close),
                                 dict(ts_code='600993.SH', open=20, high=21, close=21)],
                          fund_daily=[dict(ts_code='515800.SH', open=1, high=1, close=1)],
                          stk_limit=[dict(ts_code='601899.SH', up_limit=12, down_limit=8),
                                     dict(ts_code='600993.SH', up_limit=24, down_limit=16)],
                          etf_limit=[dict(ts_code='515800.SH', up_limit=1.1, down_limit=.9)],
                          adj_factor=[dict(ts_code='601899.SH', adj_factor=1), dict(ts_code='600993.SH', adj_factor=1)],
                          fund_adj=[dict(ts_code='515800.SH', adj_factor=1)])
            if api == 'suspend_d':
                return pd.DataFrame(columns=['ts_code', 'suspend_timing'])
            return pd.DataFrame(frames[api])

    quotes = Quotes()
    monkeypatch.setattr(db, 'now', lambda: MONDAY.isoformat())
    monkeypatch.setattr(market, 'client', lambda: quotes)
    monkeypatch.setattr(market.CloseHistory, 'trading_days',
                        lambda self, start, end: {d.date() for d in (CLOSE, MONDAY) if start <= d.date() <= end})
    return ctx, quotes


def post_transfer(ctx, version, events, void_ids, cash):
    sha, = ctx.connection.execute('SELECT opening_evidence FROM account_books').fetchone()
    posted = ledger.submit(ctx.connection, ctx.principal, 'fictional-asset-book', dict(
        expected_version=version, evidence_hashes=[sha], events=events, void_event_ids=void_ids,
        snapshot=dict(positions={}, market_values={}, cash=cash, total_assets=cash)), ctx.database.parent / 'account-evidence')
    assert posted['status'] == 'posted'


def test_keep_advances_prior_change_and_missing_close_retries_only_that_score(pending_change, monkeypatch, caplog):
    ctx, quotes = pending_change
    conn = ctx.connection
    quotes.close = None
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(conn)
    assert [tuple(r) for r in conn.execute('SELECT status,recommendation_id FROM capital_decision_tasks ORDER BY id')] == [
        ('done', 1), ('done', 2)]
    last, error = conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()
    assert last == '2026-11-27' and 'close' in error and error in caplog.text
    assert conn.execute('SELECT count(*) FROM capital_simulations').fetchone()[0] == 1

    quotes.close = 11
    capital_scoring.advance_all(conn, '2026-11-30')
    def result():
        saved, error = conn.execute('SELECT result,error FROM capital_simulations').fetchone()
        assert error is None
        return json.loads(saved)
    original = result()
    assert original['first_fill'] == '2026-11-30' and original['legs'][0]['price'] == '10.010'
    leg, = original['legs']
    assert 'peers' not in leg and 'selection' not in leg
    writes = conn.total_changes
    capital_scoring.advance_all(conn, '2026-11-30')
    assert conn.total_changes == writes

    # An afternoon transfer posted after scoring belongs to that close, after the opening trades.
    post_transfer(ctx, 0, [dict(kind='deposit', cash=123, occurred_at=MONDAY.replace(hour=14))], [], 15123)
    capital_scoring.advance_all(conn, '2026-11-30')
    updated = result()
    assert updated['trades'] == original['trades']
    assert updated['mark']['difference'] == original['mark']['difference']
    for field in ('adopt_assets', 'hold_assets'):
        assert Decimal(updated['mark'][field]) == Decimal(original['mark'][field]) + 123


def assert_idle_fast_path(conn, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('空闲快路径调用了记分回放或行情')

    with monkeypatch.context() as patch:
        patch.setattr(market, 'client', unexpected)
        patch.setattr(market.CloseHistory, 'trading_days', unexpected)
        patch.setattr(capital_scoring, 'advance_all', unexpected)
        for _ in range(3):
            assert capital_decide.tick(conn) is False


def test_idle_scoring_retries_missing_close_after_cooldown(pending_change, monkeypatch):
    ctx, quotes = pending_change
    conn = ctx.connection
    clock = 1000
    monkeypatch.setattr(capital_scoring, 'monotonic', lambda: clock)
    quotes.close = None
    assert capital_decide.tick(conn) is False
    last, error = conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()
    assert last == '2026-11-27' and 'close' in error
    quotes.close = 11
    clock += 899
    assert_idle_fast_path(conn, monkeypatch)
    clock += 1
    assert capital_decide.tick(conn) is False
    assert tuple(conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()) == ('2026-11-30', None)
    clock += 900
    assert_idle_fast_path(conn, monkeypatch)
    capital_scoring.reset_cooldown()
    assert_idle_fast_path(conn, monkeypatch)


def test_failed_score_cooldown_is_per_database(pending_change, monkeypatch, tmp_path):
    ctx, quotes = pending_change
    conn = ctx.connection
    quotes.close = None
    assert capital_decide.tick(conn) is False
    assert 'close' in conn.execute('SELECT error FROM capital_simulations').fetchone()[0]
    quotes.close = 11
    with closing(db.migrate_database(tmp_path / 'copy.db')) as copy:
        conn.backup(copy)
        assert capital_decide.tick(copy) is False
        assert tuple(copy.execute('SELECT last_date,error FROM capital_simulations').fetchone()) == ('2026-11-30', None)
    with closing(db.migrate_database(ctx.database)) as reopened:
        assert_idle_fast_path(reopened, monkeypatch)
        assert 'close' in reopened.execute('SELECT error FROM capital_simulations').fetchone()[0]


def test_runner_failure_still_forces_prior_score_through_close(pending_change, monkeypatch):
    ctx, quotes = pending_change
    conn = ctx.connection
    quotes.close = None
    assert capital_decide.tick(conn) is False
    assert 'close' in conn.execute('SELECT error FROM capital_simulations').fetchone()[0]

    def fail(session):
        raise RuntimeError('模型不可用')

    quotes.close = 11
    monkeypatch.setattr(capital_decide.runner_process, 'run_capital', fail)
    task = invoke(ctx, 'capital_decision_request', {})['data']
    assert capital_decide.tick(conn) is True
    assert tuple(conn.execute('SELECT status,error FROM capital_decision_tasks WHERE id=?',
                              (task['task_id'],)).fetchone()) == ('failed', '模型不可用')
    assert tuple(conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()) == ('2026-11-30', None)


@pytest.mark.parametrize('days_after_friday', [2, 3], ids=['sunday', 'monday'])
def test_idle_scoring_cutoff_uses_yesterday_then_today(pending_change, monkeypatch, days_after_friday):
    ctx, quotes = pending_change
    conn = ctx.connection
    now = (CLOSE + timedelta(days=days_after_friday)).replace(hour=15, minute=30)
    monkeypatch.setattr(db, 'now', lambda: now.isoformat())
    ends = []

    def trading_days(self, start, end):
        ends.append(end)
        return {MONDAY.date()} if start <= MONDAY.date() <= end else set()

    monkeypatch.setattr(market.CloseHistory, 'trading_days', trading_days)
    quotes.close = None
    assert capital_decide.tick(conn) is False
    yesterday = now.date() - timedelta(days=1)
    assert ends == [yesterday]
    assert tuple(conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()) == ('2026-11-27', None)
    now = now.replace(hour=16, minute=34, second=59)
    assert_idle_fast_path(conn, monkeypatch)

    quotes.close = 11
    now = now.replace(minute=35, second=0)
    assert capital_decide.tick(conn) is False
    assert ends == [yesterday, now.date()]
    expected = '2026-11-30' if now.date() == MONDAY.date() else '2026-11-27'
    assert tuple(conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()) == (expected, None)
    assert_idle_fast_path(conn, monkeypatch)


@pytest.mark.parametrize('restart', [False, True], ids=['in-cooldown', 'cold-start'])
def test_idle_scoring_replays_backdated_and_voided_transfer(pending_change, monkeypatch, restart):
    ctx, _ = pending_change
    conn = ctx.connection

    def score():
        if restart:
            capital_scoring.reset_cooldown()
        assert capital_decide.tick(conn) is False
        state, error = conn.execute('SELECT state,error FROM capital_simulations').fetchone()
        assert error is None
        return json.loads(state)

    original = score()
    assert original['result']['mark']['date'] == '2026-11-30'
    post_transfer(ctx, 0, [dict(kind='deposit', cash=123, occurred_at=MONDAY.replace(hour=14))], [], 15123)
    event_id, = conn.execute('SELECT id FROM account_journal').fetchone()
    updated = score()
    assert updated['transfer_ids'] == [event_id]
    for field in ('adopt_assets', 'hold_assets'):
        assert Decimal(updated['result']['mark'][field]) == Decimal(original['result']['mark'][field]) + 123
    assert_idle_fast_path(conn, monkeypatch)
    post_transfer(ctx, 1, [], [event_id], 15000)
    assert score() == original


def test_scoring_failure_preserves_decision_and_idle_return(account, monkeypatch, caplog):
    ctx, _ = account
    conn = ctx.connection
    attempts = []

    def fail(conn, *, close_day=None, force=False):
        attempts.append((close_day, force))
        raise RuntimeError('记分失败')

    monkeypatch.setattr(capital_scoring, 'tick', fail)
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(conn) is True
    assert capital_decide.tick(conn) is False
    assert attempts == [('2026-11-27', True), (None, False)]
    assert tuple(conn.execute('SELECT status,error FROM capital_decision_tasks').fetchone()) == ('done', None)
    assert caplog.text.count('Capital scoring tick failed') == 2


def test_drawdown_halt_blocks_high_return_buy_and_allows_keep_without_forced_sell(tmp_path, bind_account, monkeypatch):
    from a_share_research.account.reconciliation import Event, Snapshot as BookSnapshot

    real_report = SAMPLES[0]

    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        api_keys.authenticate(conn, api_keys.create(conn, 'fictional owner', role='owner'))
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fictional assistant'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional opening')
        ledger.initialize(conn, assistant, 'fictional-asset-book', Opening(positions={}, cash=120000),
                          datetime.fromisoformat('2026-11-26T09:00:00+08:00'), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fictional-asset-book', [], directory, [sha])
        bind_account(conn, 'fictional-asset-book')
        batch = ledger.Batch(
            expected_version=0,
            events=[Event(kind='buy', code='600990', shares=4500, price=26, fees=30, occurred_at='2026-11-26T10:00:00+08:00')],
            evidence_hashes=[sha],
            snapshot=BookSnapshot(positions={'600990': 4500}, market_values={'600990': 117000}, cash=2970, total_assets=119970),
        )
        assert ledger.submit(conn, assistant, 'fictional-asset-book', batch, directory)['status'] == 'posted'
        params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                                   drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
        initialize_open_baselines(conn, assistant, 'fictional-asset-book', sha)
        run = db.create_run(conn, '600990', status='done')
        insert_captured_report(conn, run, '600990', '持仓样本', real_report['period'], True, real_report['verdict'], real_report['body'])
        publish_confirmed_zijin(conn)
        pool = groups([dict(code='601899.SH', name='候选')], q5=['601899.SH'], small=[], sq3=[])
        conn.execute("INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
                     (CLOSE.isoformat(), json.dumps(pool)))
        monkeypatch.setattr(db, 'now', lambda: CLOSE.isoformat())
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date(2026, 11, 26), CLOSE.date()})
        monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {date(2026, 11, 26): Decimal('26')})
        quotes = {'600990': PriceQuote(22.6, '2026-11-27', '15:00:00', 'fixture'),
                  '601899': PriceQuote(real_report['body']['valuation_calc']['close'], '2026-11-27', '15:00:00', 'fixture')}
        industries = MarketDataResult({'601899': '铜'}, 'ok', 'tushare.stock_basic', CLOSE.isoformat())
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None: ({code: quotes[code] for code in codes}, industries))

        ctx = Context(conn, tmp_path / 'app.db', assistant)
        invoke(ctx, 'capital_decision_request', {})
        bad_buy = dict(
            decision='change',
            holdings={'600990': dict(reason='换仓至更高预期收益标的')},
            changes=[dict(
                legs=[dict(side='sell', code='600990', shares=1000),
                      dict(side='buy', code='601899', shares=1000)],
                funding_source='卖出600990回款', destination='买入601899',
                reason_vs_keep='候选预期回报高', invalidating_evidence='下季订单同比转负', valid_until='2026-12-07',
            )],
        )
        keep = dict(
            decision='keep',
            holdings={'600990': dict(reason='回撤已达停买线，持仓超限不强迫卖出')},
            changes=[],
            keep_reason='资金池回落已触发停买线禁止新增买入；现有持仓继续观察，不因仓位超限强迫卖出',
        )
        replies = scripted(monkeypatch, [bad_buy, keep])
        assert capital_decide.tick(conn)
        assert replies[0].is_error
        assert any(leg['reason_code'] == 'drawdown_halt' for leg in replies[0].structured_content['legs'])
        assert not replies[1].is_error

        calls, = conn.execute('SELECT calls FROM capital_decision_tasks').fetchone()
        material = json.loads(json.loads(calls)[0]['messages'][1]['content'])
        assert material['policy_constraints']['drawdown_halted'] is True
        assert material['comparisons']['buy_policy_status']['reason_code'] == 'drawdown_halt'
        assert material['comparisons']['cash_buys'] == [] and material['comparisons']['sell_then_buy'] == []
        cand = next(c for c in material['candidates'] if c['code'] == '601899')
        assert cand['card']['expected_return'] > 0.1

        record = capital_recommendations.get(conn, replies[1].structured_content['recommendation_id'])
        assert record['proposal']['decision'] == 'keep'
        assert record['ruling']['legs'] == []
        assert '600990' in record['ruling']['reductions']
        projected = overview.capital_recommendation(conn, record['snapshot']['account_scope'])
        assert '停买线' in projected['recommendation']['policy_notice']


def test_normal_rotation_freezes_executable_with_three_way_comparison(tmp_path, bind_account, monkeypatch):
    from a_share_research.account.reconciliation import Event, Snapshot as BookSnapshot

    real_report = SAMPLES[0]

    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        api_keys.authenticate(conn, api_keys.create(conn, 'fictional owner', role='owner'))
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fictional assistant'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional opening')
        ledger.initialize(conn, assistant, 'fictional-asset-book', Opening(positions={}, cash=120000),
                          datetime.fromisoformat('2026-11-26T09:00:00+08:00'), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fictional-asset-book', [], directory, [sha])
        bind_account(conn, 'fictional-asset-book')
        batch = ledger.Batch(
            expected_version=0,
            events=[Event(kind='buy', code='600990', shares=500, price=26, fees=5, occurred_at='2026-11-26T10:00:00+08:00')],
            evidence_hashes=[sha],
            snapshot=BookSnapshot(positions={'600990': 500}, market_values={'600990': 15000}, cash=106995, total_assets=121995),
        )
        assert ledger.submit(conn, assistant, 'fictional-asset-book', batch, directory)['status'] == 'posted'
        params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                                   drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
        initialize_open_baselines(conn, assistant, 'fictional-asset-book', sha)
        run = db.create_run(conn, '600990', status='done')
        insert_captured_report(conn, run, '600990', '持仓样本', real_report['period'], True, real_report['verdict'], real_report['body'])
        publish_confirmed_zijin(conn)
        pool = groups([dict(code='601899.SH', name='候选')], q5=['601899.SH'], small=[], sq3=[])
        conn.execute("INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
                     (CLOSE.isoformat(), json.dumps(pool)))
        monkeypatch.setattr(db, 'now', lambda: CLOSE.isoformat())
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date(2026, 11, 26), CLOSE.date()})
        monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {date(2026, 11, 26): Decimal('26')})
        quotes = {'600990': PriceQuote(30, '2026-11-27', '15:00:00', 'fixture'),
                  '601899': PriceQuote(real_report['body']['valuation_calc']['close'], '2026-11-27', '15:00:00', 'fixture')}
        industries = MarketDataResult({'601899': '铜'}, 'ok', 'tushare.stock_basic', CLOSE.isoformat())
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None: ({code: quotes[code] for code in codes}, industries))

        ctx = Context(conn, tmp_path / 'app.db', assistant)
        invoke(ctx, 'capital_decision_request', {})
        proposal = dict(
            decision='change',
            holdings={'600990': dict(reason='换仓至更高预期收益标的')},
            changes=[dict(
                legs=[dict(side='sell', code='600990', shares=500),
                      dict(side='buy', code='601899', shares=1000)],
                funding_source='卖出600990回款', destination='买入601899',
                reason_vs_keep='扣费后同期限预期收益高于不动与仅卖留现',
                invalidating_evidence='下季订单同比转负', valid_until='2026-12-07',
            )],
            alternatives=[dict(legs=[dict(side='sell', code='600990', shares=500)], verdict='留现预期低于换仓')],
        )
        replies = scripted(monkeypatch, [proposal])
        assert capital_decide.tick(conn)
        assert not replies[0].is_error

        calls, = conn.execute('SELECT calls FROM capital_decision_tasks').fetchone()
        material = json.loads(json.loads(calls)[0]['messages'][1]['content'])
        assert material['policy_constraints']['drawdown_halted'] is False
        assert material['comparisons']['sell_then_buy']

        record = capital_recommendations.get(conn, replies[0].structured_content['recommendation_id'])
        assert [leg['status'] for leg in record['ruling']['legs']] == ['executable', 'executable']
        assert 'risk_advisories' not in record['ruling']
        comp = record['ruling']['comparison']
        assert comp['proposed']['kind'] == 'sell_then_buy' and comp['proposed']['comparable']
        assert comp['sell_to_cash']['kind'] == 'sell_to_cash' and comp['sell_to_cash']['comparable']
        assert comp['buy_vs_sell_to_cash_yuan'] is not None
        # The host recomputes the alternative the author named; it matches the same-legs sell_to_cash plan.
        alt, = record['ruling']['alternatives']
        assert alt.keys() == {'legs', 'comparison'} and alt['legs'][0]['status'] == 'executable'
        assert alt['comparison']['proposed'] | dict(horizon_years=None) == comp['sell_to_cash'] | dict(horizon_years=None)


def test_material_comparisons_caps_selected_targets_and_prioritizes_support_or_wait_price():
    from a_share_research.capital_recommendations import PricedHolding, Snapshot

    snapshot = Snapshot(
        as_of=CLOSE,
        account_scope='fixture',
        cash=Decimal('100000'),
        total_assets=Decimal('200000'),
        holdings={
            '600990': PricedHolding(shares=1000, sellable_shares=1000, stop_loss_20=Decimal('8.5'),
                                    framework='A通用', close=Decimal('10')),
        },
        candidate_closes={f'60010{i}': Decimal('10') for i in range(10)},
        pool_high_water=Decimal('200000'),
        pool_drawdown=Decimal('0'),
        identity='fixture',
        activation_id=1,
        evidence_refs={},
    )
    params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                               drawdown_halt_amount=15000, slippage_bps=10)
    # 5 high-return cards and 5 cards with opportunity reasons:
    # 600108/600109 have fresh stance only (lower priority), while 600105/600106/600107 are in support/wait price.
    candidates = [
        dict(
            code=f'60010{i}', name=f'候选{i}',
            opening=dict(framework='A通用'),
            card=dict(card_status='有效', expected_return=0.25 - i * 0.01, conservative_return=0.10, horizon_years=2.0),
        )
        for i in range(5)
    ] + [
        dict(
            code='600108', name='仅立场地', opening=dict(framework='A通用'),
            reason='研究立场为现在分批（报告 7 日内）',
            card=dict(card_status='有效', expected_return=0.09, conservative_return=0.04, horizon_years=2.0,
                      stance_action='现在分批', stance_price=None, stance_valid_until=None),
        ),
        dict(
            code='600109', name='仅立场二', opening=dict(framework='A通用'),
            reason='研究立场为现在分批（报告 7 日内）',
            card=dict(card_status='有效', expected_return=0.08, conservative_return=0.04, horizon_years=2.0,
                      stance_action='现在分批', stance_price=None, stance_valid_until=None),
        ),
        dict(
            code='600105', name='支持区一', opening=dict(framework='A通用'),
            reason='按情景概率加权的期望年化 12.00%，处于测算支持区（≥10%）',
            card=dict(card_status='有效', expected_return=0.12, conservative_return=0.05, horizon_years=2.0,
                      hurdle_price=10.5),
        ),
        dict(
            code='600106', name='等待价一', opening=dict(framework='A通用'),
            reason='收盘价 10 已不高于研究立场的等待价 10.20（有效至 2026-12-07）',
            card=dict(card_status='有效', expected_return=0.07, conservative_return=0.03, horizon_years=2.0,
                      stance_action='等价格', stance_price=10.2, stance_valid_until='2026-12-07'),
        ),
        dict(
            code='600107', name='支持区二', opening=dict(framework='A通用'),
            reason='按情景概率加权的期望年化 11.00%，处于测算支持区（≥10%）',
            card=dict(card_status='有效', expected_return=0.11, conservative_return=0.05, horizon_years=2.0,
                      hurdle_price=10.2),
        ),
    ]
    for candidate in candidates:
        candidate['ready'] = True
    comp = capital_material._material_comparisons(snapshot, params, {}, candidates)
    buy_codes = {item['code'] for item in comp['cash_buys']} | {item['code'] for item in comp['blocked_buys']}
    assert len(buy_codes) == 8
    assert {'600100', '600101', '600102', '600103', '600104'} <= buy_codes
    assert {'600105', '600106', '600107'} <= buy_codes
    assert buy_codes.isdisjoint({'600108', '600109'})


def test_evaluate_legs_read_only_validation_cap_and_forced_freeze_on_last_attempt(tmp_path, bind_account, monkeypatch):
    from a_share_research.account.reconciliation import Event, Snapshot as BookSnapshot

    real_report = SAMPLES[0]

    with closing(db.migrate_database(tmp_path / 'app.db')) as conn:
        api_keys.authenticate(conn, api_keys.create(conn, 'fictional owner', role='owner'))
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fictional assistant'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional opening')
        ledger.initialize(conn, assistant, 'fictional-asset-book', Opening(positions={}, cash=120000),
                          datetime.fromisoformat('2026-11-26T09:00:00+08:00'), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fictional-asset-book', [], directory, [sha])
        bind_account(conn, 'fictional-asset-book')
        batch = ledger.Batch(
            expected_version=0,
            events=[Event(kind='buy', code='600990', shares=500, price=26, fees=5, occurred_at='2026-11-26T10:00:00+08:00')],
            evidence_hashes=[sha],
            snapshot=BookSnapshot(positions={'600990': 500}, market_values={'600990': 15000}, cash=106995, total_assets=121995),
        )
        assert ledger.submit(conn, assistant, 'fictional-asset-book', batch, directory)['status'] == 'posted'
        params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                                   drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
        initialize_open_baselines(conn, assistant, 'fictional-asset-book', sha)
        for code in ('600990', '600992'):
            run = db.create_run(conn, code, status='done')
            insert_captured_report(conn, run, code, '样本' + code, real_report['period'], True, real_report['verdict'], real_report['body'])
        publish_confirmed_zijin(conn)
        publish_sample(conn, SAMPLES[1])
        pool = groups([dict(code='601899.SH', name='候选'), dict(code='600992.SH', name='无行业')], q5=['601899.SH'], small=[], sq3=[])
        conn.execute("INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
                     (CLOSE.isoformat(), json.dumps(pool)))
        monkeypatch.setattr(db, 'now', lambda: CLOSE.isoformat())
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date(2026, 11, 26), CLOSE.date()})
        monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {date(2026, 11, 26): Decimal('26')})
        quotes = {'600990': PriceQuote(30, '2026-11-27', '15:00:00', 'fixture'),
                  '601899': PriceQuote(real_report['body']['valuation_calc']['close'], '2026-11-27', '15:00:00', 'fixture'),
                  '600992': PriceQuote(12, '2026-11-27', '15:00:00', 'fixture')}
        quotes['002946'] = PriceQuote(SAMPLES[1]['body']['valuation_calc']['close'], CLOSE.date().isoformat(), '15:00:00', 'captured report close')
        industries = MarketDataResult({'601899': '铜', '002946': '食品'}, 'ok', 'tushare.stock_basic', CLOSE.isoformat())
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None: ({code: quotes[code] for code in codes}, industries))

        ctx = Context(conn, tmp_path / 'app.db', assistant)
        invoke(ctx, 'capital_decision_request', {})

        async def exercise(session):
            async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
                group.start_soon(session.serve, *server_io)
                async with ClientSession(*client_io) as client:
                    await client.initialize()
                    task = json.loads((await client.read_resource('capital://task/context')).contents[0].text)
                    assert task['max_attempts'] == 4
                    call_payload = dict(step='capital_decide', messages=[], tools=[], response={},
                                        error_kind=None, identity={}, usage=None, seconds=0, stop_reason='toolUse')

                    assert (await client.call_tool('record_call', call_payload)).structured_content == {'attempt': 1}
                    # 1. Partial trim + opening buy evaluation succeeds without incrementing attempt or finishing session.
                    partial = await client.call_tool('evaluate_legs', {'legs': [
                        {'side': 'sell', 'code': '600990', 'shares': 200},
                        {'side': 'buy', 'code': '601899', 'shares': 300},
                    ]})
                    assert not partial.is_error and not session.finished and session.attempt == 1
                    assert [leg['status'] for leg in partial.structured_content['legs']] == ['executable', 'executable']
                    assert partial.structured_content['comparison']['proposed']['kind'] == 'sell_then_buy'

                    # 2. Infeasible legs still produce a ruling receipt (not is_error) with rejection details.
                    too_big = await client.call_tool('evaluate_legs', {'legs': [
                        {'side': 'buy', 'code': '601899', 'shares': 90000},
                    ]})
                    assert not too_big.is_error and too_big.structured_content['legs'][0]['reason_code'] == 'insufficient_cash'

                    # 3. Invalid inputs return structured error receipts without incrementing attempt.
                    for bad_args, snippet in [
                        ({'legs': []}, 'legs'),
                        ({'legs': [{'side': 'buy', 'code': '600999', 'shares': 100}]}, '候选或持仓代码'),
                        ({'legs': [{'side': 'buy', 'code': '601899', 'shares': 100, 'framework': None}]}, 'legs.0.framework'),
                        ({'legs': [{'side': 'buy', 'code': '601899', 'shares': 100, 'framework': 'A'}]}, 'legs.0.framework'),
                        ({'legs': [{'side': 'buy', 'code': '002946', 'shares': 100}]}, 'ready=true'),
                        ({'legs': [{'side': 'buy', 'code': '600992', 'shares': 100}]}, '行业未确认'),
                        ({'legs': [{'side': 'hold', 'code': '600990', 'shares': 100}]}, 'legs.0.side'),
                        ({'legs': [{'side': 'sell', 'code': '600990', 'shares': -100}]}, 'legs.0.shares'),
                    ]:
                        err = await client.call_tool('evaluate_legs', bad_args)
                        assert err.is_error and snippet in err.structured_content['error']
                    assert session.attempt == 1

                    # 4. Per-session cap allows up to 12 evaluations and returns actionable error on 13th.
                    for _ in range(capital_decide.MAX_EVALUATIONS - 10):
                        ok = await client.call_tool('evaluate_legs', {'legs': [{'side': 'sell', 'code': '600990', 'shares': 100}]})
                        assert not ok.is_error
                    capped = await client.call_tool('evaluate_legs', {'legs': [{'side': 'sell', 'code': '600990', 'shares': 100}]})
                    assert capped.is_error and 'submit_proposal' in capped.structured_content['error']
                    assert session.attempt == 1

                    # 5. Infeasible submit_proposal is rejected on attempts 1..3 and force-frozen on attempt 4.
                    infeasible = dict(
                        decision='change',
                        holdings={'600990': dict(reason='试算超额买入')},
                        changes=[dict(
                            legs=[dict(side='buy', code='601899', shares=90000)],
                            funding_source='账户现金', destination='601899',
                            reason_vs_keep='对比', invalidating_evidence='订单下降', valid_until='2026-12-07',
                        )],
                    )
                    for n in (1, 2, 3):
                        if n > 1:
                            assert (await client.call_tool('record_call', call_payload)).structured_content == {'attempt': n}
                        rejected = await client.call_tool('submit_proposal', infeasible)
                        assert rejected.is_error and rejected.structured_content['legs'][0]['reason_code'] == 'insufficient_cash'
                        assert not session.finished
                    assert (await client.call_tool('record_call', call_payload)).structured_content == {'attempt': 4}
                    # On the final attempt, evaluate_legs is blocked and instructs immediate submit_proposal.
                    last_eval = await client.call_tool('evaluate_legs', {'legs': [{'side': 'sell', 'code': '600990', 'shares': 100}]})
                    assert last_eval.is_error and '最后一次模型调用' in last_eval.structured_content['error']
                    frozen = await client.call_tool('submit_proposal', infeasible)
                    assert not frozen.is_error and frozen.structured_content['status'] == 'frozen' and session.finished
                await client_io[1].aclose()

        monkeypatch.setattr(capital_decide.runner_process, 'run_capital', lambda session: anyio.run(exercise, session))
        assert capital_decide.tick(conn)
        rec_id = conn.execute('SELECT id FROM capital_recommendations WHERE account_scope=? ORDER BY id DESC LIMIT 1',
                              ('real',)).fetchone()[0]
        rec = capital_recommendations.get(conn, rec_id)
        assert rec['ruling']['legs'][0]['status'] == 'rejected'

        # Validation parity: validate_proposal and _evaluate_legs enforce identical code & framework rules.
        out_of_universe = dict(
            decision='change',
            holdings={'600990': dict(reason='对比')},
            changes=[dict(legs=[dict(side='buy', code='600999', shares=100, framework='A')],
                          funding_source='现金', destination='600999', reason_vs_keep='对比',
                          invalidating_evidence='无', valid_until='2026-12-07')],
        )
        with pytest.raises(capital_recommendations.ProposalError, match='候选或持仓代码'):
            capital_recommendations.validate_legs(
                capital_recommendations.Proposal.model_validate(out_of_universe).changes[0].legs,
                held={'600990'}, candidate_codes={'601899', '600992'}, ready_codes={'601899'}, addable_codes=set(), frameworks={'601899': 'C资源', '600992': None},
            )

    # Calling evaluate_legs before record_call (attempt == 0) raises ValueError.
    with closing(db.migrate_database(tmp_path / 'lifecycle.db')) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner', role='owner'))
        session = capital_decide.CapitalSession(
            conn, dict(id=1, request_id='r', scope='real', close_day='2026-11-27', ledger_version=None, created_by=owner.key_id),
            None, {},
            dict(candidates=[], holding_names={}, holding_cards={}, snapshot=dict(candidate_closes={})),
            active_profile=capital_decide.model_profile.load_active(),
        )
        with pytest.raises(ValueError, match='尚未冻结的模型调用'):
            session._evaluate_legs({'legs': [{'side': 'sell', 'code': '600990', 'shares': 100}]})


@pytest.mark.parametrize("delay_minutes", [0, 20])
def test_same_day_rerun_after_ledger_posting_appends_and_scores_latest(ready_account, monkeypatch, delay_minutes):
    from a_share_research.account.reconciliation import Event, Snapshot as BookSnapshot

    ctx, owner = ready_account
    conn = ctx.connection
    first = invoke(ctx, 'capital_decision_request', {})['data']
    scripted(monkeypatch, [buy(100)])
    assert capital_decide.tick(conn)
    assert invoke(ctx, 'capital_decision_request', {})['data'] == first | dict(status='done', recommendation_id=1)

    # A book revision without a new posting cannot start a second decision.
    conn.execute("UPDATE account_books SET version=1")
    assert invoke(ctx, 'capital_decision_request', {})['data']['task_id'] == first['task_id']
    conn.execute("UPDATE account_books SET version=0")

    # Post a trade on the same close day after recommendation #1 was frozen.
    sha, = conn.execute('SELECT opening_evidence FROM account_books').fetchone()
    monkeypatch.setattr(db, 'now', lambda: (CLOSE + timedelta(minutes=delay_minutes)).isoformat())
    posted = ledger.submit(
        conn, ctx.principal, 'fictional-asset-book',
        dict(
            expected_version=0,
            evidence_hashes=[sha],
            events=[Event(kind='buy', code='600991', shares=100, price=Decimal('10'), fees=Decimal('5'),
                          occurred_at=CLOSE.replace(hour=14).isoformat())],
            snapshot=BookSnapshot(positions={'600991': 100}, market_values={'600991': Decimal('1000')},
                                  cash=Decimal('13995'), total_assets=Decimal('14995')),
        ),
        ctx.database.parent / 'account-evidence',
    )
    assert posted['status'] == 'posted'
    initialize_open_baselines(conn, ctx.principal, 'fictional-asset-book', sha)
    view_before = overview.capital_recommendation(conn, 'real')
    assert view_before['recommendation']['trade_notice'] == '快照后已入账 1 笔成交，本建议未计入，可按最新账本重算'

    rerun = invoke(ctx, 'capital_decision_request', {})['data']
    assert rerun['task_id'] > first['task_id'] and rerun['status'] == 'queued'
    assert invoke(ctx, 'capital_decision_request', {})['data'] == rerun
    task_row = conn.execute(
        'SELECT request_id, scope, close_day, ledger_version FROM capital_decision_tasks WHERE id=?',
        (rerun['task_id'],),
    ).fetchone()
    assert task_row['request_id'] == capital_recommendations.task_key('real', '2026-11-27', version=1)
    assert (task_row['scope'], task_row['close_day'], task_row['ledger_version']) == ('real', '2026-11-27', 1)
    assert overview.capital_recommendation(conn, 'real')['task'] == dict(
        close_day='2026-11-27', status='queued', error=None)

    # Failure preserves calls and retries in-place, then appends recommendation #2 keeping #1 intact.
    conn.execute("UPDATE capital_decision_tasks SET status='failed', error='临时失败', calls='[{\"step\":\"capital_decide\"}]' WHERE id=?",
                 (rerun['task_id'],))
    assert invoke(ctx, 'capital_decision_request', {})['data'] == rerun
    second_proposal = KEEP | dict(
        holdings={'600991': dict(reason='等待下期回款验证')},
        keep_reason='新成交入账后重新核对，保持现有持仓与现金',
    )
    replies = scripted(monkeypatch, [second_proposal])
    assert capital_decide.tick(conn) and not replies[0].is_error
    assert conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == 2
    old_rec = capital_recommendations.get(conn, 1)
    new_rec = capital_recommendations.get(conn, 2)
    assert old_rec['proposal']['decision'] == 'change'
    assert new_rec['proposal'] == second_proposal | dict(holdings={
        '600991': dict(action='keep', proposed_action='keep', reason='等待下期回款验证')})
    assert new_rec['snapshot']['posted_batch_id'] == posted['receipt_id']
    assert overview.capital_recommendation(conn, 'real')['recommendation']['trade_notice'] is None
    assert new_rec['request_id'] == task_row['request_id']
    assert (old_rec['account_scope'], old_rec['close_day'], old_rec['ledger_version']) == ('real', '2026-11-27', None)
    assert (new_rec['account_scope'], new_rec['close_day'], new_rec['ledger_version']) == ('real', '2026-11-27', 1)
    assert new_rec['snapshot']['cash'] == '13995' and new_rec['snapshot']['holdings']['600991']['sellable_shares'] == 100
    calls = json.loads(conn.execute('SELECT calls FROM capital_decision_tasks WHERE id=?', (rerun['task_id'],)).fetchone()[0])
    assert len(calls) == 2 and calls[0] == {'step': 'capital_decide'}

    view_after = overview.capital_recommendation(conn, 'real')
    assert view_after['task'] is None
    assert view_after['recommendation']['id'] == 2
    assert view_after['recommendation']['trade_notice'] is None
    # Superseded recommendation #1 is excluded from further scoring advancement and capital_scores.
    assert overview.capital_scores(conn, 'real')['rows'] == []
    assert [tuple(r) for r in conn.execute("SELECT recommendation_id, last_date FROM capital_simulations")] == [(1, '2026-11-27')]
    capital_scoring.tick(conn, close_day='2026-11-30', force=True)
    assert [tuple(r) for r in conn.execute("SELECT recommendation_id, last_date FROM capital_simulations")] == [(1, '2026-11-27')]
    assert overview.capital_scores(conn, 'real')['rows'] == []


def test_web_capital_decision_rerun_route_csrf_and_before_close(ready_account, web_module, monkeypatch):
    from bs4 import BeautifulSoup
    from fastapi.testclient import TestClient

    ctx, _ = ready_account
    api_keys.enable_web_proxy(ctx.connection)
    with TestClient(web_module.app, base_url=web_module.settings.base_url) as client:
        assert client.post('/auth/dev', headers={'Origin': web_module.settings.base_url}, follow_redirects=False).status_code == 303
        home = client.get('/')
        assert home.status_code == 200
        csrf = BeautifulSoup(home.text, 'html.parser').find('input', {'name': 'csrf'})['value']

        origin = {'Origin': web_module.settings.base_url}
        bad_csrf = client.post('/capital/decision', headers=origin, data={'csrf': 'invalid'}, follow_redirects=False)
        assert bad_csrf.status_code == 403

        ok = client.post('/capital/decision', headers=origin, data={'csrf': csrf}, follow_redirects=False)
        assert ok.status_code == 303 and ok.headers['location'] == '/'
        assert ctx.connection.execute("SELECT status FROM capital_decision_tasks").fetchone()[0] == 'queued'

        # Before 15:00 on a trading day without a prior completed day triggers 409 error page.
        monkeypatch.setattr(db, 'now', lambda: CLOSE.replace(hour=14).isoformat())
        early = client.post('/capital/decision', headers=origin, data={'csrf': csrf}, follow_redirects=False)
        assert early.status_code == 409 and '无法重新生成资金决定' in early.text


def test_evaluate_legs_includes_vs_previous_zero_on_identical_prior_plan_and_prompt_omits_manual_diffing(ready_account, web_module, monkeypatch):
    ctx, _ = ready_account
    conn = ctx.connection
    orig_fetch = market.fetch_monitor_price_quotes
    quote_day_now = CLOSE.date().isoformat()

    def dynamic_prices(codes, industry_cache, quote_day=None):
        quotes, industries = orig_fetch(codes, industry_cache, quote_day)
        for c, q in list(quotes.items()):
            quotes[c] = replace(q, quote_date=quote_day_now)
        return quotes, industries

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', dynamic_prices)
    monkeypatch.setattr(market.CloseHistory, 'trading_days',
                        lambda self, start, end: {d for d in (CLOSE.date(), MONDAY.date()) if start <= d <= end})

    # Day 1 (CLOSE = 2026-11-27): execute buy(100) for 601899.
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [buy(100)])
    assert capital_decide.tick(conn) and not replies[0].is_error

    # Day 2 (MONDAY = 2026-11-30): same book -> evaluate_legs on identical legs gets vs_previous == 0.0,
    # and frozen ruling['comparison']['vs_previous'] records the same comparison for auditability (and renders on home).
    quote_day_now = MONDAY.date().isoformat()
    monkeypatch.setattr(db, 'now', lambda: MONDAY.isoformat())
    invoke(ctx, 'capital_decision_request', {})

    async def exercise(session):
        async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
            group.start_soon(session.serve, *server_io)
            async with ClientSession(*client_io) as client:
                await client.initialize()
                context_payload = json.loads((await client.read_resource('capital://task/context')).contents[0].text)
                system_prompt = context_payload['system_prompt']
                assert 'ledger_status' in system_prompt and 'today_reevaluation' in system_prompt
                assert '所有者尚未执行' not in system_prompt and '净股数' not in system_prompt
                assert session.material['previous_change']['ledger_status'] == 'no_postings'
                assert session.material['previous_change']['today_reevaluation']['feasible'] is True

                call_payload = dict(step='capital_decide', messages=[], tools=[], response={},
                                    error_kind=None, identity={}, usage=None, seconds=0, stop_reason='toolUse')
                await client.call_tool('record_call', call_payload)

                # All legs rejected on evaluate_legs -> comparable=False and adjudication_status='rejected' (never fake keep diff!).
                all_rejected = await client.call_tool('evaluate_legs', {'legs': [
                    {'side': 'buy', 'code': '601899', 'shares': 10000},
                ]})
                assert not all_rejected.is_error
                vp_rej = all_rejected.structured_content['comparison']['vs_previous']
                assert vp_rej['comparable'] is False
                assert vp_rej['adjudication_status'] == 'rejected'
                assert vp_rej['previous_recommendation_id'] == 1
                assert vp_rej['expected_net_diff_yuan'] is None

                # Adjusted legs -> adjudication_status='adjusted' with executable_adjudicated basis.
                adjusted = await client.call_tool('evaluate_legs', {'legs': [
                    {'side': 'buy', 'code': '601899', 'shares': 100},
                    {'side': 'buy', 'code': '601899', 'shares': 10000},
                ]})
                assert not adjusted.is_error
                vp_adj = adjusted.structured_content['comparison']['vs_previous']
                assert vp_adj['adjudication_status'] == 'adjusted'
                assert vp_adj['comparison_basis'] == 'executable_adjudicated'
                assert any('未通过裁决' in note for note in vp_adj['notes'])

                eval_res = await client.call_tool('evaluate_legs', {'legs': [
                    {'side': 'buy', 'code': '601899', 'shares': 100},
                ]})
                assert not eval_res.is_error
                vp = eval_res.structured_content['comparison']['vs_previous']
                assert vp['comparable'] is True
                assert vp['adjudication_status'] == 'executable'
                assert vp['previous_recommendation_id'] == 1
                assert vp['expected_net_diff_yuan'] == 0.0
                assert vp['conservative_net_diff_yuan'] == 0.0
                assert vp['known_cost_diff_yuan'] == 0.0
                assert vp['drift_3pp_yuan'] == 0.0

                frozen = await client.call_tool('submit_proposal', buy(100))
                assert not frozen.is_error and session.finished
            await client_io[1].aclose()

    assert not hasattr(capital_material, 'prior_plan_context')
    monkeypatch.setattr(capital_decide.runner_process, 'run_capital', lambda session: anyio.run(exercise, session))
    assert capital_decide.tick(conn)
    latest_rec = capital_recommendations.get(conn, 2)
    frozen_vp = latest_rec['ruling']['comparison']['vs_previous']
    assert frozen_vp['comparable'] is True
    assert frozen_vp['previous_recommendation_id'] == 1
    assert frozen_vp['adjudication_status'] == 'executable'
    assert frozen_vp['expected_net_diff_yuan'] == 0.0
    ov = overview.capital_recommendation(conn, 'real')['recommendation']
    assert ov['comparison']['vs_previous'] == frozen_vp

    from fastapi.testclient import TestClient
    api_keys.enable_web_proxy(conn)
    with TestClient(web_module.app, base_url=web_module.settings.base_url) as client:
        assert client.post('/auth/dev', headers={'Origin': web_module.settings.base_url}, follow_redirects=False).status_code == 303
        home_html = client.get('/').text
    assert '相对上次变动建议（#1 ·' in home_html and '2026-11-27' in home_html

    # Day 3 (2026-12-01): submitting 'keep' when previous_change exists also freezes comparison.vs_previous (without origin).
    tuesday = MONDAY + timedelta(days=1)
    quote_day_now = tuesday.date().isoformat()
    monkeypatch.setattr(db, 'now', lambda: tuesday.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days',
                        lambda self, start, end: {d for d in (CLOSE.date(), MONDAY.date(), tuesday.date()) if start <= d <= end})
    invoke(ctx, 'capital_decision_request', {})
    keep_replies = scripted(monkeypatch, [KEEP])
    assert capital_decide.tick(conn) and not keep_replies[0].is_error
    keep_rec = capital_recommendations.get(conn, 3)
    assert 'origin' not in keep_rec['ruling']
    assert keep_rec['ruling']['comparison']['vs_previous']['adjudication_status'] == 'keep'
    assert keep_rec['ruling']['comparison']['vs_previous']['previous_recommendation_id'] == 2


def test_opportunity_replay_uses_frozen_joint_blockers_and_never_guesses_old_confirmations():
    # 002594, 2026-12-09 (#9). Today's independent check must not rewrite yesterday's blockers.
    item = dict(code="002594", thresholds=[70.4085178139415, 70.33506513782018], ready=False,
                confirmation="缺独立二检", period_cards=[{"stance_action": "等价格"}] * 2)
    assert capital_scoring.opportunity_reason(item, 71.56, {}) == "价格未到＋缺独立二检"
    assert capital_scoring.opportunity_reason(item, 70, {}) == "缺独立二检"
    assert capital_scoring.opportunity_reason(item, 80, {}) is None
    del item["confirmation"]
    assert capital_scoring.opportunity_reason(item, 71.56, {}) == "价格未到＋确认未记录"
    assert capital_scoring.opportunity_reason(item, 70, {}) == "未就绪原因未记录"
    item.update(confirmation="已独立二检", stance_actions=["等价格", "回避"])
    assert capital_scoring.opportunity_reason(item, 70, {}) == "立场不支持"
    item.update(ready=True, stance_actions=["等价格", "等价格"])
    assert capital_scoring.opportunity_reason(item, 70, {}) == "无逐股试算记录"
    assert capital_scoring.opportunity_reason(item, 70, {'buy_policy_status': {'allowed': False}}) == '政策停买'
    item['opening'] = {'framework': None}
    assert capital_scoring.opportunity_reason(item, 70, {}) == '开仓框架未确认'
    item['opening']['framework'] = 'A通用'
    plans = {"blocked_buys": [dict(kind="cash_buy", code="002594", reason_code="insufficient_cash")]}
    assert capital_scoring.opportunity_reason(item, 70, plans) == "现金方案不足一手"
    plans["sell_then_buy"] = [dict(buy_code="002594")]
    assert capital_scoring.opportunity_reason(item, 70, plans) == "已就绪未选"


def test_frozen_opportunity_reason_and_corruption_rejects_call_fallback(tmp_path):
    from a_share_research import gate

    # All ready trial reasons + watch reasons match frozen structured evidence.
    watch = capital_recommendations.CandidateEvidence(
        code='002594', name='比亚迪', ready=False, thresholds=[70.40, 70.33],
        stance_actions=['等价格', '等价格'], confirmation='缺独立二检', trial='not_ready',
    )
    assert capital_scoring.frozen_opportunity_reason(watch, 71.56) == '价格未到＋缺独立二检'
    assert capital_scoring.frozen_opportunity_reason(watch, 80.0) is None
    for trial, blocker, expected in (
        ('executable', None, '已就绪未选'),
        ('policy_halted', 'drawdown_halt', '政策停买'),
        ('framework_unconfirmed', None, '开仓框架未确认'),
        ('blocked', 'insufficient_cash', '现金方案不足一手'),
        ('blocked', 'single_position_risk', '试算受限：single_position_risk'),
        ('not_evaluated', None, '无逐股试算记录'),
    ):
        ev = capital_recommendations.CandidateEvidence(
            code='601899', name='紫金矿业', ready=True, thresholds=[26.0, 26.5],
            stance_actions=['等价格', '等价格'], confirmation='已独立二检', trial=trial, blocker_code=blocker,
        )
        assert capital_scoring.frozen_opportunity_reason(ev, 24.0) == expected

    # Corrupted snapshot.candidate_evidence must raise ValueError and NEVER fall back to calls.
    db_path = tmp_path / 'opp.db'
    with db.migrate_database(db_path) as conn:
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'owner', role='owner'))
        params = scoped_parameters(max_position_risk_pct=9, max_portfolio_risk_pct=20) | dict(
            drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        active = registry.activate(conn, manifest['identity'], expected_id=0, request_id='opp-policy', reason='test')
        ev = capital_recommendations.CandidateEvidence(
            code='002594', name='比亚迪', ready=True, thresholds=[75.0, 74.5], stance_actions=['等价格', '等价格'],
            confirmation='已独立二检', trial='executable',
        )
        snap = capital_recommendations.Snapshot(
            as_of=datetime.fromisoformat('2026-12-15T15:00:00+08:00'), account_scope='real',
            cash=Decimal('10000'), total_assets=Decimal('10000'), holdings={},
            candidate_closes={'002594': Decimal('71.56')}, ready_codes=('002594',), addable_codes=(),
            pool_high_water=Decimal('10000'), pool_drawdown=Decimal('0'), identity=manifest['identity'], activation_id=active['id'],
            evidence_refs={'report_ids': [], 'monitor_evaluation_ids': []}, candidate_evidence=(ev,),
        )
        keep = dict(decision='keep', holdings={}, changes=[], keep_reason='等待')
        saved = capital_recommendations.save(conn, request_id='opp-valid', created_by=owner.key_id, snapshot=snap,
                                             proposal=keep, ruling=capital_material.rule(snap, params, []),
                                             candidate_codes=snap.candidate_closes, close_day='2026-12-15')
        # Even if a valid-looking calls JSON exists, corrupted candidate_evidence fails loudly.
        fake_calls = json.dumps([{'messages': [{}, {'content': json.dumps({
            'close_day': '2026-12-15',
            'candidates': [{'code': '002594', 'name': '比亚迪', 'ready': True, 'thresholds': [75.0, 74.5],
                            'confirmation': '已独立二检', 'stance_actions': ['等价格', '等价格']}],
            'comparisons': {'cash_buys': [{'code': '002594'}]},
        })}]}])
        conn.execute("""INSERT INTO capital_decision_tasks
            (request_id, scope, close_day, created_by, created_at, status, recommendation_id, calls)
            VALUES ('opp-valid', 'real', '2026-12-15', ?, ?, 'done', ?, ?)""",
            (owner.key_id, db.now(), saved['id'], fake_calls))

        # First verify healthy replay with calls present/absent.
        samples, missing = capital_scoring.opportunity_samples(str(db_path))
        assert missing == [] and len(samples) == 1 and samples[0]['reason'] == '已就绪未选'

        # Single-card '已独立二检' even with matching content_hash -> rejected loudly, never falls back to calls!
        conn.execute("DROP TRIGGER capital_recommendations_no_update")
        one_card_snap = dict(saved['snapshot']) | {'candidate_evidence': [dict(
            code='002594', name='比亚迪', ready=True, thresholds=[75.0], stance_actions=['等价格'],
            confirmation='已独立二检', trial='executable', blocker_code=None,
        )]}
        one_card_hash = gate.digest(dict(snapshot=one_card_snap, proposal=saved['proposal'], ruling=saved['ruling']))
        conn.execute("UPDATE capital_recommendations SET snapshot=?, content_hash=? WHERE id=?",
                     (gate.canonical(one_card_snap), one_card_hash, saved['id']))
        conn.commit()
        with pytest.raises(ValueError, match='已独立二检'):
            capital_scoring.opportunity_samples(str(db_path))

        # Now corrupt candidate_evidence in-place (preserving valid content_hash): must raise, never fall back!
        bad_snap = dict(saved['snapshot']) | {'candidate_evidence': None}
        bad_hash = gate.digest(dict(snapshot=bad_snap, proposal=saved['proposal'], ruling=saved['ruling']))
        conn.execute("UPDATE capital_recommendations SET snapshot=?, content_hash=? WHERE id=?",
                     (gate.canonical(bad_snap), bad_hash, saved['id']))
    with pytest.raises(ValueError, match='冻结候选证据无效'):
        capital_scoring.opportunity_samples(str(db_path))
