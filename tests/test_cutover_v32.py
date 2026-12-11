"""Offline v31 → v32 rehearsal in separate Python processes, using the archived v31 writers.

The account, ETF close and batch report routing (including its flat 601138 price) are structural
variants. The other equity closes, legacy stance, batch candidates and buyback announcement are captures.
"""
import hashlib
import io
import json
import os
import runpy
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from decimal import Context, Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'tests/data'
SCRIPT = ROOT / 'scripts/cutover_v32.py'
V31 = '4861290a'
OPENED = '2026-11-12T09:00:00+08:00'
AT = '2026-11-13T15:00:00+08:00'
BROKER_SCOPE = '31***349'


def captured(name):
    return json.loads((DATA / name).read_text(encoding='utf-8'))


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


# Run the actual entry point with a process-wide tripwire. A library catching the network
# error cannot mask an attempt. No credential or destination is printed by the hook.
OFFLINE_PYTHON = """
import os, runpy, sys

def offline(event, args):
    if event in {'socket.connect', 'socket.sendto', 'socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr'}:
        os.write(2, ('forbidden network operation: ' + event + '\\n').encode())
        os._exit(97)

sys.addaudithook(offline)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""


def cold_files(directory):
    return {p.relative_to(directory): sha(p) for p in directory.rglob('*') if p.is_file()}


def invoke(root, data, script, *args):
    env = os.environ | dict(PYTHONPATH=os.pathsep.join(map(str, (root, root / 'tests'))),
                            DATA_DIR=str(data), PYTHONDONTWRITEBYTECODE='1', TUSHARE_CACHE='1',
                            TMPDIR=str(data), EVAL_REPORT_DIR=str(data / 'eval-reports'))
    env.pop('TUSHARE_TOKEN', None)
    result = subprocess.run([sys.executable, '-P', '-c', OFFLINE_PYTHON, str(script), *map(str, args)],
                            cwd=root, env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode != 97, result.stderr
    return result


def succeeded(result):
    assert result.returncode == 0, result.stdout + result.stderr


def seed_account(conn, owner, data):
    from a_share_research import gate
    from a_share_research.account import cycle_analysis, evidence, ledger, position_store
    from a_share_research.account.reconciliation import Event, Opening, Snapshot, project
    from a_share_research.policy.v0 import account_store
    from support.account_analysis import open_alert, seed_legacy_baseline
    from support.positions import insert, opening, seed

    directory = data / 'account-evidence'
    cost_sha = evidence.store(directory, b'Structural opening cost evidence')
    policy_sha = evidence.store(directory, b'Structural risk baseline evidence')
    start = Opening(positions={'601600': 100, '515800': 100}, cash=10000)
    ledger.initialize(conn, owner, 'paperbook', start, datetime.fromisoformat(OPENED),
                      directory, cost_sha, tolerance=Decimal(0))
    ledger.initialize(conn, owner, 'unbound', Opening(positions={}, cash=0), datetime.fromisoformat(OPENED),
                      directory, cost_sha, tolerance=Decimal(0))
    ordinary = opening() | dict(code='601600', name='中国铝业')
    sleeve = opening() | dict(id=2, code='515800', name='ETF', framework=None,
                              framework_confident=0, cost_price=1, reference_cost=1,
                              main_entry_basis=100, stop_loss_15=0, stop_loss_20=0)
    for holding in (ordinary, sleeve):
        insert(conn, 'holdings', holding)
    profile = account_store._profile(conn)
    position_store.initialize(conn, owner, 'paperbook', [
        seed(code=row['code'], cycle_id=f"legacy:{row['id']}", cost_price=row['cost_price'],
             policy_identity=profile, legacy_holding_id=row['id']) for row in (ordinary, sleeve)
    ], directory, [cost_sha])
    account_store.initialize(conn, owner, 'paperbook', directory, [policy_sha])
    old = seed_legacy_baseline(conn, owner, 1)
    cycle_analysis.initialize(conn, owner, 'paperbook', 'legacy:1', dict(expected_account_version=0,
                              legacy_revision_id=old['revision_id'], evidence_hashes=[cost_sha]), directory)
    cycle_analysis.update(conn, owner, 'paperbook', 'legacy:1', dict(expected_version=0,
                          evidence_hashes=[policy_sha], reason='核实期初约束', changes=[open_alert()]), directory)
    binding = dict(schema_version=1, account_id='paperbook', account_scope=BROKER_SCOPE, mirror_watermark={})
    conn.execute("INSERT INTO account_source(id,mode,updated_at,watermark) VALUES(1,'ledger',?,?)",
                 (AT, gate.canonical(binding)))
    events = [Event(kind='dividend', code='601600', cash='20', occurred_at=AT, broker_id='income'),
              Event(kind='adjustment', code='601600', shares=100, occurred_at=AT, broker_id='split'),
              Event(kind='buy', code='601899', shares=100, price='26.38', occurred_at=AT, broker_id='new')]
    final = project(start, events)
    values = {'601600': Decimal('1592'), '601899': Decimal('2638'), '515800': Decimal('100')}
    post = ledger.Batch(expected_version=0, events=events, position_distributions={'0': '0.2'},
                        position_entries={'2': dict(name='紫金矿业', framework='C资源', framework_confident=True,
                                                     policy_identity=profile)}, evidence_hashes=[cost_sha],
                        snapshot=Snapshot(positions=final.positions, cash=final.cash, market_values=values,
                                          total_assets=final.cash + sum(values.values())))
    receipt = ledger.submit(conn, owner, 'paperbook', post, directory)
    assert receipt['status'] == 'posted', receipt


def seed_market(data):
    from a_share_research import market

    bars = captured('account-nav-closes-202611.json')
    # Two complete sessions. The ETF at par and the flat 601138 close for A3 routing are structural variants.
    days = ['2026-11-12', '2026-11-13']
    series = {'601600.SH': bars['closes']['601600'], '601899.SH': bars['closes']['601899'],
              '515800.SH': dict.fromkeys(days, 1.0), '601138.SH': dict.fromkeys(days, 50.0), 'H00906.CSI': bars['index']}
    with closing(sqlite3.connect(data / 'tushare_cache.db')) as conn, conn:
        conn.execute('CREATE TABLE tushare_cache(key TEXT PRIMARY KEY,data TEXT,created_at TEXT)')

        def frame(api, params, columns, rows):
            key = market._tushare_cache_key(api, params)
            assert key
            payload = dict(index=list(range(len(rows))), columns=columns, data=rows)
            conn.execute('INSERT INTO tushare_cache VALUES(?,?,?)', (key, json.dumps(payload), AT))

        dates = [day.replace('-', '') for day in days]
        window = dict(start_date=dates[0], end_date=dates[-1])
        frame('trade_cal', window | dict(exchange='SSE'), ['exchange', 'cal_date', 'is_open'],
              [['SSE', day, 1] for day in dates])
        for code, prices in series.items():
            api = 'index_daily' if code == 'H00906.CSI' else 'fund_daily' if code == '515800.SH' else 'daily'
            if api == 'index_daily':
                # The actual account provider omits the symbol in the response and
                # can request through Saturday even though Friday is its last close.
                frame(api, window | dict(ts_code=code, end_date='20261114', fields='trade_date,close'),
                      ['trade_date', 'close'], [[day.replace('-', ''), prices[day]] for day in days])
            else:
                frame(api, window | dict(ts_code=code), ['ts_code', 'trade_date', 'close'],
                      [[code, day.replace('-', ''), prices[day]] for day in days])

        # Real H00906 observations overlap all 61 captured 600900 sessions. The source
        # records no ex-rights in this interval; a constant factor gives its relative returns.
        stock = captured('600900-61d.json')['stock']
        interval = dict(start_date=stock[0]['trade_date'], end_date=stock[-1]['trade_date'])
        sessions = {r['trade_date'] for r in stock}
        levels = captured('account-nav-h00906.json')['rows']
        frame('index_daily', interval | {'ts_code': 'H00906.CSI'}, ['ts_code', 'trade_date', 'close'],
              [['H00906.CSI', r['date'].replace('-', ''), r['close']] for r in levels if r['date'].replace('-', '') in sessions])
        frame('daily', interval | {'ts_code': '600900.SH'}, ['ts_code', 'trade_date', 'close', 'low'],
              [['600900.SH', r['trade_date'], r['close'], r['low']] for r in stock])
        frame('adj_factor', interval | {'ts_code': '600900.SH'}, ['ts_code', 'trade_date', 'adj_factor'],
              [['600900.SH', r['trade_date'], 1.0] for r in stock])
        # Historic batch 1's entry is on November 2. Keep its filled prices and factors
        # verbatim. Continue 601600's captured entry factor through the two structural sessions.
        batch = captured('hypotheses_v3.json')['batch']
        mark = batch['marks']['latest']
        for field, api, name in [('close', 'daily', 'close'), ('adj', 'adj_factor', 'adj_factor')]:
            frame(api, {'trade_date': mark['date']}, ['ts_code', 'trade_date', name],
                  [[code, row['date'], row[field]] for code, row in mark['prices'].items()])
        frame('adj_factor', window | {'ts_code': '601600.SH'}, ['ts_code', 'trade_date', 'adj_factor'],
              [['601600.SH', day, mark['prices']['601600.SH']['adj']] for day in dates])
        frame('adj_factor', window | {'ts_code': '601138.SH'}, ['ts_code', 'trade_date', 'adj_factor'],
              [['601138.SH', day, 1.0] for day in dates])


def seed_policy_and_capital(conn, owner):
    from a_share_research import capital_recommendations as recommendations, capital_simulation, gate
    from a_share_research.policy import registry
    from support.policy import scoped_parameters
    from test_policy_identity import _synthetic_v3_manifest

    parameters = scoped_parameters(account_scope=BROKER_SCOPE, drawdown_halt_amount=15000, slippage_bps=10)
    archived = _synthetic_v3_manifest(parameters)
    conn.execute('INSERT INTO policy_versions VALUES(?,?,?,?,?)',
                 (archived['identity'], 'v0', OPENED, 0, gate.canonical(archived)))
    first = registry.activate(conn, archived['identity'], expected_id=0, request_id='pre-v4', reason='fixture')
    active = registry.register(conn, parameters)
    registry.activate(conn, active['identity'], expected_id=first['id'], request_id='to-v4', reason='fixture')
    conn.execute('INSERT INTO policy_evaluations(id,identity,activation_id,created_at,created_by,request_id,input,result) '
                 'VALUES(185,?,?,?,?,?,?,?)', (archived['identity'], first['id'], OPENED, owner.key_id,
                                              'english-monitor', '{}', '{"text":"Stop loss pending"}'))
    conn.execute("INSERT INTO scheduled_runs(principal_key_id,job,slot,status,created_at,acked_at,evaluation_id,state,result)"
                 " VALUES(?,'monitor','2026-11-12','acked',?,?,185,?,?)",
                 (owner.key_id, OPENED, AT, '{ "last_evaluation_id" : 185 }', '{"text":"ok"}'))
    snap = recommendations.Snapshot(as_of=datetime.fromisoformat(OPENED), account_scope=BROKER_SCOPE,
                                    cash=Decimal(10000), total_assets=Decimal(10000), holdings={},
                                    candidate_closes={'601899': Decimal('26.78')}, ready_codes=('601899',),
                                    pool_high_water=Decimal(10000), pool_drawdown=Decimal(0),
                                    identity=archived['identity'], activation_id=first['id'],
                                    evidence_refs={'report_ids': [], 'monitor_evaluation_ids': [185]})
    request_id = f'capital-decision:{BROKER_SCOPE}:2026-11-12'
    proposal = dict(decision='change', holdings={}, changes=[dict(
        legs=[dict(side='buy', code='601899', shares=100, framework='C资源')], funding_source='账上现金',
        destination='候选股', reason_vs_keep='结构测试', invalidating_evidence='价格偏离', valid_until='2026-11-20')],
        research=[dict(code='601899', question='利润是否转化为现金流？')])
    ruling = dict(legs=[dict(index=0, side='buy', code='601899', executed_shares=100, cash_delta=-2678)],
                  reductions={}, cash_after=7322.0, total_stop_risk_pct=0.0)
    saved = recommendations.save(conn, request_id=request_id, created_by=owner.key_id, snapshot=snap,
                                 proposal=proposal, ruling=ruling, candidate_codes=snap.candidate_closes)
    state = capital_simulation.start(saved, '2026-11-12')
    conn.execute('INSERT INTO capital_simulations(recommendation_id,account_id,state) VALUES(?,?,?)',
                 (saved['id'], 'paperbook', gate.canonical(state)))
    conn.execute("INSERT INTO capital_decision_tasks(request_id,created_by,created_at,status,recommendation_id,calls)"
                 " VALUES(?,?,?,'done',?,'[]')", (request_id, owner.key_id, OPENED, saved['id']))


def seed_runs(conn, data):
    from a_share_research import db, research, service, validation
    from a_share_research.evidence import material_hash
    from support.backup import PDF, SHA

    # Preserve a genuine PDF and one literal quote. Only the surrounding judgement is a variant.
    (data / 'pdf').mkdir()
    shutil.copyfile(PDF, data / 'pdf' / f'{SHA}.pdf')
    doc = dict(code='601138.SH', name='工业富联', title='股份回购实施结果暨股份变动公告',
               period='2025-12-31', announced='2026-11-12', url='https://example.invalid/601138-2026-045.pdf',
               sha256=SHA)
    conn.execute("INSERT INTO scans(id,status,requested_at,finished_at) VALUES(1,'done',?,?)", (OPENED, AT))
    conn.execute("INSERT INTO scan_requests VALUES('archived','scan-key',1,?)", (OPENED,))

    def report(run, document, body, verdict, at=AT):
        material = dict(doc=document, code=document['code'], name=document['name'], table=body.get('table', []),
                        pages={}, raw_pages={}, market_date=None, extra={'context': []})
        signature = material_hash(material)
        db.update_run(conn, run, status='done', started_at=at, finished_at=at,
                      material=json.dumps(dict(version=2, sha256=signature, data=material), ensure_ascii=False),
                      identity=json.dumps(dict(material_sha256=signature)))
        body.update(document=document, judgment={'contract': 26, 'profile_sha256': 'a' * 64},
                    material_sha256=signature)
        db.save_report(conn, run, document['code'], document['name'], document['period'], True, verdict, body)
        conn.execute('UPDATE reports SET created_at=? WHERE run_id=?', (at, run))

    wait = captured('legacy-stance-20261104.json')
    stance_body = wait['body']
    # The capture contains report text only. This standalone variant omits its unavailable PDF reference.
    stance_body['document'].pop('sha256')
    run = db.create_run(conn, wait['code'], 'original-card', status='done')
    report(run, stance_body['document'], stance_body, wait['verdict'])
    event = dict(id=1, code='601138', title=doc['title'], announced=doc['announced'], url=doc['url'], kind='periodic')
    failed = db.create_run(conn, doc['code'], 'scan-retry', request={'events': [event]}, status='failed')
    cited = db.create_run(conn, doc['code'], 'scan-cited', request={'events': [event]})
    for index, key, task, url in [(1, 'buyback-cited', cited, doc['url']),
                                  (2, 'failed-review', failed, 'https://example.invalid/another.pdf')]:
        conn.execute('INSERT INTO scan_events(id,scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action,run_id)'
                     " VALUES(?,1,?,?,?,?,?,'periodic',2,?,'queued_review',?)",
                     (index, event['code'], key, event['title'], event['announced'], url, OPENED, task))
    quote = '实际回购金额            100,000.52万元'
    report(cited, doc, dict(risks=[dict(text='公告披露了回购金额，单凭金额无法判断经营趋势。',
                                         cites=[dict(source='D0', page=1, quote=quote)])]), '需要谨慎')
    # For V0, H3 and A3, move the archived 600900 valuation pair before the captured
    # 61-session price window. Prices, valuation terms and return inputs are untouched.
    h3 = captured('hypotheses_v3.json')
    older = captured('valuation-stored-20261101.json')['records'][2]['valuation_calc']
    newer = json.loads(next(row['body'] for row in h3['reports'] if row['id'] == 70))['valuation_calc']
    cdoc = dict(code='600900.SH', name='长江电力', period='2025-12-31', announced='2026-07-17',
                title='长江电力公告', url='https://example.invalid/600900.pdf')
    for key, coeff, stamp in [('priced-prior', older, '2026-07-16T15:00:00+08:00'),
                              ('scan-priced', newer, '2026-07-17T15:00:00+08:00')]:
        req = {'events': [dict(id=3, code='600900', url=cdoc['url'], title=cdoc['title'],
                               announced=cdoc['announced'], kind='periodic')]} if key == 'scan-priced' else {}
        task = db.create_run(conn, cdoc['code'], key, request=req)
        db.update_run(conn, task, created_at=stamp)
        report(task, cdoc, {'valuation_calc': coeff}, '值得继续研究', at=stamp)
    conn.execute("INSERT INTO scan_events(id,scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action,run_id)"
                 " VALUES(3,1,'600900','scored-event',?,?,?,'periodic',2,?,'queued_review',?)",
                 (cdoc['title'], cdoc['announced'], cdoc['url'], stamp, task))
    forecast = captured('k7a-forecast-report.json')['report']
    fdoc = {key: forecast['body'][key] for key in ('code', 'name', 'period')}
    task = db.create_run(conn, fdoc['code'], 'captured-forecast')
    report(task, fdoc, forecast['body'], '需要谨慎', at=forecast['created_at'])
    # A shared material block and two consecutive compacted append rounds exercise the whole chain.
    previous = None
    for count in (1, 2, 3):
        prompt = json.dumps({'messages': [quote, '解释回购金额', '核实公告引文'][:count], 'tools': []}, ensure_ascii=False)
        call_id = db.log_call(conn, cited, 'research', prompt, base=previous, block=quote)
        previous = (call_id, prompt)
    events = [event]
    diagnostic = next(row for row in captured('evolution-note-plan-20261106.json')['diagnostic_runs'] if row['id'] == 142)
    for key, kind, request in [
        ('old-price', 'price', {'independent': True}), ('old-diagnostic', 'diagnostic', json.loads(diagnostic['request'])),
        ('diagnostic-with-parent', 'diagnostic', {'parent_report_id': 1}),
        ('blind-with-company-query', 'research', {'independent': True, 'company_query': '东方电缆'}),
        ('feedback-wins', 'research', {'feedback': {}, 'independent': True}),
        ('capital-decision:blind', 'research', {'independent': True}),
        ('capital-decision:question', 'research', {'question': '订单与收入增长能否持续？'}),
        ('event-discovery:question', 'research', {'events': events}),
        ('screening-batch:question', 'research', {'question': ''}),
        ('old-event', 'research', {'events': events}),
        ('follow', 'research', {'question': '', 'parent_report_id': 1}),
        ('unparented-rerun', 'research', {'question': ''}),
        ('unparented-question', 'research', {'question': '现金流改善了吗？'}),
        ('prior-without-search', 'research', {'question': research.prior_question({'period': '2025-12-31'})}),
        ('prior-with-search', 'research', {'parent_report_id': 1, 'question': research.prior_question({
            'period': '2025-12-31', 'announcement_searches': [{'until': '2026-11-03'}]})}),
        ('owner-question', 'research', {'question': '现金流改善了吗？', 'parent_report_id': 1}),
    ]:
        db.create_run(conn, wait['code'], key, kind=kind, status='done', request=request)

    # Exercise the actual v31 submit/retry writers. The discovery retries run outside
    # the original lookback window and retain the server-rendered question and events.
    for day, frozen_events in [('20261107', events), ('20261113', None), ('20261106', None)]:
        run = service.submit(conn, '601138', f'{day}:601138', requester='event-discovery',
                             question='本期公告是否改变判断？', events=frozen_events)
        db.update_run(conn, run, created_at=AT, status='failed')
        conn.execute('UPDATE runs SET material=(SELECT material FROM runs WHERE id=?) WHERE id=?', (cited, run))
        if frozen_events:
            for _ in range(2):
                run = service.retry_run(conn, run)
                db.update_run(conn, run, created_at='2026-12-01T10:00:00+08:00', status='failed')
    service.submit(conn, '601899', '1:601899', requester='capital-decision', question='利润是否转化为现金流？')
    service.submit(conn, '601138', 'batch-1-601138')
    seat = service.submit(conn, '601138', 'batch2:601138', requester='screening-batch')
    deep = service.submit(conn, '601600', 'old-batch-question', question=validation.BATCH_QUESTION)
    # Reuse captured stance and valuation terms in both routing variants. The seat establishes
    # 601138's provenance before scan-cited; both reports have a prior period eligible for V5.
    for run, document in [(seat, doc), (deep, fdoc)]:
        db.update_run(conn, run, created_at=OPENED)
        report(run, document, dict(stance_calc=stance_body['stance_calc'], valuation_calc=older,
                                   prior={'period': '2024-12-31'}, prior_status=[]), '需要谨慎', at=OPENED)


def seed_batches(conn):
    from a_share_research import batches

    matrix = captured('batch-candidate-matrix.json')
    ranked = captured('hypotheses_v3.json')['batch']
    q20 = matrix['rows']
    s10 = q20[:10]
    small = {'picks': 3}
    selection = {'ranking': ranked['selection']['ranking'] | {'judgment': {'contract': 26, 'profile_sha256': 'b' * 64}}}
    for i, (rule, lists) in enumerate([
        (ranked['rule'] | dict(version='screen-v1.3', small=small),
         dict(q5=matrix['q5'], l5=dict(codes=matrix['l5'], frozen_by='owner'), selection=selection,
              s10=s10, sq3=[r['code'] for r in s10[:3]], sl3=dict(codes=[s10[-1]['code']]),
              small_selection={'notes': '历史小盘组'})),
        (ranked['rule'] | dict(version='screen-v1.5', small=small),
         dict(q5=matrix['q5'], s10=s10, sq3=[r['code'] for r in s10[:3]])),
        (batches.NEW_RULE, dict(s10=s10)),
    ], 1):
        payload = dict(rule=rule, q20=q20, entry=ranked['entry'], marks=ranked['marks'], **lists)
        fields = ','.join(payload)
        conn.execute(f"INSERT INTO batches(id,status,created_at,frozen_at,{fields}) VALUES(?,'tracking',?,?,"
                     + ','.join('?' for _ in payload) + ')',
                     (i, OPENED, OPENED, *(json.dumps(v, ensure_ascii=False) for v in payload.values())))


def seed_v31(data):
    from a_share_research import api_keys, db

    with closing(db.migrate_database(data / 'app.db')) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 31
        owner = api_keys.authenticate(conn, api_keys.create(conn, 'cutover-test'))
        seed_account(conn, owner, data)
        seed_policy_and_capital(conn, owner)
        seed_runs(conn, data)
        seed_batches(conn)
        conn.execute("UPDATE sqlite_sequence SET seq=250 WHERE name='runs'")
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    seed_market(data)


@pytest.fixture(scope='module')
def archive(tmp_path_factory):
    root = tmp_path_factory.mktemp('v31-code')
    result = subprocess.run(['git', 'archive', V31, 'a_share_research', 'tests/support', 'tests/data',
                             'tests/test_policy_identity.py'], cwd=ROOT, capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as tree:
        tree.extractall(root, filter='data')
    return root


@pytest.fixture(scope='module')
def frozen(archive, tmp_path_factory):
    data = tmp_path_factory.mktemp('v31-data')
    source, baseline = data / 'app.db', tmp_path_factory.mktemp('baseline') / 'v31.json'
    succeeded(invoke(archive, data, __file__, '--seed-v31', data))
    before = cold_files(data)
    succeeded(invoke(archive, data, SCRIPT, '--export-baseline', baseline, '--source', source, '--data-dir', data))
    assert cold_files(data) == before
    assert stat.S_IMODE(baseline.stat().st_mode) == 0o600
    return data, baseline


def convert(data, target, baseline=None, *extra):
    options = ['--verify-baseline', baseline] if baseline else []
    return invoke(ROOT, data, SCRIPT, '--source', data / 'app.db', '--target', target,
                  '--data-dir', data, *options, *extra)


@pytest.fixture(scope='module')
def converted(frozen):
    data, baseline = frozen
    target = data / 'v32.db'
    before = sha(data / 'app.db')
    succeeded(convert(data, target, baseline))
    assert sha(data / 'app.db') == before
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    return target


FROZEN_COLUMNS = {
    'reports': 'id,run_id,coverage,body', 'runs': 'id,request_id,request,material,identity',
    'prompt_blocks': 'sha256,text', 'calls': 'id,prompt_base,prompt_block,prompt',
    'policy_versions': '*', 'policy_activations': '*', 'capital_recommendations': '*',
    'capital_simulations': '*', 'capital_decision_tasks': '*', 'account_batches': 'id,request_hash,request',
    'account_journal': '*', 'scan_requests': '*', 'scan_events': '*',
    'scheduled_runs': 'id,status,acked_at,state,result',
}
EXPECTED_INTENTS = dict([
    ('old-price', 'price'), ('old-diagnostic', 'diagnostic'), ('feedback-wins', 'feedback'),
    ('diagnostic-with-parent', 'diagnostic'), ('blind-with-company-query', 'blind_second_check'),
    ('capital-decision:blind', 'blind_second_check'), ('capital-decision:question', 'capital_followup'),
    ('event-discovery:question', 'discovery_screen'), ('screening-batch:question', 'batch_screen'),
    ('old-batch-question', 'batch_screen'), ('old-event', 'event_review'), ('follow', 'continuation'),
    ('owner-question', 'user_question'), ('scan-retry', 'event_review'), ('scan-cited', 'event_review'),
    ('unparented-rerun', 'continuation'), ('unparented-question', 'user_question'),
    ('original-card', 'continuation'), ('priced-prior', 'continuation'), ('scan-priced', 'event_review'),
    ('captured-forecast', 'continuation'), ('prior-with-search', 'continuation'), ('prior-without-search', 'continuation'),
])


def test_two_environment_cutover_preserves_frozen_bytes_and_watermarks(frozen, converted, tmp_path):
    from a_share_research import batches, db, integrity, report as report_body, research_queries

    data, baseline = frozen
    oracle = json.loads(baseline.read_text())
    assert {'account', 'nav', 'validation', 'hypotheses', 'zones', 'capital', 'open_events', 'ready_set'} <= oracle.keys()
    assert Decimal(str(oracle['account']['cash'])) == Decimal('7382')
    opened = oracle['open_events']['601138']
    assert {key: event['review']['state'] for key, event in opened.items()} == {'1': 'unable', '2': 'research_failed'}
    assert oracle['account']['holdings']['601600']['stop_loss_15'] == '4.018'
    assert oracle['capital']['recommendations'] and oracle['capital']['simulations']
    assert oracle['capital']['pending'] == [[1, 'paperbook']]
    assert len(oracle['nav']['series']) == 2
    assert Decimal(oracle['nav']['series'][0][1]) != Decimal(oracle['nav']['series'][1][1])
    assert any(row.get('stance') == '等证据' and row.get('contract') == 26 for row in oracle['validation']['V4']['rows'])
    assert any(row['returns'].get('60d') for row in oracle['validation']['V0']['rows'])
    assert oracle['validation']['V1']['rows']
    assert any(row['horizons']['latest']['TOP']['n'] for row in oracle['hypotheses']['H1'])
    assert any(row.get('direction') and row['result'] for row in oracle['hypotheses']['H3'])
    assert any(row['observation'] and row['entry'] for row in oracle['zones']['rows'])
    problems, counts = integrity.check(converted, data / 'pdf', data / 'account-evidence')
    assert problems == []
    assert (counts['reports'], counts['calls'], counts['pdfs'], counts['account_evidence']) == (7, 3, 1, 2)
    with closing(sqlite3.connect(data / 'app.db')) as old, closing(sqlite3.connect(converted)) as new:
        assert new.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        assert new.execute('PRAGMA foreign_key_check').fetchall() == []
        assert new.execute('PRAGMA user_version').fetchone() == (32,)
        tables = {r[0] for r in new.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        assert len(tables) == 33 and tables == db.REQUIRED_TABLES
        for table, fields in FROZEN_COLUMNS.items():
            query = f'SELECT {fields} FROM {table} ORDER BY 1'
            source = old.execute(query).fetchall()
            assert source and new.execute(query).fetchall() == source, table
        discovery = research_queries.request_key('event-discovery', '20261107:601138')
        expected = EXPECTED_INTENTS | {
            discovery: 'discovery_screen',
            research_queries.request_key('event-discovery', '20261113:601138'): 'discovery_screen',
            research_queries.request_key('event-discovery', '20261106:601138'): 'user_question',
            research_queries.request_key('capital-decision', '1:601899'): 'capital_followup',
            research_queries.request_key('screening-batch', 'batch2:601138'): 'batch_screen',
            'batch-1-601138': 'batch_screen',
        }
        key = discovery
        for _ in range(2):
            original, = old.execute('SELECT id FROM runs WHERE request_id=?', (key,)).fetchone()
            key = f'web-retry:{original}'
            expected[key] = 'discovery_screen'
        assert dict(new.execute('SELECT request_id,intent FROM runs')) == expected
        assert new.execute('SELECT id,prompt_base FROM calls ORDER BY id').fetchall() == [(1, None), (2, 1), (3, 2)]
        assert new.execute('SELECT run_id FROM scan_events WHERE id=2').fetchone() == new.execute(
            "SELECT id FROM runs WHERE status='failed'").fetchone()
        assert new.execute('SELECT status,evaluation_id FROM scheduled_runs').fetchone() == ('acked', None)
        assert new.execute('SELECT count(*) FROM policy_evaluations').fetchone() == (0,)
        assert old.execute('SELECT max(id) FROM policy_evaluations').fetchone() == (185,)
        assert new.execute("SELECT seq FROM sqlite_sequence WHERE name='runs'").fetchone() == (250,)
        assert old.execute('SELECT summary FROM scans').fetchone() == (None,)
        assert isinstance(json.loads(new.execute('SELECT summary FROM scans').fetchone()[0]), dict)
        assert new.execute("SELECT account_id,account_scope,is_bound FROM account_books ORDER BY account_id").fetchall() == [
            ('paperbook', BROKER_SCOPE, 1), ('unbound', 'real', 0)]
        basis, projection, hashes = new.execute('SELECT basis,projection,evidence_hashes FROM account_position_books').fetchone()
        assert len(set(json.loads(hashes))) == 2
        for row in json.loads(basis) + json.loads(projection)['cycles']:
            assert 'legacy_holding_id' not in row and 'policy_identity' not in row
        assert {p['code']: p['shares'] for p in json.loads(projection)['cycles']} == {'601600': 200, '515800': 100, '601899': 100}
        new.row_factory = sqlite3.Row
        for row in new.execute('SELECT intent,request FROM runs'):
            assert report_body.stored_run_request(row['intent'], json.loads(row['request'] or '{}')).intent == row['intent']
        history = list(new.execute('SELECT * FROM account_analysis_history ORDER BY company_key,version'))
        assert [(r['company_key'], r['version']) for r in history] == [('601600', 0), ('601600', 1), ('601600', 2), ('601899', 0)]
        for r in history:
            line = json.loads(r['snapshot'])['policy_baseline']
            assert line['framework'] == 'C资源' and line['framework_confident']
            if r['company_key'] == '601600':
                assert list(map(Decimal, line['seed_stop_loss'])) == [Decimal('8.5'), Decimal(8)]
                assert Decimal(line['seed_reference_cost']) == 10 and line['seed_initial_shares'] == 100
                assert Decimal(line['seed_main_entry_basis']) == 1000 and Decimal(line['seed_additions_since_main']) == 0
                assert line['dividend_checked_through'] == OPENED[:10]
        three = [batches.load(row) for row in new.execute('SELECT * FROM batches ORDER BY id')]
        assert set(three[0]['groups']) == {'L5', 'Q5', 'Q20', 'SQ3', 'SL3', 'TOP', 'BOTTOM'}
        assert set(three[1]['groups']) == {'Q5', 'Q20', 'SQ3', 'S10'}
        assert set(three[2]['groups']) == {'Q20', 'S10'}
        rows = captured('batch-candidate-matrix.json')['rows']
        assert three[0]['groups']['Q20']['candidates'] == rows
        assert three[0]['groups']['SQ3']['candidates'] == rows[:10]
        order = captured('hypotheses_v3.json')['batch']['selection']['ranking']['order']
        assert three[0]['h1_meta']['order'] == order
        half = len(order) // 2
        assert batches.ranking_halves(three[0]) == (order[:half], order[-half:])
        assert [[b['id'], batches.returns(b)] for b in three] == oracle['hypotheses']['returns']
        assert three[0]['h1_meta']['judgment']['contract'] == 26 and three[0]['h1_meta']['frozen_by'] == 'owner'
        assert all(b['h1_meta'] is None for b in three[1:])
        assert new.execute('SELECT count(*) FROM policy_versions').fetchone()[0] == 2
    disposable = tmp_path / 'append.db'
    shutil.copyfile(converted, disposable)
    with closing(sqlite3.connect(disposable)) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        inserted = conn.execute('INSERT INTO policy_evaluations(identity,activation_id,created_at,created_by,request_id,input,result) '
                                "SELECT identity,id,?,1,'after-cutover','{}','{}' FROM policy_activations ORDER BY id DESC LIMIT 1", (AT,))
        assert inserted.lastrowid == 186


def test_batch_scoring_and_seat_fill_provenance_survive_cutover(frozen, converted):
    from a_share_research import candidates, db, research_queries

    data, baseline = frozen
    seat_key = research_queries.request_key('screening-batch', 'batch2:601138')
    with closing(sqlite3.connect(data / 'app.db')) as old:
        seat, question, batch_id = old.execute(
            "SELECT r.id, u.request ->> '$.question', u.batch_id FROM reports r JOIN runs u ON u.id=r.run_id "
            "WHERE u.request_id=?", (seat_key,)).fetchone()
        assert question == '' and batch_id is None
        deep, = old.execute("SELECT r.id FROM reports r JOIN runs u ON u.id=r.run_id "
                            "WHERE u.request_id='old-batch-question' AND u.request ->> '$.question' != ''").fetchone()
    # The converted fixture verifies every row against this archived v31 scoring output.
    oracle = json.loads(baseline.read_text())
    expected = {seat: 'active', deep: 'batch'}
    for metric in ('V0', 'V4', 'V5'):
        rows = oracle['validation'][metric]['rows']
        assert {r['id']: r['source'] for r in rows if r['id'] in expected and 'latest' in r['returns']} == expected, metric
    assert {r['report']: r['source'] for r in oracle['zones']['rows'] if r['report'] in expected} == expected
    with closing(db.open(converted, read_only=True)) as conn:
        library = candidates.library(conn)
    row, = (r for r in library['visible'] + library['rest'] if r['code'] == '601138')
    assert row['source'] == '年度池'


@pytest.mark.parametrize(('day', 'has_events'), [('20261107', True), ('20261113', False)])
def test_migrated_discovery_replay_and_retry_restore_public_events(converted, tmp_path, day, has_events):
    from a_share_research import db, report, research, research_queries, service

    target = tmp_path / 'retry.db'
    shutil.copyfile(converted, target)
    with closing(db.open(target)) as conn:
        key = research_queries.request_key('event-discovery', f'{day}:601138')
        original, payload = conn.execute('SELECT id,request FROM runs WHERE request_id=?', (key,)).fetchone()
        original_payload = json.loads(payload)
        assert original_payload['question']
        _, _, request = research._replay_target(conn, original)
        assert isinstance(request, report.DiscoveryScreenRun)
        assert bool(request.events) is has_events
        assert [e.model_dump() for e in request.events] == original_payload.get('events', [])
        # The first case already has two v31 retry receipts. Retry the last failure via v32.
        failed = original
        if has_events:
            for _ in range(2):
                failed, = conn.execute('SELECT id FROM runs WHERE request_id=?', (f'web-retry:{failed}',)).fetchone()
        retried = service.retry_run(conn, failed)
        intent, payload = conn.execute('SELECT intent,request FROM runs WHERE id=?', (retried,)).fetchone()
        assert json.loads(payload) == report.request_payload(request)
        assert report.stored_run_request(intent, json.loads(payload)) == request


def test_cutover_refuses_retry_cycle(frozen, tmp_path):
    data, _ = frozen
    source, target = tmp_path / 'app.db', tmp_path / 'v32.db'
    shutil.copyfile(data / 'app.db', source)
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("UPDATE runs SET request_id='web-retry:' || id WHERE request_id='owner-question'")
    result = invoke(ROOT, data, SCRIPT, '--source', source, '--target', target, '--data-dir', data)
    assert result.returncode != 0 and 'web-retry 链成环' in result.stderr
    assert not target.exists()


def test_capital_scoring_resolves_masked_scope_before_first_simulation(converted, tmp_path):
    from a_share_research import capital_scoring, db

    target = tmp_path / 'scoring.db'
    shutil.copyfile(converted, target)
    with closing(db.open(target)) as conn:
        # Pending recommendation variant: only the bound book can identify the scoring account.
        conn.execute('DELETE FROM capital_simulations')
        assert conn.execute('SELECT account_scope FROM capital_recommendations').fetchone()[0] == BROKER_SCOPE
        capital_scoring.advance_all(conn, OPENED[:10])
        row = conn.execute('SELECT account_id,error FROM capital_simulations').fetchone()
        assert tuple(row) == ('paperbook', None)


@pytest.mark.parametrize(('scope', 'error'), [('', '非空'), (' real ', '首尾'), ('78***123', '与生效政策')])
def test_cutover_refuses_invalid_or_mismatched_watermark_scope(frozen, tmp_path, scope, error):
    data, _ = frozen
    source, target = tmp_path / 'app.db', tmp_path / 'v32.db'
    shutil.copyfile(data / 'app.db', source)
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("UPDATE account_source SET watermark=json_set(watermark,'$.account_scope',?)", (scope,))
    result = invoke(ROOT, data, SCRIPT, '--source', source, '--target', target, '--data-dir', data)
    assert result.returncode != 0 and 'account_source.account_scope' in result.stderr and error in result.stderr
    assert not target.exists()


def test_cutover_uses_active_policy_scope_when_watermark_field_is_absent(frozen, tmp_path):
    from scripts import cutover_v32

    source = tmp_path / 'app.db'
    shutil.copyfile(frozen[0] / 'app.db', source)
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("UPDATE account_source SET watermark=json_remove(watermark,'$.account_scope')")
        assert cutover_v32._account_binding_v31(conn) == ('paperbook', BROKER_SCOPE)


@pytest.mark.parametrize(('damage', 'path'), [
    ('cash', 'account.cash'), ('nav', 'nav.series'), ('stop', 'account.holdings.601899.stop_loss_15'),
    ('stance', 'validation.V4'),
])
def test_verify_existing_v32_locates_single_perturbation(frozen, converted, tmp_path, damage, path):
    data, baseline = frozen
    target = tmp_path / 'damaged.db'
    shutil.copyfile(converted, target)
    with closing(sqlite3.connect(target)) as conn, conn:
        if damage == 'cash':
            conn.execute("UPDATE account_books SET projection=json_set(projection,'$.cash','7382.01')")
        elif damage == 'stop':
            # New-cycle stops are recomputed at the close. Nudge its first multiplier to move the stop by exactly 0.001.
            state, = conn.execute("SELECT snapshot FROM account_analysis_history WHERE company_key='601899'").fetchone()
            state = json.loads(state)
            pair = state['policy_baseline']['stop_loss_pct']
            pair[0] = str(Decimal(pair[0]) + Decimal('0.001') / Decimal('26.38'))
            conn.execute('DROP TRIGGER account_analysis_no_update')
            conn.execute("UPDATE account_analysis_history SET snapshot=? WHERE company_key='601899'", (json.dumps(state),))
        elif damage == 'stance':
            # Changing the frozen evidence threshold changes V4 but leaves report eligibility/V0 returns intact.
            conn.execute("UPDATE reports SET body=json_set(body, '$.stance_calc.trigger.value', 51) "
                         "WHERE json_extract(body,'$.stance_calc.action')='等证据'")
    before = sha(target)
    args = ('--source', target, '--data-dir', data, '--verify-baseline', baseline)
    if damage == 'nav':
        # The NAV isn't persisted. Perturb the v32 Decimal engine's last output at its native precision.
        result = invoke(ROOT, data, __file__, '--inject-nav-ulp', *args)
    else:
        result = invoke(ROOT, data, SCRIPT, *args)
    assert result.returncode != 0
    assert path in result.stderr + result.stdout, result.stderr + result.stdout
    assert sha(target) == before


def test_reference_cost_real_vs_decimal_precision_parity():
    from scripts import cutover_v32

    exact = Decimal('72.34025') / Decimal('9')
    as_real = str(float(exact))
    assert Decimal(as_real) != exact
    cutover_v32._same(as_real, str(exact), 'account.holdings.601600.reference_cost')
    with pytest.raises(ValueError, match='parity mismatch'):
        cutover_v32._same(as_real, str(exact + Decimal('0.001')), 'account.holdings.601600.reference_cost')
    with pytest.raises(ValueError, match='parity mismatch'):
        cutover_v32._same(as_real, str(exact), 'account.holdings.601600.stop_loss_15')


def test_uncertainty_substring_release_prints_both_evidence_ids(frozen, converted):
    data, baseline = frozen
    result = invoke(ROOT, data, SCRIPT, '--source', converted,
                    '--data-dir', data, '--verify-baseline', baseline)
    succeeded(result)
    assert 'event_id=1' in result.stderr and 'report_id=2' in result.stderr
    assert 'event_id=2' not in result.stderr


@pytest.mark.parametrize('change', ['new_open_event', 'uncited_release', 'unrelated_ready'])
def test_parity_refuses_unaudited_scan_changes(frozen, change):
    from scripts import cutover_v32

    original = json.loads(frozen[1].read_text())
    changed = deepcopy(original)
    if change == 'new_open_event':
        changed['open_events']['601138']['999'] = 'research_failed'
    elif change == 'uncited_release':
        # Event 2 has a failed run and a different announcement URL. Report 2 only cites event 1.
        del changed['open_events']['601138']['2']
        changed['resolutions']['601138']['2'] = 2
    else:
        changed['ready_set']['601138']['ready'] = True
    with pytest.raises(ValueError, match='ready_set' if change == 'unrelated_ready' else 'open_events'):
        cutover_v32._parity(original, changed)


def test_failure_with_overwrite_leaves_previous_destination_and_cold_source(frozen, converted, tmp_path):
    data, baseline = frozen
    target = tmp_path / 'published.db'
    shutil.copyfile(converted, target)
    previous, cold = sha(target), sha(data / 'app.db')
    changed = json.loads(baseline.read_text())
    changed['account']['cash'] = str(Decimal(changed['account']['cash']) + Decimal('0.01'))
    invalid = tmp_path / 'bad-baseline.json'
    invalid.write_text(json.dumps(changed), encoding='utf-8')
    result = convert(data, target, invalid, '--overwrite')
    assert result.returncode != 0 and 'account.cash' in result.stderr + result.stdout
    assert sha(target) == previous and sha(data / 'app.db') == cold
    assert not list(tmp_path.glob('*.tmp*'))


def test_active_research_credential_prevents_cutover(frozen, tmp_path):
    data, _ = frozen
    source, target = tmp_path / 'app.db', tmp_path / 'v32.db'
    shutil.copyfile(data / 'app.db', source)
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("INSERT INTO api_keys(name,token_hash,created_at,role) VALUES('archived role','test-digest',?,'research')", (AT,))
    before = sha(source)
    result = invoke(ROOT, data, SCRIPT, '--source', source, '--target', target, '--data-dir', data)
    assert result.returncode != 0 and 'research' in result.stderr + result.stdout
    assert sha(source) == before and not target.exists()


def test_one_byte_below_required_disk_space_refuses_before_writing(frozen, tmp_path):
    data, _ = frozen
    source, target = data / 'app.db', tmp_path / 'v32.db'
    before = sha(source)
    result = invoke(ROOT, data, __file__, '--inject-disk-full', '--source', source, '--target', target, '--data-dir', data)
    message = result.stderr + result.stdout
    assert result.returncode != 0 and any(word in message.lower() for word in ('空间', 'disk', 'space')), message
    assert sha(source) == before and not target.exists() and not list(tmp_path.glob('*.tmp*'))


def test_cold_v31_export_includes_committed_wal_without_creating_source_shm(archive, frozen, tmp_path):
    data, _ = frozen
    working = tmp_path / 'writer.db'
    cold = tmp_path / 'cold'
    cold.mkdir()
    shutil.copyfile(data / 'app.db', working)
    with closing(sqlite3.connect(working, isolation_level=None)) as conn:
        assert conn.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute("UPDATE reports SET body=json_set(body,'$.stance_calc.trigger.value',51) WHERE id=1")
        # Copy only the database and its committed WAL while the writer is open;
        # closing the last writer first would checkpoint it and defeat the regression.
        shutil.copyfile(working, cold / 'app.db')
        shutil.copyfile(Path(str(working) + '-wal'), cold / 'app.db-wal')
    # An immutable reader on the base file ignores the WAL. Establish this old value
    # independently so a converter that silently skipped the WAL cannot pass.
    source = cold / 'app.db'
    with closing(sqlite3.connect(source.as_uri() + '?immutable=1', uri=True)) as conn:
        assert conn.execute("SELECT body ->> '$.stance_calc.trigger.value' FROM reports WHERE id=1").fetchone() == (50,)
    shutil.copyfile(data / 'tushare_cache.db', cold / 'tushare_cache.db')
    before = cold_files(cold)
    exported = tmp_path / 'cold.json'
    succeeded(invoke(archive, cold, SCRIPT, '--export-baseline', exported, '--source', source, '--data-dir', cold))
    actual = json.loads(exported.read_text())
    assert [r['trigger']['value'] for r in actual['validation']['V4']['rows'] if r['id'] == 1] == [51]
    assert cold_files(cold) == before and not (cold / 'app.db-shm').exists()


def test_online_migrate_rejects_full_v31_database_without_changing_it(frozen, tmp_path):
    from a_share_research import db

    source = tmp_path / 'app.db'
    shutil.copyfile(frozen[0] / 'app.db', source)
    before = sha(source)
    with closing(sqlite3.connect(source)) as conn, pytest.raises(RuntimeError, match=r'cutover_v32\.py'):
        db.migrate(conn)
    assert sha(source) == before


def injected_cli(fault, args):
    from unittest.mock import patch

    if fault == '--inject-nav-ulp':
        from a_share_research.core import account_nav
        native = account_nav.series

        def plus_one_ulp(days):
            rows = native(days)
            rows[-1]['nav'] = rows[-1]['nav'].next_plus(Context(prec=34))
            return rows

        changed = patch.object(account_nav, 'series', plus_one_ulp)
    else:
        assert fault == '--inject-disk-full'
        source = Path(args[args.index('--source') + 1])
        usage = shutil.disk_usage(source.parent)._replace(free=3 * source.stat().st_size - 1)
        changed = patch.object(shutil, 'disk_usage', return_value=usage)
    sys.argv = [str(SCRIPT), *args]
    with changed:
        runpy.run_path(str(SCRIPT), run_name='__main__')


if __name__ == '__main__':
    if sys.argv[1] == '--seed-v31':
        seed_v31(Path(sys.argv[2]))
    else:
        injected_cli(sys.argv[1], sys.argv[2:])
