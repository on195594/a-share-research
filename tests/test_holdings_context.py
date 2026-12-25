"""Holdings-aware research (contract 12): gates, frozen snapshots and isolation from blind research.

Reports are the captured continuation records; a holdings-aware report is a marked copy of a real one
(only its run request gains holdings_context and a snapshot), never invented company data.
"""
import json
from pathlib import Path

import pytest

from a_share_research.workspace import evidence_files
from a_share_research import db, holdings_context, reading, research, research_queries, service
from a_share_research.research_tools import research_methods
from support import offline_scoring

offline = offline_scoring.load()

DATA = Path(__file__).with_name('data')
SNAPSHOT = {'code': '603606', 'frozen_at': '2026-11-26T10:00:00+08:00', 'status': 'unheld',
            'account': {'account_id': 'a', 'version': 3, 'source_updated_at': '2026-11-25T15:00:00+08:00'},
            'policy_gaps': []}


def _aware_copy(conn, report_id: int, created_at: str, snapshot=SNAPSHOT) -> int:
    """Marked variant: the same reviewed report, accepted later as holdings-aware research."""
    run_id = conn.execute('SELECT run_id FROM reports WHERE id=?', (report_id,)).fetchone()[0]

    def copy(table, row_id, changes):
        stored = [c[1] for c in conn.execute(f'PRAGMA table_xinfo({table})') if c[6] == 0 and c[1] != 'id']
        row = dict(conn.execute(f'SELECT {",".join(stored)} FROM {table} WHERE id=?', (row_id,)).fetchone()) | changes
        return conn.execute(f'INSERT INTO {table}({",".join(row)}) VALUES ({",".join("?" * len(row))})',
                            list(row.values())).lastrowid

    request = json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (run_id,)).fetchone()[0] or '{}') or {}
    new_run = copy('runs', run_id, {'request_id': None, 'created_at': created_at, 'replay_of': None,
                                    'request': json.dumps(request | {'holdings_context': True,
                                                                     'holdings_snapshot': snapshot})})
    return copy('reports', report_id, {'run_id': new_run, 'created_at': created_at})


def _latest_blind(conn, code):
    return conn.execute(research_queries.LATEST_FORMAL_REPORT_ID, (code,)).fetchone()[0]


# ---------- permission gates ----------


# ---------- snapshot freezing ----------


def test_snapshot_is_frozen_once_per_request_and_inherited_by_retries(conn):
    run_id = service.submit(conn, '603606', 'aware', holdings_context=True)
    saved = conn.execute('SELECT created_at, request FROM runs WHERE id=?', (run_id,)).fetchone()
    request = json.loads(saved['request'])
    snapshot = request['holdings_snapshot']
    assert snapshot['frozen_at'] == saved['created_at'] and snapshot['status'] == 'unverified' and snapshot['reason']
    # Same intent returns the original run and snapshot; a different question or mode conflicts.
    assert service.submit(conn, '603606', 'aware', holdings_context=True) == run_id
    for change in ({'question': '新问题', 'holdings_context': True}, {}):
        with pytest.raises(service.RequestError) as error:
            service.submit(conn, '603606', 'aware', **change)
        assert error.value.status == 409
    assert conn.execute('SELECT request FROM runs WHERE id=?', (run_id,)).fetchone()[0] == saved['request']
    # The relational intent suffices for an ordinary blind request.
    blind = service.submit(conn, '603606', 'blind')
    assert json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (blind,)).fetchone()[0]) == {}
    with pytest.raises(service.RequestError):
        service.submit(conn, '603606', 'blind-with-snapshot', holdings_snapshot=snapshot)

    db.update_run(conn, run_id, status='failed')
    retried = service.retry_run(conn, run_id)
    assert json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (retried,)).fetchone()[0]) == request


