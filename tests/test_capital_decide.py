"""After-close decisions through the real queue, submission MCP, adjudicator and ledger."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import json
import sqlite3

import anyio
import pandas as pd
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from support.continuation import insert_captured_report
from a_share_research.report import BlindSecondCheckRun, UserQuestionRun
from a_share_research import (
    api_keys, candidates, capital_decide, capital_execution, capital_material, capital_recommendations, capital_scoring,
    capital_simulation, capital_snapshot, contract,
    cycle_review, db, market, model_profile, overview, reading, ready_set, report as report_body, research_queries,
    service, stance, worker,
)
from a_share_research.account import evidence, ledger, position_store
from a_share_research.account.reconciliation import Event, Opening, Snapshot as AccountSnapshot
from a_share_research.core import boards
from a_share_research.core.market_data import MarketDataResult
from a_share_research.policy import account_view, registry, service as policy_service
from a_share_research.policy.monitor_engine import DividendHistory
from support.batches import groups
from support.policy import bind_empty_ledger, initialize_open_baselines
from a_share_research.core.providers.sina_quotes import PriceQuote
from a_share_research.core.providers.tushare_financials import TushareDividendProvider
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
    db.save_material(conn, run, dict(version=1, data=data))
    insert_captured_report(conn, run, code, report['name'], report['period'], True, report['verdict'], report['body'])
    return run


def publish_confirmed_zijin(conn):
    publish_sample(conn, SAMPLES[0])
    return publish_sample(conn, SAMPLES[2], request=BlindSecondCheckRun())


def buy(shares, valid_until='2026-12-07'):
    return dict(decision='change', holdings={}, changes=[dict(
        legs=[dict(side='buy', code='601899', shares=shares)],
        funding_source='账户现金', destination='买入候选公司', reason_vs_keep='订单回款改善',
        invalidating_evidence='下季应收款增幅超过营收', valid_until=valid_until)])


@pytest.fixture(autouse=True)
def offline_evaluation(monkeypatch):
    """Payouts and halts the holdings evaluation asks for beside the quotes each account stubs."""
    monkeypatch.setattr(market, 'session_halts', lambda day: set())
    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', lambda self, code: MarketDataResult(
        pd.DataFrame(columns=['imp_ann_date', 'ex_date']), 'ok', 'tushare.dividend', db.now()))
    monkeypatch.setattr(policy_service, '_history', lambda code: DividendHistory(
        rows=[], status='ok', source='tushare.dividend', fetched_at=datetime.fromisoformat(db.now())))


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
        quote = PriceQuote(10, '2026-11-27', '15:00:00', 'fixture', suspended=False)
        # Real Tushare stock_basic label of 300750, a confirmed (F科技) industry.
        industries = MarketDataResult({code: '电气设备' for code in ('600991', '600993', '000994')}, 'ok',
                                      'tushare.stock_basic', CLOSE.isoformat())
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None, **options: ({code: quote for code in codes}, industries))
        yield Context(conn, tmp_path / 'app.db', assistant), owner


@pytest.fixture
def ready_account(account, monkeypatch):
    ctx, _ = account
    publish_confirmed_zijin(ctx.connection)
    fetch = market.fetch_monitor_price_quotes

    def prices(codes, industry_cache, quote_day=None, **options):
        quotes, industries = fetch(codes, industry_cache)
        for report in SAMPLES[:2]:
            quotes[report['code'][:6]] = PriceQuote(report['body']['valuation_calc']['close'], CLOSE.date().isoformat(),
                                                    '15:00:00', 'captured report close', suspended=False)
        return quotes, replace(industries, value=industries.value | {'601899': '铜', '002946': '食品'})

    monkeypatch.setattr(market, 'fetch_monitor_price_quotes', prices)
    return account


def limit_attempts(monkeypatch, attempts):
    active = model_profile.load_active()
    limits = active.profile.limits.model_copy(update={'capital_decision_attempts': attempts})
    frozen = active._replace(profile=active.profile.model_copy(update={'limits': limits}))
    monkeypatch.setattr(capital_decide.model_profile, 'load_active', lambda: frozen)


def ordered(session, proposal):
    """Add placeable prices to change legs written without them."""
    if not proposal.get('changes'):
        return proposal
    snapshot = session.snapshot
    closes = {code: h.close for code, h in snapshot.holdings.items()} | snapshot.candidate_closes

    def priced(leg):
        close = closes.get(leg['code'])
        if 'order' in leg or close is None:
            return leg
        step = boards.tick(leg['code'])
        order = dict(limit_price=float(close), basis='收盘价附近')
        order |= (dict(worst_price=float(close + step), review_price=float(boards.daily_limits(leg['code'], close)[0])) if leg['side'] == 'buy'
                  else dict(worst_price=float(close - step)))
        return leg | dict(order=order)

    return proposal | dict(changes=[c | dict(legs=[priced(leg) for leg in c['legs']]) for c in proposal['changes']])


def answered(session, proposal):
    """Answer the reminders a proposal leaves out; the evaluation raises some for every holding without a thesis."""
    return dict(review_responses=dict.fromkeys(session.snapshot.review_ids, '已核对。')) | proposal if session.snapshot.review_ids else proposal


def scripted(monkeypatch, proposals, *, attempts=6, answer=True):
    feedback = []
    limit_attempts(monkeypatch, attempts)

    async def compare(session):
        async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
            group.start_soon(session.serve, *server_io)
            async with ClientSession(*client_io) as client:
                await client.initialize()
                declared = {t.name: t.input_schema for t in (await client.list_tools()).tools}
                assert declared.keys() == {'research_report', 'public_data', 'disclosure_page',
                                           'evaluate_legs', 'submit_proposal', 'record_call'}
                held = sorted(session.snapshot.holdings)
                assert declared['submit_proposal'] == capital_decide.proposal_schema(held, session.snapshot.review_ids)
                assert declared['submit_proposal']['properties']['holdings']['required'] == held
                assert declared['evaluate_legs'] == capital_decide.EVALUATE_LEGS_SCHEMA
                assert '$defs' not in declared['evaluate_legs']
                assert '$ref' not in json.dumps(declared['evaluate_legs'])
                resource, = (await client.list_resources()).resources
                assert str(resource.uri) == 'fast://task/context' and resource.mime_type == 'application/json'
                task = json.loads((await client.read_resource(resource.uri)).contents[0].text)
                assert (task['task_id'], task['max_attempts']) == (session.task_id, attempts)
                # The frozen budget reaches the model as a material fact; the system prompt stays profile-free.
                assert json.loads(task['prompt'])['model_calls_limit'] == attempts
                assert task['system_prompt'] == capital_decide.render_capital_system_prompt()
                messages = [dict(role='system', content=task['system_prompt']), dict(role='user', content=task['prompt'])]
                tools = [dict(name='submit_proposal', parameters=declared['submit_proposal'])]
                for n, proposal in enumerate(proposals, 1):
                    proposal = ordered(session, answered(session, proposal) if answer else proposal)
                    call = dict(step='capital_decide', messages=messages, tools=tools, response=proposal,
                                error_kind=None, identity={'pi_version': '1.11.0'}, usage=None, seconds=0, stop_reason='toolUse')
                    audit = await client.call_tool('record_call', call)
                    assert audit.structured_content == {'attempt': n}
                    reply = await client.call_tool('submit_proposal', proposal)
                    feedback.append(reply)
                    messages.extend([dict(role='assistant', content=proposal),
                                     dict(role='toolResult', content=reply.structured_content)])
            await client_io[1].aclose()

    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', lambda session: anyio.run(compare, session))
    return feedback


def publish_gap_cards(conn, code, gaps):
    # Reattach the confirmed pair to fixture codes. The later blind card owns the public questions.
    for sample, request in [(SAMPLES[0], UserQuestionRun()), (SAMPLES[2], BlindSecondCheckRun())]:
        publish_sample(conn, sample | dict(code=code + '.SH', name='候选', period='2026-12-31',
                                          body=sample['body'] | dict(gaps=gaps)), request=request)


def test_keep_freezes_once_across_repeated_requests(account, monkeypatch):
    ctx, owner = account
    conn = ctx.connection
    publish_gap_cards(conn, '600991', CARD_GAPS)
    private = db.create_run(conn, '600991', status='done', **UserQuestionRun(holdings_context=True).db_fields())
    insert_captured_report(conn, private, '600991', '候选', '2026-12-31', True, SAMPLES[0]['verdict'],
                           SAMPLES[0]['body'] | dict(gaps=['知仓私有缺口']))
    before = conn.execute('SELECT count(*) FROM runs').fetchone()[0]
    first = invoke(ctx, 'capital_decision_request', {})['data']
    replies = scripted(monkeypatch, [KEEP])
    assert worker.run_once(ctx.connection, 'fast') and not replies[0].is_error
    monkeypatch.setattr(db, 'now', lambda: (CLOSE + timedelta(days=1)).isoformat())
    replay = invoke(replace(ctx, principal=owner), 'capital_decision_request', {})['data']
    assert replay == first | dict(status='done', recommendation_id=1)
    assert_idle_fast_path(ctx.connection, monkeypatch)
    calls_json, = conn.execute('SELECT calls FROM capital_decision_tasks').fetchone()
    first_call, = json.loads(calls_json)
    assert 'research' not in first_call['tools'][0]['parameters']['properties']
    material = json.loads(first_call['messages'][1]['content'])
    assert not {'research_questions', 'research_blocked'} & material.keys()
    assert {c['code'] for c in material['companies']} == {'600991', '600993'}
    public = next(c for c in material['companies'] if c['code'] == '600991')
    assert public['gaps'] == CARD_GAPS[:1] and '知仓私有缺口' not in calls_json
    assert 'history' not in material and material['replaces'] is None and material['previous'] is None
    record = capital_recommendations.get(ctx.connection, replay['recommendation_id'])
    assert record is not None and record['proposal'] == KEEP and record['ruling']['legs'] == []
    assert record['request_id'] == 'capital:real:2026-11-27'
    assert ctx.connection.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == 1
    assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == before


# Real gaps of production blind report #216 (603606 东方电缆, 2026 Q3), placed on the real 601899 sample.
CARD_GAPS = ['缺三季末主要客户的合同到期日、逾期账龄及期后实际到账，无法区分正常结算时差与信用质量恶化。',
             '缺应付票据逐月到期额、可提取授信和客户回款排期，无法判断集中到期时的资金余量。']


@pytest.mark.parametrize('initial,corrected,problem', [
    (buy(700), buy(100), 'insufficient_cash'),
    (buy(101), buy(100), 'rounded_to_lot'),
    (dict(buy(100), changes=[dict(buy(100)['changes'][0], legs=[dict(side='buy', code='601899', shares=100, framework='A')])]),
     buy(100), 'changes.0.legs.0.framework'),
    (KEEP | dict(research=[dict(code='600991', question='账户持有100股，订单是否续签？')]), buy(100), 'research'),
    (buy(100, valid_until='2026-11-27'), buy(100), 'valid_until'),
])
def test_submission_correction_and_final_ruling(ready_account, monkeypatch, initial, corrected, problem):
    ctx, _ = ready_account
    first = invoke(ctx, 'capital_decision_request', {})['data']
    replies = scripted(monkeypatch, [initial, corrected], attempts=4)
    assert worker.run_once(ctx.connection, 'fast')
    assert len(replies) == 2 and replies[0].is_error and not replies[-1].is_error
    feedback = replies[0].structured_content
    if 'legs' in feedback:
        assert feedback['legs'][0]['reason_code'] == problem
        assert '601899' in feedback['legs'][0]['detail']
    else:
        assert problem in feedback['error']
    final = capital_recommendations.get(ctx.connection, replies[-1].structured_content['recommendation_id'])
    assert final is not None
    change, = corrected['changes']
    leg, = final['proposal']['changes'][0]['legs']
    assert leg['order']['limit_price'] == 29.25
    bound = change['legs'][0] | dict(framework='C资源', order=leg['order'])
    assert final['proposal'] == corrected | dict(changes=[change | dict(legs=[bound])])
    assert not ctx.connection.execute("SELECT 1 FROM runs WHERE intent='capital_followup'").fetchone()
    leg, = final['ruling']['legs']
    assert leg['status'] == 'executable'
    calls, = ctx.connection.execute('SELECT calls FROM capital_decision_tasks WHERE id=?', (first['task_id'],)).fetchone()
    calls = json.loads(calls)
    # The newest call carries the whole conversation; earlier ones keep only their own answer and cost.
    assert [('messages' in call, 'tools' in call) for call in calls] == [(False, False)] * (len(calls) - 1) + [(True, True)]
    assert calls[-1]['messages'][3]['content'] == feedback and calls[0]['response']['decision'] == initial['decision']


def test_legacy_followup_remains_readable_but_cannot_be_dispatched(account):
    ctx, _ = account
    conn = ctx.connection
    run_id = publish_sample(conn, SAMPLES[0])
    db.update_run(conn, run_id, intent='capital_followup', request=json.dumps({'question': CARD_GAPS[0]}))
    assert service.run_input_mode(conn, run_id) == 'blind'
    code = SAMPLES[0]['code'][:6]
    report_id, = conn.execute('SELECT id FROM reports WHERE run_id=?', (run_id,)).fetchone()
    assert research_queries.company_card(conn, code)['report_id'] == report_id
    with pytest.raises(research_queries.RequestError, match='盲研分派'):
        research_queries.enqueue_blind_run(conn, 'retired', code=code, run_request=UserQuestionRun(question=CARD_GAPS[0]))


def test_author_may_open_any_researched_company_with_a_confirmed_industry(ready_account, monkeypatch):
    """Two agreeing cards and the buy threshold are evidence, not permission; the ruling still binds."""
    ctx, _ = ready_account
    conn = ctx.connection
    milk, milk_repeat = SAMPLES[1], SAMPLES[3]
    publish_sample(conn, milk)
    publish_sample(conn, milk_repeat, request=UserQuestionRun(holdings_context=True))
    snapshot, _, material, cards = capital_material.prepare_session(conn)
    companies = {c['code']: c for c in material['companies']}
    hurdle = milk['body']['valuation_calc']['v2']['support_below']
    # One card, never double checked: under the old gate this company could not be bought at all.
    assert companies['002946']['hurdle_price'] == hurdle and companies['002946']['framework']
    assert 'paired_report' not in companies['002946']
    confirmed = companies['601899']
    assert confirmed['paired_report']['threshold'] != confirmed['hurdle_price']
    assert confirmed['paired_report']['stance_action'] == SAMPLES[0]['body']['stance_calc']['action']
    assert confirmed['paired_report']['report_id'] in snapshot.evidence_refs['candidate_report_ids']
    assert confirmed['risks'] == [SAMPLES[2]['body']['risks'][0]['text']]
    assert 'total_assets' not in material['account'] and 'pool_high_water' not in material['account']
    assert companies.keys() == cards.keys()
    assert snapshot.candidate_closes.keys() == companies.keys() | {'515800'}

    # A continuation is not an independent second opinion.
    conn.execute("UPDATE runs SET intent='continuation' WHERE intent='blind_second_check'")
    _, _, continued, _ = capital_material.prepare_session(conn)
    latest, = (c for c in continued['companies'] if c['code'] == '601899')
    assert latest['hurdle_price'] == confirmed['hurdle_price'] and 'paired_report' not in latest

    small, oversized = buy(100), buy(90000)
    for proposal in (small, oversized):
        proposal['changes'][0]['legs'][0]['code'] = '002946'
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [oversized, small])
    assert worker.run_once(conn, 'fast')
    assert replies[0].is_error and replies[0].structured_content['legs'][0]['reason_code'] == 'insufficient_cash'
    record = capital_recommendations.get(conn, replies[1].structured_content['recommendation_id'])
    leg, = record['ruling']['legs']
    assert (leg['code'], leg['status'], leg['executed_shares']) == ('002946', 'executable', 100)
    # Only blind research reaches the decision, including through the frozen references.
    blind_ids = {row[0] for row in conn.execute(
        f"SELECT r.id FROM reports r JOIN runs u ON u.id=r.run_id WHERE {research_queries.BLIND_FORMAL_REPORT}")}
    assert set(record['snapshot']['evidence_refs']['candidate_report_ids']) <= blind_ids


def test_idle_cash_may_go_to_the_benchmark_before_any_is_held(account, monkeypatch):
    ctx, _ = account
    proposal = buy(500, '2026-12-04')
    proposal['changes'][0]['legs'][0]['code'] = '515800'
    scripted(monkeypatch, [proposal])
    service.request_capital_decision(ctx.connection, ctx.principal)
    capital_decide.run_one(ctx.connection)
    task = ctx.connection.execute('SELECT * FROM capital_decision_tasks').fetchone()
    assert (task['status'], task['error']) == ('done', None)
    leg, = capital_recommendations.get(ctx.connection, task['recommendation_id'])['ruling']['legs']
    assert (leg['code'], leg['executed_shares'], leg['status']) == ('515800', 500, 'executable')


def test_author_sees_past_clearance_reviews(ready_account):
    ctx, _ = ready_account
    conn = ctx.connection
    directory = ctx.database.parent / 'account-evidence'
    sha = evidence.store(directory, b'fictional round trip')
    for version, kind, hour, cash in ((0, 'buy', 10, '14000'), (1, 'sell', 11, '15000')):
        receipt = ledger.submit(conn, ctx.principal, 'fictional-asset-book', ledger.Batch(
            expected_version=version, evidence_hashes=[sha],
            events=[Event(kind=kind, code='601899', shares=100, price=10, broker_id=kind,
                          occurred_at=CLOSE.replace(hour=hour, minute=30))],
            snapshot=AccountSnapshot(positions={'601899': 100} if kind == 'buy' else {}, cash=cash,
                                     market_values={'601899': 1000} if kind == 'buy' else {}, total_assets=15000),
        ), directory)
        assert receipt['status'] == 'posted', receipt
    cycle = position_store.state(conn, ctx.principal, 'fictional-asset-book')['projection']['cycles'][-1]
    assert capital_material.prepare_session(conn)[2]['past_reviews'] == []
    with db.transaction(conn):
        cycle_review.save(conn, 'fictional-asset-book', cycle['cycle_id'], cycle_review.Review(
            thesis_outcome='未验证', process='当日进出', outcome='持平'), expected_version=0,
            actor_key_id=ctx.principal.key_id)
    past, = capital_material.prepare_session(conn)[2]['past_reviews']
    assert (past['code'], past['process']) == ('601899', '当日进出')


def test_author_reads_the_frozen_report_and_only_companies_in_the_material(ready_account, monkeypatch):
    ctx, _ = ready_account
    conn = ctx.connection
    snapshot, parameters, material, cards = capital_material.prepare_session(conn)
    task = dict(id=1, request_id='r', created_by=1, close_day=material['close_day'], ledger_version=0)
    session = capital_decide.CapitalSession(conn, task, snapshot, parameters, material, cards=cards,
                                            active_profile=model_profile.load_active())
    listed = next(c for c in material['companies'] if c['code'] == '601899')
    later = publish_sample(conn, SAMPLES[0])  # Published after the freeze.
    later_id, = conn.execute('SELECT id FROM reports WHERE run_id=?', (later,)).fetchone()
    paired = listed['paired_report']['report_id']
    other = session._research_report({'code': '601899', 'report_id': paired}).structured_content
    assert other['report_id'] == paired and other['valuation_calc'] == SAMPLES[0]['body']['valuation_calc']
    assert session._research_report({'code': '601899', 'report_id': later_id}).is_error
    assert session._research_report({'code': '600519', 'report_id': paired}).is_error
    assert session._research_report({'code': '600991', 'report_id': paired}).is_error
    assert session._research_report({'code': '601899', 'report_id': True}).is_error
    read = session._research_report({'code': '601899'}).structured_content
    assert read['report_id'] == listed['report_id'] and read['summary'] == SAMPLES[2]['body']['summary']
    assert read['valuation_calc'] == SAMPLES[2]['body']['valuation_calc'] and read['risks']
    for reply in (session._research_report({'code': '600519'}), session._research_report({}),
                  session.evidence.read('public_data', {'topic': 'prices', 'code': '600519'})):
        assert reply.is_error


def test_only_a_bound_final_review_can_signal_dissent(ready_account):
    ctx, _ = ready_account
    conn = ctx.connection
    code = '601899'
    latest = research_queries.company_card(conn, code)['report_id']
    last = dict(draft_seq=2, draft_sha256='2' * 64)
    review = dict(version='memo', binding=last | {'completed': True}, rounds=[
        dict(draft_seq=1, draft_sha256='1' * 64, agree=True, critique='旧稿'),
        last | dict(agree=False, critique='回款证据不足', private='内部备注')])

    def prepare():
        conn.execute("UPDATE reports SET body=json_set(body,'$.review_audit',json(?)) WHERE id=?",
                     (json.dumps(review), latest))
        snapshot, parameters, material, cards = capital_material.prepare_session(conn)
        task = dict(id=1, request_id='r', created_by=1, close_day=material['close_day'], ledger_version=0)
        session = capital_decide.CapitalSession(conn, task, snapshot, parameters, material, cards=cards,
                                                active_profile=model_profile.load_active())
        item = next(c for c in material['companies'] if c['code'] == code)
        return item, session._research_report({'code': code}).structured_content

    item, full = prepare()
    assert item['review_agree'] is False and item['critique'] == '回款证据不足'
    assert full['review'] == dict(agree=False, critique='回款证据不足') and 'review_audit' not in full
    assert item['boundary'] is not None and item['flip_distance'] is not None
    assert item['neutral_to_conservative_5pp_return'] != item['expected_return']
    review['binding']['draft_sha256'] = '3' * 64
    item, full = prepare()
    assert item.get('review_agree') is None and 'critique' not in item and full['review'] is None


def test_detail_page_replays_what_the_author_opened_and_tried(ready_account, web, owner_request, monkeypatch):
    from bs4 import BeautifulSoup
    from a_share_research import sources

    ctx, _ = ready_account
    conn = ctx.connection
    filing = sources.Document('601899.SH', '紫金矿业', '2026年三季度报告', '2026-09-30', '2026-10-20',
                              'https://example.org/q3.pdf', pages=['目录', '矿产金毛利率', '应收账款'])
    monkeypatch.setattr(sources, 'reports', lambda code, **kw: [filing])
    monkeypatch.setattr(sources, 'announcements', lambda code, **kw: ([], {}))
    leg = dict(side='buy', code='601899', shares=100)
    tight = dict(side='buy', code='515800', shares=1400,
                 order=dict(limit_price=10, review_price=9.5, worst_price=11, basis='按上限核对现金'))
    steps = [('research_report', {'code': '601899'}), ('research_report', {'code': '000001'}),
             ('public_data', {'topic': 'announcements', 'code': '601899'}),
             ('disclosure_page', {'document': 1, 'query': '毛利率'}), ('disclosure_page', {'document': 1, 'page': 3}),
             ('evaluate_legs', {'legs': [leg]}), ('evaluate_legs', {'legs': [leg | dict(shares=70000)]}),
             ('evaluate_legs', {'legs': [tight]}), ('evaluate_legs', {'legs': []})]

    def converse(session):
        handlers = {'research_report': session._research_report, 'evaluate_legs': session._evaluate_legs}
        messages = [dict(role='system', content='指令'), dict(role='user', content='材料')]
        call = dict(step='capital_decide', tools=[], response=None, error_kind=None, usage=None, seconds=1,
                    identity={'pi_version': '1.11.0', 'actual': {'model': 'sample-model'}}, stop_reason='toolUse')
        session._record(call | dict(messages=list(messages)))
        for n, (name, args) in enumerate(steps):
            reply = handlers[name](args) if name in handlers else session.evidence.read(name, args)
            messages += [dict(role='assistant', content=[dict(type='toolCall', id=str(n), name=name, arguments=args)]),
                         dict(role='toolResult', toolCallId=str(n), toolName=name, isError=reply.is_error,
                              content=[dict(type='text', text=reply.content[0].text)])]
        session._record(call | dict(messages=messages))
        assert not session._submit(KEEP).is_error
    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', converse)
    invoke(ctx, 'capital_decision_request', {})
    assert worker.run_once(conn, 'fast')
    trail = overview.capital_detail(conn, 1)['trail']
    assert (trail['model'], trail['calls']) == ('sample-model', 2)
    assert [(r['code'], r['name']) for r in trail['reports']] == [('601899', '紫金矿业')]
    document, = trail['disclosures']
    assert document['pages'] == [2, 3] and document['source_url'] == filing.url
    assert [d['topic'] for d in trail['data']] == ['announcements']
    tried, rejected, priced, invalid = trail['evaluations']
    assert tried['worst_case'] is None and priced['legs'][0]['status'] == 'executable'
    assert priced['worst_case']['problems'][0]['reason_code'] == 'insufficient_cash'
    assert tried['legs'][0]['executed_shares'] == 100 and rejected['legs'][0]['status'] == 'rejected' and invalid['error']
    assert [f['code'] for f in trail['failures']] == ['000001']

    fold = BeautifulSoup(web.capital_detail(owner_request('/capital/1'), 1).body, 'html.parser').select_one('#evidence-trail')
    assert '按最差价成交时不成立' in fold.text and '最多买 1300 股' in fold.text
    assert '研究 1 份 · 原文 1 份 · 试算 4 次' in fold.summary.text and '读了第 2、3 页' in fold.text
    assert fold.select_one(f'a[href="{filing.url}"]') and fold.select_one(f'a[href="{trail["reports"][0]["path"]}"]')
    # A decision without a recorded conversation says so instead of claiming nothing was read.
    conn.execute("UPDATE capital_decision_tasks SET calls='[]'")
    page = web.capital_detail(owner_request('/capital/1'), 1).body.decode()
    assert '缺少过程记录' in page and '没有另行查阅' not in page


@pytest.mark.parametrize('variant, confirmed', [
    ('ordinary', False), ('contract25', False), ('unknown_contract', False), ('boolean_contract', False),
    ('admitted_successor', True), ('overlap', False), ('tie', False),
    ('with_prior', False), ('with_parent', False), ('holdings_request', False),
    ('no_material_snapshot', True), ('later_ordinary', False),
])
def test_zijin_confirmation_is_shared_by_library_and_second_checks(ready_account, variant, confirmed):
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
        row, = (x for x in library['rows'] if x['code'] == code)
        assert row['ready'] is confirmed
        # Event discovery and company profile both read the same ready_set confirmation.
        latest_card = research_queries.card_or_none(conn, code)
        assert latest_card is not None
        period_ev = ready_set.period_evidence(conn, latest_card, CLOSE.date())
        assert period_ev.status == expected_status
        assert period_ev.needs_check(close) is (not confirmed)
        assert len(period_ev.cards) == 2 and min(c['threshold'] for c in period_ev.cards) >= close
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
                assert change['independent'] is True and change['id'] == period_ev.cards[1]['report_id']
        else:
            assert change is None
        return period_ev.cards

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
        row, = (x for x in library['rows'] if x['code'] == code)
        found = ready_set.period_evidence(conn, research_queries.card_or_none(conn, code), CLOSE.date())
        return found.status, row['ready'], found.cards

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
    assert research_queries.company_card(conn, code)['status'] == '有效'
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
        db.save_material(conn, run, dict(version=1, data=data))
        insert_captured_report(conn, run, code, SAMPLES[2]['name'], SAMPLES[2]['period'], True, SAMPLES[2]['verdict'],
                               SAMPLES[2]['body'])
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
    assert research_queries.company_card(conn, code)['status'] == '待复核'
    events.append(('S3', late_url, '关于收到立案告知书的公告', '2026-11-21'))
    # The first recheck settles the card, but pairs with R3, which predates the event.
    r4_report = independent_recheck('r4', '2026-11-23')
    assert research_queries.company_card(conn, code)['status'] == '有效'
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


def test_request_before_close_reports_conflict_without_queuing(account, monkeypatch):
    ctx, _ = account
    monkeypatch.setattr(db, 'now', lambda: CLOSE.replace(hour=14).isoformat())
    with pytest.raises(ToolError, match='收盘行情') as exc:
        invoke(ctx, 'capital_decision_request', {})
    assert exc.value.code == 'conflict'
    assert not worker.run_once(ctx.connection, 'fast')


@pytest.fixture
def pending_change(ready_account, monkeypatch):
    import pandas as pd

    ctx, _ = ready_account
    conn = ctx.connection
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [buy(100)])
    assert worker.run_once(conn, 'fast')

    class Quotes:
        close = 29.5
        later_open = 29

        def query(self, api, **params):
            opened = self.later_open if params['trade_date'] > '20261130' else 29
            frames = dict(daily=[dict(ts_code='601899.SH', open=opened, high=29.6, low=28.9, close=self.close),
                                 dict(ts_code='600993.SH', open=20, high=21, low=20, close=21)],
                          fund_daily=[dict(ts_code='515800.SH', open=1, high=1, low=1, close=1)],
                          stk_limit=[dict(ts_code='601899.SH', up_limit=32.18, down_limit=26.33),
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


def test_decision_evaluates_holdings_itself_and_requires_a_response_to_each_reminder(account, monkeypatch, web_module, owner_request):
    ctx, _ = account
    conn = ctx.connection
    sha, = conn.execute('SELECT opening_evidence FROM account_books').fetchone()
    batch = dict(expected_version=0, evidence_hashes=[sha],
                 events=[dict(kind='buy', code='600990', shares=100, price=12, occurred_at=CLOSE.replace(hour=14))],
                 snapshot=dict(positions={'600990': 100}, market_values={'600990': 1000}, cash=13800, total_assets=14800))
    posted = ledger.submit(conn, ctx.principal, 'fictional-asset-book', batch, ctx.database.parent / 'account-evidence')
    assert posted['status'] == 'posted'
    initialize_open_baselines(conn, ctx.principal, 'fictional-asset-book', sha)
    invoke(ctx, 'capital_decision_request', {})
    keep = KEEP | dict(holdings={'600990': dict(reason='订单尚未证伪')})
    # R1 is the stop, R2 the missing thesis.
    responses = {'R1': '维持，回款稳定且未触及第二档。', 'R2': '补录论点后再看。'}
    replies = scripted(monkeypatch, [keep, keep | dict(review_responses={'R1': '  '}),
                                     keep | dict(review_responses=responses | {'R3': '减仓'}),
                                     keep | dict(review_responses=responses)], answer=False)
    assert worker.run_once(conn, 'fast')
    assert [r.is_error for r in replies] == [True, True, True, False]
    assert 'R1' in replies[0].structured_content['error'] and 'R3' in replies[2].structured_content['error']
    call = json.loads(conn.execute('SELECT calls FROM capital_decision_tasks').fetchone()[0])[-1]
    schema = call['tools'][0]['parameters']
    assert 'review_responses' in schema['required']
    field = schema['properties']['review_responses']
    assert field['required'] == list(field['properties']) == ['R1', 'R2'] and not field['additionalProperties']
    material = json.loads(call['messages'][1]['content'])
    assert 'note' not in material['monitor'] and material['monitor']['as_of'].startswith('2026-11-27')
    saved = capital_recommendations.get(conn, replies[-1].structured_content['recommendation_id'])
    snapshot = saved['snapshot']
    assert snapshot['evidence_refs']['monitor_evaluation_ids'] == [account_view.current_monitor(conn)['id']]
    assert snapshot['holdings']['600990']['stop_loss_15'] == '10.200'
    assert snapshot['review_items'] == material['account']['review_items']
    item, thesis = snapshot['review_items']
    assert (thesis['id'], thesis['reason_code']) == ('R2', 'l3_candidate')
    assert (item['id'], item['code'], item['reason_code']) == ('R1', '600990', 'price_stop_1')
    assert item['dedup_key'] == ['600990', 'price_stop_1'] and '跌破第一档止损' in item['text']
    assert saved['proposal']['review_responses'] == responses
    read = invoke(ctx, 'capital_recommendation', {'compact': False})['data']['recommendation']
    assert read['review_items'] == [item, thesis] and read['review_responses'] == responses
    assert read['holdings'][0]['stop_loss_15'] == '10.200'
    assert json.loads(web_module.home(owner_request('/', accept='application/json')).body)['recommendation'] == read
    html = web_module.home(owner_request('/')).body.decode()
    assert item['text'] in html and responses['R1'] in html


@pytest.mark.parametrize('change,reason', [
    ('post', '账本'), ('rebind', '绑定账户'), ('reactivate', '生效政策已变化'), ('interrupt', '服务重启'),
])
def test_stale_submission_cannot_publish(account, monkeypatch, change, reason):
    ctx, _ = account
    conn = ctx.connection
    invoke(ctx, 'capital_decision_request', {})

    def submit(session):
        session._record(dict(step='capital_decide', messages=[], tools=[], response=KEEP,
                             error_kind=None, identity={'pi_version': '1.11.0'}, usage=None, seconds=0, stop_reason='toolUse'))
        if change == 'post':
            post_transfer(ctx, 0, [dict(kind='deposit', cash=123, occurred_at=CLOSE.replace(hour=14))], [], 15123)
        elif change == 'rebind':
            bind_empty_ledger(conn, ctx.principal, ctx.database.parent, account_id='other', cash='15000')
        elif change == 'reactivate':
            registry.activate(conn, session.snapshot.identity, expected_id=session.snapshot.activation_id,
                              request_id='reactivate', reason='fixture')
        else:
            capital_decide.recover(conn)
        session._submit(KEEP)
        pytest.fail('A stale submission must abort the runner')

    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', submit)
    assert worker.run_once(conn, 'fast')
    task = capital_recommendations.latest_task(conn, 'real')
    assert task['status'] == 'failed' and reason in task['error']
    assert task['recommendation_id'] is None and not conn.execute('SELECT 1 FROM capital_recommendations').fetchone()


def test_keep_advances_prior_change_and_missing_close_retries_only_that_score(pending_change, monkeypatch, caplog):
    ctx, quotes = pending_change
    conn = ctx.connection
    quotes.close = None
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [KEEP])
    assert worker.run_once(conn, 'fast')
    assert [tuple(r) for r in conn.execute('SELECT status,recommendation_id FROM capital_decision_tasks ORDER BY id')] == [
        ('done', 1), ('done', 2)]
    last, error = conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()
    assert last == '2026-11-27' and 'close' in error and error in caplog.text
    assert conn.execute('SELECT count(*) FROM capital_simulations').fetchone()[0] == 1

    quotes.close = 29.5
    capital_scoring.advance_all(conn, '2026-11-30')
    def result():
        saved, error = conn.execute('SELECT result,error FROM capital_simulations').fetchone()
        assert error is None
        return json.loads(saved)
    original = result()
    assert original['first_fill'] == '2026-11-30' and original['legs'][0]['price'] == '29.029'
    leg, = original['legs']
    assert 'peers' not in leg and 'selection' not in leg
    writes = conn.total_changes
    capital_scoring.advance_all(conn, '2026-11-30')
    assert conn.total_changes == writes


def assert_idle_fast_path(conn, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('空闲快路径调用了记分回放或行情')

    with monkeypatch.context() as patch:
        patch.setattr(market, 'client', unexpected)
        patch.setattr(market.CloseHistory, 'trading_days', unexpected)
        patch.setattr(capital_scoring, 'advance_all', unexpected)
        for _ in range(3):
            assert worker.run_once(conn, 'fast') is False


def test_idle_scoring_retries_missing_close_after_cooldown(pending_change, monkeypatch, tmp_path):
    ctx, quotes = pending_change
    conn = ctx.connection
    clock = 1000
    monkeypatch.setattr(capital_scoring, 'monotonic', lambda: clock)
    quotes.close = None
    assert worker.run_once(conn, 'fast') is False
    last, error = conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()
    assert last == '2026-11-27' and 'close' in error
    quotes.close = 29.5
    # Cooldown is scoped per database: a backup copy advances immediately while reopened original stays idle.
    with closing(db.migrate_database(tmp_path / 'copy.db')) as copy:
        conn.backup(copy)
        assert worker.run_once(copy, 'fast') is False
        assert tuple(copy.execute('SELECT last_date,error FROM capital_simulations').fetchone()) == ('2026-11-30', None)
    with closing(db.migrate_database(ctx.database)) as reopened:
        assert_idle_fast_path(reopened, monkeypatch)
        assert 'close' in reopened.execute('SELECT error FROM capital_simulations').fetchone()[0]
    clock += 899
    assert_idle_fast_path(conn, monkeypatch)
    clock += 1
    assert worker.run_once(conn, 'fast') is False
    assert tuple(conn.execute('SELECT last_date,error FROM capital_simulations').fetchone()) == ('2026-11-30', None)
    clock += 900
    assert_idle_fast_path(conn, monkeypatch)
    capital_scoring._cooldowns.clear()
    assert_idle_fast_path(conn, monkeypatch)


@pytest.fixture
def funded_account(tmp_path, bind_account, monkeypatch):
    from a_share_research.account.reconciliation import Event, Snapshot as BookSnapshot

    real_report = SAMPLES[0]

    def build(*, shares=500, price=26, fees=5, cash=106995, market_value=15000, total_assets=121995,
              price_600990=30, extra_codes=(), extra_pool=(), extra_quotes=None, extra_industries=None):
        conn = db.migrate_database(tmp_path / 'app.db')
        api_keys.authenticate(conn, api_keys.create(conn, 'fictional owner', role='owner'))
        assistant = api_keys.authenticate(conn, api_keys.create(conn, 'fictional assistant'))
        directory = tmp_path / 'account-evidence'
        sha = evidence.store(directory, b'fictional opening')
        ledger.initialize(conn, assistant, 'fictional-asset-book', Opening(positions={}, cash=120000),
                          datetime.fromisoformat('2026-11-26T09:00:00+08:00'), directory, sha, tolerance=Decimal(0))
        position_store.initialize(conn, assistant, 'fictional-asset-book', [], directory, [sha])
        bind_account(conn, 'fictional-asset-book')
        init_batch = ledger.Batch(
            expected_version=0,
            events=[Event(kind='buy', code='600990', shares=shares, price=price, fees=fees,
                          occurred_at='2026-11-26T10:00:00+08:00')],
            evidence_hashes=[sha],
            snapshot=BookSnapshot(positions={'600990': shares}, market_values={'600990': market_value},
                                  cash=cash, total_assets=total_assets),
        )
        assert ledger.submit(conn, assistant, 'fictional-asset-book', init_batch, directory)['status'] == 'posted'
        params = scoped_parameters(max_position_risk_pct=6, max_portfolio_risk_pct=18,
                                   drawdown_halt_amount=15000, slippage_bps=10)
        manifest = registry.register(conn, params)
        registry.activate(conn, manifest['identity'], expected_id=0, request_id='policy', reason='fixture')
        initialize_open_baselines(conn, assistant, 'fictional-asset-book', sha)
        for code in ('600990', *extra_codes):
            run = db.create_run(conn, code, status='done')
            insert_captured_report(conn, run, code, '持仓样本' if code == '600990' else '样本' + code,
                                   real_report['period'], True, real_report['verdict'], real_report['body'])
        publish_confirmed_zijin(conn)
        pool = groups([dict(code='601899.SH', name='候选'), *extra_pool], q5=['601899.SH'], small=[], sq3=[])
        conn.execute("INSERT INTO batches(status,created_at,as_of,rule,groups) VALUES ('frozen',?,'20261127','{}',?)",
                     (CLOSE.isoformat(), json.dumps(pool)))
        monkeypatch.setattr(db, 'now', lambda: CLOSE.isoformat())
        monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {date(2026, 11, 26), CLOSE.date()})
        monkeypatch.setattr(market.CloseHistory, 'closes', lambda self, code, start, end: {date(2026, 11, 26): Decimal('26')})
        quotes = {
            '600990': PriceQuote(price_600990, '2026-11-27', '15:00:00', 'fixture', suspended=False),
            '601899': PriceQuote(real_report['body']['valuation_calc']['close'], '2026-11-27', '15:00:00', 'fixture', suspended=False),
            **(extra_quotes or {}),
        }
        industries = MarketDataResult({'601899': '铜', **(extra_industries or {})}, 'ok', 'tushare.stock_basic', CLOSE.isoformat())
        monkeypatch.setattr(market, 'fetch_monitor_price_quotes',
                            lambda codes, industry_cache, quote_day=None, **options: ({code: quotes.get(code) for code in codes}, industries))
        return Context(conn, tmp_path / 'app.db', assistant), conn

    conns = []

    def open_account(**kwargs):
        ctx, conn = build(**kwargs)
        conns.append(conn)
        return ctx

    yield open_account
    for conn in conns:
        conn.close()


def test_no_decision_without_an_evaluation_of_the_holdings(funded_account, monkeypatch):
    ctx = funded_account(shares=4500, fees=30, cash=2970, market_value=117000, total_assets=119970, price_600990=22.6)
    conn = ctx.connection
    invoke(ctx, 'capital_decision_request', {})

    def unavailable(*args):
        raise registry.PolicyError('行情输入采集失败', 503)

    monkeypatch.setattr(policy_service, '_bounded_collect', unavailable)
    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', lambda session: pytest.fail('no paid call'))
    assert worker.run_once(conn, 'fast')
    assert tuple(conn.execute('SELECT status, error FROM capital_decision_tasks').fetchone()) == ('failed', '行情输入采集失败')


def test_drawdown_halt_blocks_high_return_buy_and_allows_keep_without_forced_sell(funded_account, monkeypatch):
    ctx = funded_account(shares=4500, fees=30, cash=2970, market_value=117000, total_assets=119970, price_600990=22.6)
    conn = ctx.connection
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
    assert worker.run_once(conn, 'fast')
    assert replies[0].is_error
    assert any(leg['reason_code'] == 'drawdown_halt' for leg in replies[0].structured_content['legs'])
    assert not replies[1].is_error

    calls, = conn.execute('SELECT calls FROM capital_decision_tasks').fetchone()
    material = json.loads(json.loads(calls)[-1]['messages'][1]['content'])
    assert material['policy_constraints']['drawdown_halted'] is True
    cand = next(c for c in material['companies'] if c['code'] == '601899')
    assert cand['expected_return'] > 0.1

    record = capital_recommendations.get(conn, replies[1].structured_content['recommendation_id'])
    assert record['proposal']['decision'] == 'keep'
    assert record['ruling']['legs'] == []
    assert '600990' in record['ruling']['reductions']
    projected = overview.capital_recommendation(conn, record['snapshot']['account_scope'])
    assert '停买线' in projected['recommendation']['policy_notice']


def test_normal_rotation_freezes_executable_with_three_way_comparison(funded_account, monkeypatch):
    ctx = funded_account()
    conn = ctx.connection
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
    assert worker.run_once(conn, 'fast')
    assert not replies[0].is_error

    calls, = conn.execute('SELECT calls FROM capital_decision_tasks').fetchone()
    material = json.loads(json.loads(calls)[-1]['messages'][1]['content'])
    assert material['policy_constraints']['drawdown_halted'] is False

    record = capital_recommendations.get(conn, replies[0].structured_content['recommendation_id'])
    assert [leg['status'] for leg in record['ruling']['legs']] == ['executable', 'executable']
    assert 'risk_advisories' not in record['ruling']
    comp = record['ruling']['comparison']
    assert 'total_assets_after' in record['ruling'] and 'total_assets_yuan' in comp['keep']
    assert all('total_assets_after' in leg for leg in record['ruling']['legs'])
    assert comp['proposed']['kind'] == 'sell_then_buy' and comp['proposed']['comparable']
    assert comp['sell_to_cash']['kind'] == 'sell_to_cash' and comp['sell_to_cash']['comparable']
    assert comp['buy_vs_sell_to_cash_yuan'] is not None
    # The host recomputes the alternative the author named; it matches the same-legs sell_to_cash plan.
    alt, = record['ruling']['alternatives']
    assert alt.keys() == {'legs', 'comparison'} and alt['legs'][0]['status'] == 'executable'
    assert alt['comparison']['proposed'] | dict(horizon_years=None) == comp['sell_to_cash'] | dict(horizon_years=None)


def test_evaluate_legs_read_only_validation_and_last_attempt_keeps_the_ruling(funded_account, monkeypatch):
    ctx = funded_account(
        extra_codes=('600992',),
        extra_pool=[dict(code='600992.SH', name='无行业')],
        extra_quotes={
            '600992': PriceQuote(12, '2026-11-27', '15:00:00', 'fixture', suspended=False),
            '002946': PriceQuote(SAMPLES[1]['body']['valuation_calc']['close'], CLOSE.date().isoformat(),
                                 '15:00:00', 'captured report close', suspended=False),
        },
        extra_industries={'002946': '食品'},
    )
    conn = ctx.connection
    publish_sample(conn, SAMPLES[1])
    invoke(ctx, 'capital_decision_request', {})
    limit_attempts(monkeypatch, 4)

    async def exercise(session):
        async with create_client_server_memory_streams() as (client_io, server_io), anyio.create_task_group() as group:
            group.start_soon(session.serve, *server_io)
            async with ClientSession(*client_io) as client:
                await client.initialize()
                task = json.loads((await client.read_resource('fast://task/context')).contents[0].text)
                assert task['max_attempts'] == 4
                call_payload = dict(step='capital_decide', messages=[], tools=[], response={},
                                    error_kind=None, identity={'pi_version': '1.11.0'}, usage=None, seconds=0, stop_reason='toolUse')

                assert (await client.call_tool('record_call', call_payload)).structured_content == {'attempt': 1}
                partial = await client.call_tool('evaluate_legs', {'legs': [
                    {'side': 'sell', 'code': '600990', 'shares': 200},
                    {'side': 'buy', 'code': '601899', 'shares': 300},
                ]})
                assert not partial.is_error and not session.finished and session.attempt == 1
                assert [leg['status'] for leg in partial.structured_content['legs']] == ['executable', 'executable']
                assert partial.structured_content['comparison']['proposed']['kind'] == 'sell_then_buy'
                assert 'total_assets' not in json.dumps(partial.structured_content)

                too_big = await client.call_tool('evaluate_legs', {'legs': [
                    {'side': 'buy', 'code': '601899', 'shares': 90000},
                ]})
                assert not too_big.is_error and too_big.structured_content['legs'][0]['reason_code'] == 'insufficient_cash'

                priced = priced_buy(100)['changes'][0]['legs'][0]
                preview = await client.call_tool('evaluate_legs', {'legs': [priced]})
                assert not preview.is_error and not preview.structured_content['worst_case']['problems']
                assert 'total_assets' not in json.dumps(preview.structured_content)
                assert not session.snapshot.order_calendars and not session.finished
                for bad_args, snippet in [
                    ({'legs': []}, 'legs'),
                    ({'legs': [priced, dict(code='600990', side='sell', shares=100)]}, '每笔'),
                    ({'legs': [priced | dict(order=priced['order'] | dict(worst_price=29))]}, 'review_price < limit_price'),
                    ({'legs': [{'side': 'buy', 'code': '600999', 'shares': 100}]}, '候选或持仓代码'),
                    ({'legs': [{'side': 'buy', 'code': '601899', 'shares': 100, 'framework': None}]}, 'legs.0.framework'),
                    ({'legs': [{'side': 'buy', 'code': '601899', 'shares': 100, 'framework': 'A'}]}, 'legs.0.framework'),
                    ({'legs': [{'side': 'buy', 'code': '600992', 'shares': 100}]}, '行业未确认'),
                    ({'legs': [{'side': 'hold', 'code': '600990', 'shares': 100}]}, 'legs.0.side'),
                    ({'legs': [{'side': 'sell', 'code': '600990', 'shares': -100}]}, 'legs.0.shares'),
                ]:
                    err = await client.call_tool('evaluate_legs', bad_args)
                    assert err.is_error and snippet in err.structured_content['error']
                assert session.attempt == 1

                infeasible = dict(
                    decision='change',
                    holdings={'600990': dict(reason='试算超额买入')},
                    changes=[dict(
                        legs=[dict(side='buy', code='601899', shares=90000)],
                        funding_source='账户现金', destination='601899',
                        reason_vs_keep='对比', invalidating_evidence='订单下降', valid_until='2026-12-07',
                    )],
                )
                infeasible = ordered(session, answered(session, infeasible))
                for n in (1, 2, 3):
                    if n > 1:
                        assert (await client.call_tool('record_call', call_payload)).structured_content == {'attempt': n}
                    rejected = await client.call_tool('submit_proposal', infeasible)
                    assert rejected.is_error and rejected.structured_content['legs'][0]['reason_code'] == 'insufficient_cash'
                    assert not session.finished
                assert (await client.call_tool('record_call', call_payload)).structured_content == {'attempt': 4}
                last_eval = await client.call_tool('evaluate_legs', {'legs': [{'side': 'sell', 'code': '600990', 'shares': 100}]})
                assert last_eval.is_error and '最后一次模型调用' in last_eval.structured_content['error']
                # The last call is held to the same ruling as the first.
                last = await client.call_tool('submit_proposal', infeasible)
                assert last.is_error and last.structured_content == rejected.structured_content and not session.finished
            await client_io[1].aclose()

    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', lambda session: anyio.run(exercise, session))
    assert worker.run_once(conn, 'fast')
    status, error = conn.execute('SELECT status, error FROM capital_decision_tasks').fetchone()
    assert status == 'failed' and '601899' in error and '可用' in error
    assert not conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0]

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
            snapshot=capital_snapshot.freeze(conn), candidate_codes={'601899', '600992'},
            frameworks={'601899': 'C资源', '600992': None},
        )


@pytest.mark.parametrize("delay_minutes", [0, 20])
def test_same_day_rerun_after_ledger_posting_appends_and_scores_latest(ready_account, monkeypatch, delay_minutes):
    from a_share_research.account.reconciliation import Event, Snapshot as BookSnapshot

    ctx, owner = ready_account
    conn = ctx.connection
    first = invoke(ctx, 'capital_decision_request', {})['data']
    scripted(monkeypatch, [buy(100)])
    assert worker.run_once(conn, 'fast')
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
    assert view_before['recommendation']['trade_notice'] == '快照后已入账 1 笔成交，本建议未计入，下次资金决定按最新账本计算'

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
    # The rerun replaces #1, so its author must see what #1 advised.
    shown = []
    respond = capital_decide.runner_process.run_fast
    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', lambda s: (shown.append(s.material['replaces']), respond(s)))
    assert worker.run_once(conn, 'fast') and not replies[0].is_error
    replaced, = shown
    assert (replaced['close_day'], replaced['decision']) == ('2026-11-27', 'change')
    assert 'execution' not in replaced and 'owner_trades' not in replaced
    assert capital_execution.replacing(conn, 'real', '2026-11-30') is None
    told = capital_execution.previous(conn, 'real', '2026-11-30')
    assert told is not None and told['recommendation_id'] == 2 and told['owner_corrections'] == []
    assert told['holdings']['600991'].keys() == {'action', 'reason'} and 'execution' not in told
    assert replaced['reasons'][0]['reason_vs_keep'] == json.loads(
        conn.execute('SELECT proposal FROM capital_recommendations WHERE id=1').fetchone()[0])['changes'][0]['reason_vs_keep']
    assert conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == 2
    old_rec = capital_recommendations.get(conn, 1)
    new_rec = capital_recommendations.get(conn, 2)
    assert old_rec['proposal']['decision'] == 'change'
    assert new_rec['proposal'] == second_proposal | dict(holdings={
        '600991': dict(action='keep', proposed_action='keep', reason='等待下期回款验证')}, review_responses={'R1': '已核对。'})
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


def priced_buy(shares, **order):
    proposal = buy(shares)
    proposal['changes'][0]['legs'][0]['order'] = dict(
        limit_price=29.25, worst_price=29.68, review_price=27.8, basis='日内波幅约 2.5%') | order
    return proposal


@pytest.mark.parametrize('order,problem', [
    (dict(worst_price=29.0), 'review_price < limit_price'),
    (dict(review_price=29.25), 'review_price < limit_price'),
    (dict(limit_price=29.255), '整数倍'),
    (dict(worst_price=32.19), '涨跌停价'),
])
def test_unplaceable_order_returns_to_the_author(ready_account, monkeypatch, order, problem):
    ctx, _ = ready_account
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [priced_buy(100, **order), priced_buy(100)])
    assert worker.run_once(ctx.connection, 'fast')
    assert replies[0].is_error and problem in replies[0].structured_content['error'] and not replies[1].is_error


@pytest.mark.parametrize('moment', ['queued', 'thinking'])
def test_revoked_requester_gets_no_decision_until_someone_asks_again(ready_account, monkeypatch, moment):
    ctx, owner = ready_account
    conn = ctx.connection
    first = invoke(ctx, 'capital_decision_request', {})['data']
    submitted = []

    def run(session):
        if moment == 'queued':
            conn.execute("UPDATE api_keys SET revoked_at=? WHERE id=?", (db.now(), ctx.principal.key_id))
        session._context()
        session.attempt = 1
        conn.execute("UPDATE api_keys SET revoked_at=? WHERE id=?", (db.now(), ctx.principal.key_id))
        submitted.append(session)
        session._submit(ordered(session, buy(100)))

    monkeypatch.setattr(capital_decide.runner_process, 'run_fast', run)
    assert worker.run_once(conn, 'fast')
    status, error = conn.execute('SELECT status, error FROM capital_decision_tasks').fetchone()
    assert status == 'failed' and '已撤销' in error and bool(submitted) == (moment == 'thinking')
    assert not conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0]
    # The retry belongs to whoever asked for it, not to the revoked grant.
    again = invoke(replace(ctx, principal=owner), 'capital_decision_request', {})['data']
    assert again['task_id'] == first['task_id'] and again['status'] == 'queued'
    scripted(monkeypatch, [buy(100)])
    assert worker.run_once(conn, 'fast')
    assert conn.execute('SELECT status FROM capital_decision_tasks').fetchone()[0] == 'done'


def test_plan_must_stay_affordable_at_its_worst_prices(account, monkeypatch):
    ctx, _ = account
    invoke(ctx, 'capital_decision_request', {})
    # 1,400 units cost 14,014 at the close but 15,400 at the top of this order; the account holds 15,000.
    dear, fair = (priced_buy(1400, limit_price=10, worst_price=worst, review_price=9.5) for worst in (11, 10.15))
    for proposal in (dear, fair):
        proposal['changes'][0]['legs'][0]['code'] = '515800'
    # Running out of model calls does not make the same plan acceptable; the failed task may be requested again.
    replies = scripted(monkeypatch, [dear], attempts=1)
    assert worker.run_once(ctx.connection, 'fast') and replies[0].is_error
    task = invoke(ctx, 'capital_decision_request', {})['data']
    assert task['status'] == 'queued' and task['recommendation_id'] is None
    replies = scripted(monkeypatch, [dear, fair])
    assert worker.run_once(ctx.connection, 'fast')
    problem, = replies[0].structured_content['worst_case']
    assert problem['reason_code'] == 'insufficient_cash' and not replies[1].is_error


def test_edge_must_outlast_the_worst_price(ready_account):
    ctx, _ = ready_account
    snapshot, parameters, _, cards = capital_material.prepare_session(ctx.connection)
    # A 2.4-year holding whose 5% edge over cash is worth more than the 3-point drift at the close only.
    card = cards['601899'] | dict(horizon_years=2.4) | {f'{k}_return': 0.05 for k in
                                                      ('expected', 'conservative', 'neutral', 'optimistic')}
    for worst, reasons in ((29.26, []), (31.0, ['edge_lost'])):
        leg = priced_buy(100, worst_price=worst)['changes'][0]['legs'][0]
        legs = [capital_recommendations.ProposedLeg(**leg, framework='C资源')]
        base = capital_material.rule(snapshot, parameters, capital_material.scenario_legs(legs), cards={'601899': card})
        result = capital_material.worst_case(snapshot, parameters, legs, base, {'601899': card})
        assert [p['reason_code'] for p in result['problems']] == reasons
    # The sleeve counts at 0%, so the same shrinking edge says nothing once the plan moves it.
    legs.append(capital_recommendations.ProposedLeg(side='buy', code='515800', shares=100))
    base = capital_material.rule(snapshot, parameters, capital_material.scenario_legs(legs), cards={'601899': card})
    assert base['comparison']['proposed']['expected_net_diff_yuan'] > base['comparison']['proposed']['drift_3pp_yuan']
    result = capital_material.worst_case(snapshot, parameters, legs, base, {'601899': card})
    assert result['expected_net_diff_yuan'] < base['comparison']['proposed']['drift_3pp_yuan'] and result['problems'] == []


def test_owner_sees_order_prices_beside_the_worst_outcome(ready_account, monkeypatch, web_module, owner_request):
    ctx, _ = ready_account
    conn = ctx.connection
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [priced_buy(100)])
    assert worker.run_once(conn, 'fast')
    record = capital_recommendations.get(conn, 1)
    worst, base = record['ruling']['worst_case'], record['ruling']
    assert worst['problems'] == [] and worst['cash_after'] < base['cash_after']
    assert worst['expected_net_diff_yuan'] < base['comparison']['proposed']['expected_net_diff_yuan']
    leg, = overview.capital_recommendation(conn, 'real')['recommendation']['changes'][0]['legs']
    assert leg['order'] == dict(limit_price=29.25, worst_price=29.68, review_price=27.8, basis='日内波幅约 2.5%')
    for html in (web_module.home(owner_request('/')).body.decode(),
                 web_module.capital_detail(owner_request('/capital/1'), 1).body.decode()):
        assert '高于 29.68 不买' in html and '跌到 27.8 或以下先停手' in html
        assert '股票和 ETF 合计仓位' in html


def test_order_expiry_is_checked_for_the_whole_plan_and_owner_corrections(ready_account, monkeypatch):
    ctx, _ = ready_account
    conn = ctx.connection
    checked = []

    def dates(self, code):
        assert not conn.in_transaction
        checked.append(code)
        rows = [('2026-11-27', '2026-12-04'), ('2026-11-26', '2026-12-02'), ('2026-11-26', '2026-12-02'),
                ('2026-11-28', '2026-12-01'), (None, '2026-11-27')] if code == '515800' else []
        return MarketDataResult(pd.DataFrame(rows, columns=['imp_ann_date', 'ex_date']), 'ok',
                                'tushare.fund_div' if code == '515800' else 'tushare.dividend', db.now())

    def mixed(end):
        plan = priced_buy(100)
        fund, = owner_correction()['proposal']['changes']
        plan['changes'].append(fund | {'valid_until': end})
        return plan

    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', dates)
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [mixed('2026-12-07'), mixed('2026-12-02'), mixed('2026-12-01')])
    assert worker.run_once(conn, 'fast')
    assert len(replies) == 3 and not replies[-1].is_error
    for rejection in replies[:2]:
        assert rejection.is_error
        problem = rejection.structured_content['error']
        assert '515800' in problem and '2026-12-02' in problem
    assert sorted(checked) == ['515800', '601899']
    original = capital_recommendations.get(conn, 1)
    calendars = original['snapshot']['order_calendars']
    assert calendars['515800'] == dict(ex_date='2026-12-02', announced='2026-11-26',
                                      fetched_at=db.now(), source='tushare.fund_div')
    assert calendars['601899']['ex_date'] is None

    correction = owner_correction()
    with pytest.raises(ToolError, match='2026-12-02'):
        invoke(ctx, 'capital_decision_correct', correction)
    assert conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == 1
    correction['proposal']['changes'][0]['valid_until'] = '2026-12-01'
    receipt = invoke(ctx, 'capital_decision_correct', correction)
    assert capital_recommendations.get(conn, 2)['snapshot']['order_calendars'] == {'515800': calendars['515800']}
    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', lambda *_: pytest.fail('replayed input'))
    assert invoke(ctx, 'capital_decision_correct', correction) == receipt
    assert capital_recommendations.get(conn, 1) == original


@pytest.mark.parametrize('failure', ['unavailable', 'undated', 'stale'])
def test_unverified_distribution_blocks_the_order_but_not_keep(ready_account, monkeypatch, failure):
    ctx, _ = ready_account
    missing = pd.DataFrame([dict(imp_ann_date=None, ex_date='2026-12-02')])
    result = {
        'unavailable': MarketDataResult(None, 'failed', 'tushare.dividend', db.now(), error_code='TIMEOUT'),
        'undated': MarketDataResult(missing, 'ok', 'tushare.dividend', db.now()),
        'stale': MarketDataResult(missing.iloc[:0], 'ok', 'tushare.dividend', (CLOSE - timedelta(days=1)).isoformat()),
    }[failure]
    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', lambda self, code: result)
    invoke(ctx, 'capital_decision_request', {})
    replies = scripted(monkeypatch, [priced_buy(100), KEEP])
    assert worker.run_once(ctx.connection, 'fast')
    assert replies[0].is_error and '601899' in replies[0].structured_content['error']
    assert not replies[1].is_error
    saved = capital_recommendations.get(ctx.connection, 1)
    assert saved['proposal'] == KEEP and 'order_calendars' not in saved['snapshot']


def owner_correction(units=200, **order):
    """Replace the stock purchase with the benchmark ETF."""
    proposal = priced_buy(units, **dict(limit_price=10, worst_price=10.1, review_price=9.5) | order)
    proposal['changes'][0]['legs'][0]['code'] = '515800'
    return dict(recommendation_id=1, reason='不该追这只个股', proposal=proposal)


def test_owner_correction_replaces_the_advice_and_keeps_both_results(ready_account, monkeypatch, web_module, owner_request):
    ctx, _ = ready_account
    conn = ctx.connection
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [priced_buy(100)])
    assert worker.run_once(conn, 'fast')
    frozen = tuple(conn.execute('SELECT snapshot, proposal, ruling FROM capital_recommendations WHERE id=1').fetchone())

    receipt = invoke(ctx, 'capital_decision_correct', owner_correction())['data']
    assert receipt == dict(recommendation_id=2, corrects_id=1)
    assert invoke(ctx, 'capital_decision_correct', owner_correction())['data'] == receipt
    assert tuple(conn.execute('SELECT snapshot, proposal, ruling FROM capital_recommendations WHERE id=1').fetchone()) == frozen
    for statement in ('UPDATE capital_corrections SET reason=reason', 'DELETE FROM capital_corrections'):
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            conn.execute(statement)
    # Asking for this close again answers with the correction instead of running the model.
    assert invoke(ctx, 'capital_decision_request', {})['data']['recommendation_id'] == 2

    # The next close hears why the owner stepped in; this close and other accounts do not.
    told = capital_execution.previous(conn, 'real', '2026-11-30')
    assert told is not None and (told['recommendation_id'], told['close_day']) == (2, '2026-11-27')
    assert told['net_shares'] == {'515800': 200} and told['owner_corrections'] == ['不该追这只个股']
    assert capital_execution.previous(conn, 'real', '2026-11-27') is None
    assert capital_execution.previous(conn, 'other', '2026-11-30') is None

    newest = overview.capital_recommendation(conn, 'real')['recommendation']
    assert newest['id'] == 2 and newest['applicability']['status'] == 'current'
    assert newest['correction'] == dict(corrects_id=1, reason='不该追这只个股') and newest['superseded_by'] is None
    old = overview.capital_recommendation(conn, 'real', 1)['recommendation']
    assert old['applicability'] == dict(status='superseded', reason='已被 #2 更正：不该追这只个股') and old['superseded_by'] == 2

    # On Monday the stock rises after filling and the ETF stays flat, so the correction gave up a gain.
    monkeypatch.setattr(db, 'now', lambda: MONDAY.isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {
        d for d in (CLOSE.date(), MONDAY.date()) if start <= d <= end})

    class Session:
        limit_down_count = 0

        def __init__(self, client, day):
            pass

        def factor(self, code):
            return Decimal(1)

        def quotes(self, codes, factors):
            def quote(opened, close):
                return capital_simulation.Quote(opened, close, Decimal(1), opened * 2, Decimal(1), Decimal(1), False,
                                                high=close, low=opened)
            return {code: quote(Decimal(10), Decimal(10)) if code == '515800' else quote(Decimal('29.25'), Decimal('30.25'))
                    for code in codes}

    monkeypatch.setattr(market, 'client', lambda: None)
    monkeypatch.setattr(capital_scoring.capital_quotes, 'Session', Session)
    capital_scoring.tick(conn, close_day=MONDAY.date().isoformat(), force=True)
    assert [tuple(r) for r in conn.execute('SELECT recommendation_id, last_date, error FROM capital_simulations')] == [
        (1, '2026-11-30', None), (2, '2026-11-30', None)]

    scores = overview.capital_scores(conn, 'real')
    fixed, original = scores['rows']
    assert (fixed['origin'], original['origin']) == ('owner', 'ai') and fixed['counted'] and original['counted']
    assert scores['totals'].keys() == {'ai', 'owner'}
    # Only the correction asks the ledger, which has no trade yet.
    assert original['execution']['status'] == 'corrected' and fixed['execution']['reason'] == '首份改变建议后缺少已入账成交记录'
    marks = [Decimal(row['simulation']['mark']['adopt_assets']) for row in (fixed, original)]
    assert fixed['correction']['latest'] == marks[0] - marks[1] < 0

    page = web_module.capital_detail(owner_request('/capital/1'), 1).body.decode()
    assert '已被 #2 更正：不该追这只个股' in page and 'href="/capital/2"' in page
    page = web_module.capital_detail(owner_request('/capital/2'), 2).body.decode()
    assert '你更正了' in page and '不是 AI 生成' in page

    # A conflict on one side invalidates only that joint comparison.
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {
        d for d in (date(2027, 3, 1), date(2027, 5, 31)) if start <= d <= end})
    capital_scoring.tick(conn, close_day='2027-05-31')
    before = overview.capital_scores(conn, 'real')['rows'][0]['correction']['terms']
    assert set(before) == {'3m', '6m'}
    conn.execute("""UPDATE capital_simulations SET state=json_set(state, '$.result.checkpoint_conflicts.3m', '冲突')
                    WHERE recommendation_id=1""")
    scores = overview.capital_scores(conn, 'real')
    assert '3m' in scores['totals']['owner'] and '3m' not in scores['totals']['ai']
    assert scores['rows'][0]['correction']['terms'] == {'6m': before['6m']}


@pytest.mark.parametrize('case,problem', [
    ('stale', '只能更正最新的资金决定 #2'), ('missing', '没有找到'), ('running', '正在生成'), ('posted', '重新发起资金决定'),
    ('later', '只能更正最近收盘日'), ('unaffordable', '缺'), ('unplaceable', '涨跌停价'), ('blank', 'reason')])
def test_correction_is_refused_without_leaving_a_record(ready_account, monkeypatch, case, problem):
    ctx, _ = ready_account
    conn = ctx.connection
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [priced_buy(100)])
    assert worker.run_once(conn, 'fast')
    request = owner_correction()
    if case == 'stale':
        invoke(ctx, 'capital_decision_correct', request)
        request = owner_correction(300)
    elif case == 'missing':
        request['recommendation_id'] = 9
    elif case == 'running':
        conn.execute("UPDATE capital_decision_tasks SET status='running'")
    elif case == 'posted':
        freeze = capital_material.capital_snapshot.freeze
        monkeypatch.setattr(capital_material.capital_snapshot, 'freeze',
                            lambda *a, **kw: replace(freeze(*a, **kw), posted_batch_id=99))
    elif case == 'later':
        freeze = capital_material.capital_snapshot.freeze
        monkeypatch.setattr(capital_material.capital_snapshot, 'freeze',
                            lambda *a, **kw: replace(freeze(*a, **kw), close_day=MONDAY.date()))
    elif case == 'unaffordable':
        request = owner_correction(1500)
    elif case == 'unplaceable':
        request = owner_correction(worst_price=99.0)
    else:
        request['reason'] = '  '
    before = conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0]
    with pytest.raises(ToolError, match=problem):
        invoke(ctx, 'capital_decision_correct', request)
    assert conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == before
    assert conn.execute('SELECT count(*) FROM capital_corrections').fetchone()[0] == before - 1


def test_correction_waits_for_the_close_of_a_trading_day(ready_account, monkeypatch):
    ctx, _ = ready_account
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [priced_buy(100)])
    assert worker.run_once(ctx.connection, 'fast')
    monkeypatch.setattr(db, 'now', lambda: MONDAY.replace(hour=10).isoformat())
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda self, start, end: {CLOSE.date(), MONDAY.date()})
    with pytest.raises(ToolError):
        invoke(ctx, 'capital_decision_correct', owner_correction())
    assert ctx.connection.execute('SELECT count(*) FROM capital_corrections').fetchone()[0] == 0


@pytest.mark.parametrize(('repay', 'cash', 'conflict'), [
    (None, 13000, True),                 # No fill after the withdrawal.
    ('2026-12-01', 13000, True),        # Same maturity date, different assets.
    ('2026-12-02', 13000, True),        # Later maturity.
    ('2026-11-30', 5, False),           # Same opening cash.
])
def test_published_checkpoint_after_ledger_replay(pending_change, monkeypatch, repay, cash, conflict):
    ctx, quotes = pending_change
    conn = ctx.connection
    days = {date.fromisoformat(day) for day in ('2026-11-30', '2026-12-01', '2026-12-02', '2026-12-07',
                                                '2027-03-01', '2027-03-02', '2027-06-02', '2027-12-02')}
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda _, start, end: {d for d in days if start <= d <= end})
    monkeypatch.setattr(db, 'now', lambda: '2027-03-02T18:00:00+08:00')
    quotes.later_open = 29.2

    def score(day='2027-03-02'):
        capital_scoring.tick(conn, close_day=day)
        scores = overview.capital_scores(conn, 'real')
        assert scores['rows'][0]['error'] is None
        return scores

    original = score()
    frozen = original['rows'][0]['simulation']['checkpoints']
    assert frozen['3m']['date'] == '2027-03-01'
    events = [dict(kind='withdrawal', cash=cash, occurred_at='2026-11-30T09:00:00+08:00')]
    if repay:
        events.append(dict(kind='deposit', cash=cash, occurred_at=repay + 'T09:01:00+08:00'))
    post_transfer(ctx, 0, events, [], 15000 if repay else 15000 - cash)
    scores = score()
    row = scores['rows'][0]
    assert row['simulation']['checkpoints'] == frozen
    assert row['simulation']['first_fill'] == ('2026-11-30' if not conflict else repay)
    assert ('3m' not in scores['horizons']) == conflict
    assert ('3m' not in row['term_shares']) == conflict
    assert ('3m' not in scores['weighted_mean_pct']['ai']) == conflict
    assert ('3m' not in scores['execution_totals'][row['execution']['status']]) == conflict
    capital_scoring._cooldowns.clear()
    assert score() == scores

    if repay and conflict:
        later = score('2027-12-02')
        assert later['rows'][0]['simulation']['checkpoints']['3m'] == frozen['3m']
        assert set(later['horizons']) == {'6m', '12m'}
        return

    # Voiding the backdated entries recovers the published point without a new recommendation.
    ids = [r[0] for r in conn.execute('SELECT id FROM account_journal')]
    post_transfer(ctx, 1, [], ids, 15000)
    capital_scoring._cooldowns.clear()
    assert score('2027-06-02')['totals']['ai']['3m'] == original['totals']['ai']['3m']


def test_a_late_booked_flow_that_leaves_the_advice_alone_keeps_its_published_term(pending_change, monkeypatch):
    ctx, _ = pending_change
    days = {date(2026, 11, 30), date(2027, 3, 1), date(2027, 3, 2)}
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda _, start, end: {d for d in days if start <= d <= end})
    monkeypatch.setattr(db, 'now', lambda: '2027-03-02T18:00:00+08:00')
    capital_scoring.tick(ctx.connection, close_day='2027-03-02')
    before = overview.capital_scores(ctx.connection, 'real')
    assert before['totals']['ai']['3m']
    post_transfer(ctx, 0, [dict(kind='deposit', cash=1000, occurred_at='2027-03-01T10:00:00+08:00')], [], 16000)
    capital_scoring.tick(ctx.connection, close_day='2027-03-02')
    after = overview.capital_scores(ctx.connection, 'real')
    sim = after['rows'][0]['simulation']
    assert Decimal(sim['mark']['hold_assets']) - Decimal(before['rows'][0]['simulation']['mark']['hold_assets']) > 900
    assert sim['checkpoint_conflicts'] == {} and after['totals']['ai']['3m'] == before['totals']['ai']['3m']


def test_a_failed_replay_stops_reporting_once_the_ledger_is_back(pending_change, monkeypatch):
    ctx, _ = pending_change
    conn = ctx.connection
    days = {date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 7), date(2027, 3, 1)}
    monkeypatch.setattr(market.CloseHistory, 'trading_days', lambda _, start, end: {d for d in days if start <= d <= end})
    monkeypatch.setattr(db, 'now', lambda: '2027-03-02T18:00:00+08:00')

    def score():
        capital_scoring.tick(conn, close_day='2027-03-01', force=True)
        return overview.capital_scores(conn, 'real')['rows'][0]

    def booked():
        return [r[0] for r in conn.execute('SELECT id FROM account_journal ORDER BY id')]

    score()
    post_transfer(ctx, 0, [dict(kind='withdrawal', cash=13000, occurred_at='2026-11-30T09:00:00+08:00')], [], 2000)
    unfilled = score()
    assert unfilled['simulation']['finished'] and unfilled['simulation']['checkpoint_conflicts']
    post_transfer(ctx, 1, [dict(kind='deposit', cash=5, occurred_at='2026-11-30T09:01:00+08:00')], [], 2005)
    with monkeypatch.context() as broken:
        def fail(*_):
            raise RuntimeError('行情暂不可用')
        broken.setattr(market.CloseHistory, 'trading_days', fail)
        assert score()['error']
    post_transfer(ctx, 2, [], booked()[-1:], 2000)
    assert score() == unfilled


def trade(ctx, version, shares, price, *, side='buy', at='2026-11-30T10:00:00+08:00', held=None, cash=None, extra=(), void=()):
    sha, = ctx.connection.execute('SELECT opening_evidence FROM account_books').fetchone()
    held = shares if held is None else held
    posted = ledger.submit(ctx.connection, ctx.principal, 'fictional-asset-book', dict(
        expected_version=version, evidence_hashes=[sha], void_event_ids=list(void),
        events=[*([dict(kind=side, code='601899', shares=shares, price=price, occurred_at=at)] if shares else []), *extra],
        snapshot=dict(positions={'601899': held} if held else {}, market_values={'601899': held * 29} if held else {},
                      cash=cash, total_assets=cash + held * 29)), ctx.database.parent / 'account-evidence')
    assert posted['status'] == 'posted', posted['problems']
    return posted


@pytest.fixture
def advised(ready_account, monkeypatch, web_module, owner_request):
    """Advice to buy 100 shares at up to 29.68, read the next morning on every entry point."""
    ctx, _ = ready_account
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [priced_buy(100)])
    assert worker.run_once(ctx.connection, 'fast')
    monkeypatch.setattr(db, 'now', lambda: '2026-11-30T11:00:00+08:00')
    assert not worker.run_once(ctx.connection, 'fast')  # Monday's calendar check after Friday's freeze.

    def read():
        rec = invoke(ctx, 'capital_recommendation', {})['data']['recommendation']
        page = web_module.home(owner_request('/')).body.decode()
        detail = web_module.capital_detail(owner_request(f"/capital/{rec['id']}"), rec['id']).body.decode()
        if rec['applicability']['status'] == 'current' and rec['trade_notice']:
            assert rec['trade_notice'] in detail
        assert ('这份建议已不适用' in page) == (rec['applicability']['status'] != 'current')
        return rec, page
    return ctx, read


def test_voiding_a_fill_restores_the_orders_known_ex_date(ready_account, monkeypatch):
    ctx, _ = ready_account
    conn = ctx.connection
    proposal = priced_buy(100)
    proposal['changes'] += owner_correction()['proposal']['changes']
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [proposal])
    assert worker.run_once(conn, 'fast')

    clock = [MONDAY.replace(hour=11)]
    monkeypatch.setattr(db, 'now', lambda: clock[0].isoformat())

    def dates(self, code):
        # Only the first response mentions the reset; a subsequent omission cannot release that price.
        rows = [('2026-11-30', '2026-12-02')] if code == '601899' and clock[0].hour == 11 else []
        return MarketDataResult(pd.DataFrame(rows, columns=['imp_ann_date', 'ex_date']), 'ok', 'fixture', db.now())

    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', dates)

    def refresh():
        assert not worker.run_once(conn, 'fast')
        return overview.capital_recommendation(conn, 'real')['recommendation']['applicability']

    blocked = refresh()
    assert '2026-12-02' in blocked['reason']
    trade(ctx, 0, 100, 29, cash=12100)
    clock[0] += timedelta(hours=1)
    assert refresh()['status'] == 'current'  # Only the ETF is outstanding.
    event, = conn.execute('SELECT id FROM account_journal').fetchone()
    trade(ctx, 1, 50, 29, cash=13550, void=[event])
    assert refresh() == blocked
    clock[0] += timedelta(days=1)  # The next day's check returns no notice at all.
    assert refresh() == blocked


def test_one_calendar_check_a_day_with_retries_before_the_auction(ready_account, monkeypatch, web_module, owner_request):
    ctx, _ = ready_account
    conn = ctx.connection
    proposal = priced_buy(100)
    proposal['changes'] += owner_correction()['proposal']['changes']
    invoke(ctx, 'capital_decision_request', {})
    scripted(monkeypatch, [proposal])
    assert worker.run_once(conn, 'fast')
    clock, calls, down = [MONDAY], [], {'601899'}
    monkeypatch.setattr(db, 'now', lambda: clock[0].isoformat())

    def dates(self, code):
        calls.append(code)
        if code in down:
            return MarketDataResult(None, 'failed', 'tushare.dividend', None, error_code='TIMEOUT')
        return MarketDataResult(pd.DataFrame(columns=['imp_ann_date', 'ex_date']), 'ok', 'tushare.dividend', db.now())

    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', dates)

    def at(moment, *, checks=True):
        """The reason the plan is on hold, and the securities queried just now."""
        clock[0] = datetime.fromisoformat(f'2026-{moment}+08:00')
        calls.clear()
        if checks:
            assert not worker.run_once(conn, 'fast')
        rec = invoke(ctx, 'capital_recommendation', {})['data']['recommendation']
        page = web_module.home(owner_request('/')).body.decode()
        assert ('最高追到' in page) == (rec['applicability']['status'] == 'current')
        return rec['applicability']['reason'], sorted(calls)

    # Friday's freeze stands through the night. One failed request neither holds the plan nor repeats the other.
    assert at('11-28T08:29:00') == (None, [])
    assert at('11-28T08:30:00') == (None, ['515800', '601899'])
    assert at('11-28T08:34:00') == (None, [])
    assert at('11-28T08:35:00') == (None, ['601899'])
    assert at('11-28T09:14:59') == (None, ['601899'])
    # Without the day's evidence the auction holds the plan, until a retry succeeds.
    assert '601899 除权除息核验已过期' in at('11-28T09:15:00')[0]
    down.clear()
    assert at('11-28T09:20:00') == (None, ['601899'])
    assert at('11-28T14:59:00') == (None, [])
    # A check stands until the next day's auction. A stopped worker cannot extend it.
    assert at('11-29T09:14:59', checks=False) == (None, [])
    assert '已过期' in at('11-29T09:15:00', checks=False)[0]
    assert at('11-29T09:15:00') == (None, ['515800', '601899'])


def test_only_the_unfilled_rest_of_a_plan_needs_a_calendar_check(advised, monkeypatch):
    ctx, read = advised
    trade(ctx, 0, 50, 29.5, cash=15000 - 1475)
    monkeypatch.setattr(db, 'now', lambda: '2026-12-01T10:00:00+08:00')
    held = read()[0]
    assert '已过期' in held['applicability']['reason'] and '其余按原价格' not in held['trade_notice']
    assert not worker.run_once(ctx.connection, 'fast')
    assert '其余按原价格' in read()[0]['trade_notice']
    trade(ctx, 1, 50, 29.68, held=100, cash=15000 - 1475 - 1484, at='2026-12-01T09:40:00+08:00')
    monkeypatch.setattr(TushareDividendProvider, 'fetch_ex_dates', lambda *_: pytest.fail('nothing is outstanding'))
    monkeypatch.setattr(db, 'now', lambda: '2026-12-02T10:00:00+08:00')
    assert not worker.run_once(ctx.connection, 'fast')
    assert '已全部按原案成交' in read()[0]['trade_notice']


def test_the_rest_of_a_plan_stands_after_part_of_it_is_carried_out(advised):
    ctx, read = advised
    assert 'filled_shares' not in read()[0]['changes'][0]['legs'][0]
    trade(ctx, 0, 50, 29.5, cash=15000 - 1475)
    rec, page = read()
    assert rec['applicability'] == dict(status='current', reason=None)
    assert rec['changes'][0]['legs'][0]['filled_shares'] == 50
    assert '已成交 50 股' in rec['trade_notice'] and '剩余 50 股' in rec['trade_notice']
    assert '已成交 50 股，还剩 50 股' in page and '最高追到' in page
    trade(ctx, 1, 50, 29.68, held=100, cash=15000 - 1475 - 1484, at='2026-11-30T10:30:00+08:00')
    rec, page = read()
    assert rec['trade_notice'] == '建议已全部按原案成交，无需再下单'
    assert '已成交 100 股' in page and '最高追到' not in page


@pytest.mark.parametrize('case', [
    dict(shares=100, price=29.69), dict(shares=200, price=29), dict(shares=100, price=29, at='2026-11-27T14:00:00+08:00'),
    dict(shares=100, price=29, extra=[dict(kind='deposit', cash=1, occurred_at='2026-11-30T10:00:00+08:00')]),
], ids=['price', 'shares', 'before the freeze', 'other entry'])
def test_anything_outside_the_ruling_ends_the_whole_plan(advised, case):
    ctx, read = advised
    trade(ctx, 0, cash=15000 + len(case.get('extra', ())) - case['shares'] * case['price'], **case)
    assert read()[0]['applicability']['status'] == 'ledger_changed'


def test_a_corrected_entry_is_judged_by_its_correction(advised):
    ctx, read = advised
    trade(ctx, 0, 100, 29.9, cash=15000 - 2990)
    assert read()[0]['applicability']['status'] == 'ledger_changed'
    event, = ctx.connection.execute('SELECT id FROM account_journal').fetchone()
    trade(ctx, 1, 100, 29.5, cash=15000 - 2950, void=[event])
    assert read()[0]['changes'][0]['legs'][0]['filled_shares'] == 100


def test_posting_refreshes_the_monitor_and_survives_a_failed_capture(ready_account, monkeypatch):
    from a_share_research.policy import registry as policies

    ctx, _ = ready_account
    conn = ctx.connection
    sha, = conn.execute('SELECT opening_evidence FROM account_books').fetchone()
    batch = dict(expected_version=0, evidence_hashes=[sha],
                 events=[dict(kind='buy', code='601899', shares=100, price=29, occurred_at=CLOSE.replace(hour=14).isoformat())],
                 snapshot=dict(positions={'601899': 100}, market_values={'601899': 2900}, cash=12100, total_assets=15000))
    with monkeypatch.context() as offline:
        def unavailable(*args):
            raise policies.PolicyError('行情输入采集失败', 503)
        offline.setattr(policy_service, '_bounded_collect', unavailable)
        failed = invoke(ctx, 'account_submit', {'batch': batch})['data']
    assert failed['status'] == 'posted' and failed['monitor'] == dict(evaluation_id=None, error='行情输入采集失败')
    again = invoke(ctx, 'account_submit', {'batch': batch})['data']
    assert again['receipt_id'] == failed['receipt_id'] and again['monitor']['error'] is None
    assert overview.home_overview(conn)['policy']['current']
    assert invoke(ctx, 'account_submit', {'batch': batch})['data'] == again
