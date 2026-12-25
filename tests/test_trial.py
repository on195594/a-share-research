"""The trial command must touch only its own copy and repeat a decided close from a clean start."""
import importlib.util
from pathlib import Path

import pytest

from a_share_research import announcement_labels, api_keys, capital_scoring, companies, db, runner_process, worker
from a_share_research.industry import industry_cache_path
from test_capital_decide import KEEP, account, scripted  # noqa: F401


@pytest.fixture
def trial():
    spec = importlib.util.spec_from_file_location('trial_script', Path(__file__).resolve().parents[1] / 'scripts/trial.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_trial_reads_the_source_and_works_in_a_new_copy(trial, backup_source, tmp_path, monkeypatch):
    source = tmp_path / 'source/app.db'
    source.with_name('models.json').write_text('{"live": 1}')
    for name in ('DATA_DIR', 'EVAL_REPORT_DIR', 'REPORT_RC_DAILY_BUDGET', 'GIT_COMMIT'):
        monkeypatch.setenv(name, 'before')
    data = tmp_path / 'trial/data'
    with pytest.raises(RuntimeError, match='隔离'):
        trial.prepare('announcement', source, data, None)
    assert not data.exists()

    monkeypatch.setattr(db, 'DATA', data)
    trial.prepare('announcement', source, data, None)
    assert (data / 'models.json').read_text() == '{"live": 1}'
    with db.migrate_database(data / 'app.db') as conn:
        conn.execute("UPDATE runs SET status='queued'")
        conn.execute("INSERT INTO scans(id, requested_at, status) VALUES (1, '2026-12-01', 'done')")
        conn.execute("""INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action)
                        VALUES (1,'600000','k','关于计提资产减值准备的公告','2026-12-01','u','major_risk',2,'2026-12-01','deferred')""")
    monkeypatch.setattr(announcement_labels, 'label', lambda scan, titles, record, *, active_profile: ['impairment'])
    (data / 'models.json').unlink()
    outcome = trial.run('announcement', None)
    assert outcome['status'] == 'done' and outcome['wording'] and outcome['result'][0]['recorded_severity'] == 2
    with db.migrate_database(data / 'app.db') as conn:
        assert {row[0] for row in conn.execute('SELECT status FROM runs')} == {'failed'}
    with db.open(source, read_only=True) as conn:
        assert not conn.execute("SELECT 1 FROM runs WHERE status IN ('queued','failed')").fetchone()
        assert not conn.execute('SELECT 1 FROM scan_events').fetchone()


def test_capital_trial_needs_the_industry_map_that_lets_it_open_a_position(trial, backup_source, tmp_path, monkeypatch):
    source = tmp_path / 'source/app.db'
    for name in ('DATA_DIR', 'EVAL_REPORT_DIR', 'REPORT_RC_DAILY_BUDGET', 'GIT_COMMIT'):
        monkeypatch.setenv(name, 'before')
    monkeypatch.setattr(db, 'DATA', tmp_path / 'without')
    with pytest.raises(RuntimeError, match='行业映射'):
        trial.prepare('capital', source, tmp_path / 'without', None)
    assert not (tmp_path / 'without').exists()
    live = industry_cache_path(source.parent)
    live.parent.mkdir(parents=True)
    live.write_text('{"map": 1}')
    monkeypatch.setattr(db, 'DATA', tmp_path / 'with')
    trial.prepare('capital', source, tmp_path / 'with', None)
    assert industry_cache_path(tmp_path / 'with').read_text() == '{"map": 1}'


def test_capital_trial_repeats_a_decided_close_without_seeing_that_decision(trial, account, monkeypatch):  # noqa: F811
    ctx, _ = account
    conn = ctx.connection
    monkeypatch.setattr(capital_scoring, 'tick', lambda *a, **kw: None)
    scripted(monkeypatch, [KEEP])
    first = trial._capital(conn, None)
    assert first['status'] == 'done', first['error']
    shown = []
    respond = runner_process.run_fast
    monkeypatch.setattr(runner_process, 'run_fast', lambda s: (shown.append(s.material['replaces']), respond(s)))
    second = trial._capital(conn, None)
    assert second['status'] == 'done' and second['result']['proposal']['decision'] == 'keep'
    assert conn.execute('SELECT count(*) FROM capital_recommendations').fetchone()[0] == 1
    assert shown == [None]
    with pytest.raises(db.sqlite3.IntegrityError, match='append-only'):
        conn.execute('DELETE FROM capital_recommendations')


def test_research_trial_reports_the_run_it_requested(trial, conn, monkeypatch):
    api_keys.create(conn, 'trial-owner', role='owner')
    monkeypatch.setattr(companies, 'company', lambda code: {'code': '600000.SH', 'zwjc': '示例股份'})
    monkeypatch.setattr(worker, 'run_once', lambda conn, lane: conn.execute(
        "UPDATE runs SET status='failed', error='停在这里' WHERE status='queued'"))
    outcome = trial._research(conn, '600000', independent=True)
    assert conn.execute("SELECT intent FROM runs WHERE id=?", (outcome['task_id'],)).fetchone()[0] == 'blind_second_check'
    assert (outcome['status'], outcome['error'], outcome['result']) == ('failed', '停在这里', None)