def test_held_unheld_and_unverified_come_from_stored_ledger_records(bound_book):
    _, conn, _, _, _ = bound_book
    frozen_at = db.now()
    held = holdings_context.freeze(conn, '600001', frozen_at=frozen_at)
    unheld = holdings_context.freeze(conn, '603606', frozen_at=frozen_at)
    assert held['status'] == 'held' and unheld['status'] == 'unheld'
    assert held['account'] == unheld['account'] and held['account']['account_id'] == 'a'
    position = held['position']
    assert {'shares', 'cost_price', 'buy_date', 'holding_days', 'theses'} <= position.keys()
    assert all({'version', 'l1', 'l2'} <= thesis.keys() for thesis in position['theses'])
    # No stored close or verified total-asset record: the weight is a recorded gap, not an estimate.
    assert held['weight']['weight_pct'] is None and held['weight']['reason']
    assert any(gap.startswith('仓位权重缺失') for gap in held['gaps'])
    conn.execute("UPDATE account_books SET is_bound=0 WHERE is_bound=1")
    assert holdings_context.freeze(conn, '600001', frozen_at=frozen_at)['status'] == 'unverified'


def test_snapshot_renders_for_research_without_account_identity_and_saves_snapshot(conn):
    from support.reports import MATERIAL, load_material
    from copy import deepcopy

    blind = deepcopy(MATERIAL)
    aware = deepcopy(MATERIAL)
    held = {'code': '603606', 'frozen_at': '2026-11-26T10:00:00+08:00', 'status': 'held',
            'account': {'account_id': 'secret-account', 'version': 9, 'source_updated_at': 'x'},
            'position': {'cycle_id': 'c1', 'name': '东方电缆', 'shares': 300, 'cost_price': '38.5',
                         'buy_date': '2026-06-02', 'holding_days': 177, 'revision_version': 4,
                         'theses': [{'version': 2, 'l1': '海缆订单', 'l2': '毛利率', 'created_at': '2026-06-02'}]},
            'monitor': None, 'weight': {'weight_pct': None, 'reason': '没有已核实的账户总资产记录',
                                        'total_assets': None, 'close': 41.0, 'close_date': '2026-11-25'},
            'gaps': ['本次持仓周期暂无可引用的监控评估']}
    aware.extra |= {'holdings_context': True, 'holdings_snapshot': held}
    block = evidence_files(aware)['company.md']
    assert block.startswith(evidence_files(blind)['company.md'])
    assert '知仓研究' not in evidence_files(blind)['company.md'] and '知仓研究' in block
    assert '海缆订单' in block and '受理时在仓' in block
    # The evidence file states facts; how to use them is task instruction (see the prompt test below).
    assert '逐条检验' not in block and '与持仓成本、买入日期、持有天数和仓位无关' not in block
    for field in ('frozen_at', 'cost_price', 'holding_days', 'weight_pct', 'buy_date', 'shares', 'monitor', 'created_at'):
        assert field not in block
    assert 'secret-account' not in block and 'revision_version' not in block
    assert aware.snapshot() != blind.snapshot() and 'sha256' not in aware.snapshot()

    run_id = db.create_run(conn, aware.code, status='failed')
    db.save_material(conn, run_id, aware.snapshot())
    saved = json.loads(conn.execute('SELECT material FROM runs WHERE id=?', (run_id,)).fetchone()[0])
    restored = load_material(saved)
    assert saved == json.loads(json.dumps(aware.snapshot()))
    assert restored.extra['holdings_snapshot'] == held and evidence_files(restored)['company.md'] == block


@pytest.mark.parametrize('status, fact', [
    ('held', '受理时在仓。'),
    ('unheld', '受理时未持有本公司。'),
    ('unverified', '受理时持仓状态未能核实。'),
])
def test_holdings_task_reaches_author_and_reviewer_from_one_instruction(status, fact, monkeypatch):
    from copy import deepcopy
    from jinja2 import ChoiceLoader, DictLoader
    from a_share_research import prompts, research_mcp
    from a_share_research.workspace import Submission
    from support.reports import MATERIAL

    submission = Submission('待审正文', '{}', '0' * 64)

    def stages(material):
        return (research_mcp.author_prompt(material),
                research_mcp.review_prompt(material, submission, draft={}, doubts=[]),
                # A fresh runner after interruption can start with the follow-up rather than the initial review.
                research_mcp.review_prompt(material, submission, draft={}, doubts=[], previous=[]))

    blind = deepcopy(MATERIAL)
    aware = deepcopy(MATERIAL)
    aware.extra |= {'holdings_context': True, 'holdings_snapshot': SNAPSHOT | {'status': status}}
    company = evidence_files(aware)['company.md']
    rule = prompts.render_prompt('research/holdings_task.j2', holdings=status).strip()
    assert rule and fact in company and rule not in company
    original, unseen = stages(aware), stages(blind)
    loader = ChoiceLoader([DictLoader({'research/holdings_task.j2': '替换：{{ holdings }}'}), prompts._ENV.loader])
    monkeypatch.setattr(prompts, '_ENV', prompts._ENV.overlay(loader=loader))
    for before, after, blind_stage in zip(original, stages(aware), unseen, strict=True):
        assert before['system_prompt'] == after['system_prompt'] == blind_stage['system_prompt']
        assert rule in before['prompt'] and rule not in blind_stage['prompt']
        assert rule not in after['prompt'] and f'替换：{status}' in after['prompt']
    assert stages(blind) == unseen and evidence_files(aware)['company.md'] == company


# ---------- isolation of blind research ----------

def test_blind_inputs_and_readers_never_use_a_holdings_report(conn):
    blind = _latest_blind(conn, '603606')
    text = reading.report(conn, blind)['body']
    aware = _aware_copy(conn, blind, '2026-11-26T10:00:00+08:00')

    assert _latest_blind(conn, '603606') == blind
    assert research_queries.company_card(conn, '603606')['report_id'] == blind
    assert research._prior_report(conn, '603606', 10 ** 6)['report_id'] == blind
    assert research._prior_report(conn, '603606', 10 ** 6, holdings=True)['report_id'] == aware
    assert reading.latest_reports(conn, codes=['603606'])[0]['id'] == blind
    phrase = json.loads(text)['risks'][0]['text'][:12]
    hits, _ = reading.search_items(conn, phrase, code='603606', history=True)
    assert hits and aware not in {hit['report_id'] for hit in hits}
    # The company page lists both, labelled; the blind card and default head stay blind.
    modes = {row['id']: row['input_mode'] for row in reading.stock_reports(conn, '603606')}
    assert modes[aware] == 'holdings_context' and modes[blind] == 'blind'
    view = service.report_view(conn, aware)
    assert view['input_mode'] == 'holdings_context' and view['holdings_snapshot']['status'] == 'unheld'
    assert service.report_view(conn, blind)['holdings_snapshot'] is None


def test_blind_never_descends_from_holdings(conn):
    blind = _latest_blind(conn, '603606')
    aware = _aware_copy(conn, blind, '2026-11-26T10:00:00+08:00')
    with pytest.raises(service.RequestError) as error:
        service.submit(conn, '603606', 'blind-child', parent_report_id=aware, question='追问')
    assert error.value.status == 409
    # A holdings-aware follow-up may build on blind research; it projects only public request fields.
    child = service.submit(conn, '603606', 'aware-child', parent_report_id=blind, holdings_context=True, question='追问')
    assert json.loads(conn.execute('SELECT request FROM runs WHERE id=?', (child,)).fetchone()[0])['holdings_context']
    context = research._research_context(conn, '603606', aware, holdings=True)
    assert context[0]['report_id'] == aware
    assert 'request' not in context[0]


def test_personal_trades_and_capital_do_not_enter_blind_questions(conn):
    for text in ('我刚卖出长江电力', '我有约 20 万元现金', '我有10万元本金', '拟用3万元建首仓', '我的持仓成本是多少'):
        with pytest.raises(service.RequestError, match='个人资金'):
            service.submit(conn, '603606', 'reject', question=text)
    assert conn.execute("SELECT 1 FROM runs WHERE request_id='reject'").fetchone() is None
    assert service.submit(conn, '603606', 'normal', question='公司持有10万元现金，成本如何影响股东回报？')
    assert service.submit(conn, '603606', 'hypothesis', question='假如我买入，盈利下滑会怎样影响回报？')
    assert service.submit(conn, '603606', 'private', question='我的持仓论点还成立吗？',
                          holdings_context=True, holdings_snapshot=SNAPSHOT)


def test_holdings_corrections_neither_join_nor_retire_blind_methods(tmp_path):
    captured = json.loads((DATA / 'research-methods.json').read_text())['reports']
    conn = db.migrate_database(tmp_path / 'app.db')
    for row in captured:
        conn.execute("INSERT INTO runs(id,code,status,created_at,intent,request) VALUES (?,?,?,?,'feedback',?)",
                     (row['run_id'], row['code'], 'done', row['created_at'], json.dumps(row['request'])))
        conn.execute('INSERT INTO reports(id,run_id,code,period,passed,body,created_at) VALUES (?,?,?,?,?,?,?)',
                     (row['id'], row['run_id'], row['code'], row['period'], row['passed'],
                      json.dumps(row['body']), row['created_at']))
    keys = lambda: {(r['report_id'], r['location']) for r in research_methods(conn, '现金流 口径')}
    assert (12, 'methods[0]') in keys() and (11, 'methods[0]') not in keys()
    # Marked variant: the reviewed correction (run 18) was accepted as holdings-aware research.
    conn.execute("UPDATE runs SET request=json_set(request, '$.holdings_context', json('true')) WHERE id=18")
    assert (12, 'methods[0]') not in keys() and (11, 'methods[0]') in keys()
    blind_context = research._research_context(conn, '600519.SH', None)
    assert 12 not in {entry['report_id'] for entry in blind_context}
    assert 12 in {entry['report_id'] for entry in research._research_context(conn, '600519.SH', None, holdings=True)}
    conn.close()


# ---------- scoring ----------


def test_submitted_holdings_memo_uses_only_accepted_snapshot_and_stays_out_of_blind_search(conn, monkeypatch):
    from copy import deepcopy
    from support import memos
    from support.reports import MATERIAL

    before = _latest_blind(conn, "600519")
    run = service.submit(conn, "600519", "memo-held", holdings_context=True, question="持仓假设还成立吗？")
    frozen = json.loads(conn.execute("SELECT request FROM runs WHERE id=?", (run,)).fetchone()[0])["holdings_snapshot"]
    monkeypatch.setattr(research, "gather", lambda code: deepcopy(MATERIAL))
    monkeypatch.setattr(holdings_context, "freeze", lambda *args, **kwargs: pytest.fail("no account reread"))
    marker = "仅知仓可见的假设复查"

    def reviewed(session):
        assert session.material.extra["holdings_snapshot"] == frozen
        for role in (session.workspace.author, session.workspace.review):
            text = (role / "company.md").read_text()
            assert "知仓研究" in text and "持仓状态未能核实" in text and "frozen_at" not in text
        memos.reviewed(session, memos.TEXT.replace("现金流波动", marker))

    monkeypatch.setattr(research.runner_process, "run_research", reviewed)
    research.execute(conn, run)
    report_id = conn.execute("SELECT id FROM reports WHERE run_id=? AND passed=1", (run,)).fetchone()[0]
    view = service.report_view(conn, report_id)
    assert view["input_mode"] == "holdings_context" and marker in view["report"]["memo"]
    assert _latest_blind(conn, "600519") == before
    assert not reading.search_items(conn, marker, section="memo", history=True)[0]
    assert research._prior_report(conn, "600519", run + 1)["report_id"] == before
    assert research._prior_report(conn, "600519", run + 1, holdings=True)["report_id"] == report_id
