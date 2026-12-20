"""Tests for scripts/stability.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from a_share_research import db


def _load():
    path = Path(__file__).resolve().parents[1] / 'scripts' / 'stability.py'
    spec = importlib.util.spec_from_file_location('stability_script', path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _insert(conn, run_id: int, code: str, *, passed: int = 1, created_at: str = '2026-11-19T10:00:00+08:00',
            action: str = '等价格', hurdle: float | None = 7.4, replay_of: int | None = None,
            model: str = 'gpt-6.2-sol') -> None:
    conn.execute(
        "INSERT INTO runs (id, code, name, kind, status, intent, request, created_at)"
        " VALUES (?, ?, '中国铝业', 'research', ?, 'user_question', '{}', ?)",
        (run_id, code, 'done' if passed else 'failed', created_at),
    )
    conn.execute(
        "INSERT INTO calls (id, run_id, step, created_at, identity) VALUES (?, ?, 'explore', ?, ?)",
        (run_id, run_id, created_at, json.dumps({'actual': {'model': model}})),
    )
    body: dict = {
        'period': '2026-09-30',
        'stance': {'action': action, 'text': '', 'cites': []},
        'stance_calc': {'action': action, **({'price': hurdle} if hurdle is not None else {})},
        'valuation_calc': {'close': 7.8, 'v2': SAMPLES[116]['valuation_calc']['v2'] | {'support_below': hurdle}},
    }
    if replay_of is not None:
        body['replay_of'] = replay_of
    conn.execute(
        "INSERT INTO reports (id, run_id, code, name, period, passed, verdict, created_at, body) "
        "VALUES (?, ?, ?, '中国铝业', '2026-09-30', ?, '值得继续研究', ?, ?)",
        (run_id, run_id, code, passed, created_at, json.dumps(body, ensure_ascii=False)),
    )


def test_spread_ignores_non_positive_and_non_finite_values():
    stability = _load()
    assert stability.spread([]) == {'n': 0}
    assert stability.spread([0, -1.5, float('nan'), float('inf'), True, None]) == {'n': 0}
    assert stability.spread([0, 6.58, 7.44, 7.69]) == {
        'n': 3, 'min': 6.58, 'max': 7.69, 'median': 7.44, 'range_pct': 14.9,
    }


def test_observed_excludes_unpassed_and_replay_reports(tmp_path):
    stability = _load()
    database = tmp_path / 'app.db'
    conn = db.migrate_database(database)
    _insert(conn, 1, '601600.SH', passed=1, action='现在分批', hurdle=8.5)
    _insert(conn, 2, '601600.SH', passed=0, action='回避', hurdle=1.0)
    _insert(conn, 3, '601600.SH', passed=1, action='回避', hurdle=2.0, replay_of=1)
    _insert(conn, 4, '601600.SH', passed=1, action='等价格', hurdle=7.5)
    conn.commit()
    conn.close()

    with stability.connect(database) as ro:
        result = stability.observed(ro, '2026-11-01', None)

    assert result['summary'] == {'companies': 1, 'groups': 1, 'with_flip': 1, 'median_range_pct': 12.5}
    group = result['groups'][0]
    assert [item['report'] for item in group['reports']] == [1, 4]
    assert group['flips'] == 1
    assert group['hurdle'] == {'n': 2, 'min': 7.5, 'max': 8.5, 'median': 8.0, 'range_pct': 12.5}


def test_observed_counts_independent_companies_across_suffixes_and_periods(tmp_path):
    stability = _load()
    database = tmp_path / 'app.db'
    conn = db.migrate_database(database)
    _insert(conn, 1, '601600.SH', action='现在分批', hurdle=8.5)
    _insert(conn, 2, '601600', action='等价格', hurdle=7.5)  # Suffix-free code of the same company.
    _insert(conn, 3, '601600.SH', hurdle=7.0)
    _insert(conn, 4, '601600.SH', hurdle=7.2)
    conn.execute("UPDATE reports SET body=json_set(body, '$.period', '2026-06-30') WHERE id IN (3, 4)")
    conn.commit()
    conn.close()

    with stability.connect(database) as ro:
        result = stability.observed(ro, '2026-11-01', '601600')
    # Two financial periods are two rerun groups of one independent company.
    assert (result['summary']['companies'], result['summary']['groups'], result['summary']['with_flip']) == (1, 2, 1)
    assert {(g['code'], g['period']) for g in result['groups']} == {('601600', '2026-09-30'), ('601600', '2026-06-30')}


# Active experiments use real same-day reruns (stance-flip-samples-20261107.json: production reports on
# 2026-11-05, one close per company). Marked variants: the real 603606 report-37 document and financial
# table stand in as the start material (the samples kept only stance and valuation), and run statuses,
# missing ids, priors, dates, the unpassed body and the not-priced body are constructed.
SAMPLES = {s['report_id']: s for s in json.loads(
    (Path(__file__).parent / 'data' / 'stance-flip-samples-20261107.json').read_text())}
REQUEST = {'question': '', 'feedback': None, 'parent_report_id': None}


def _trial(conn, run_id: int, sample: dict, *, status='done', passed=1, verdict=None, body=None, app='a' * 64,
           prior: int | None = 37, market_date: str | None = None) -> None:
    from support.valuation import BODY

    identity = {'application_sha256': app} | ({'failure': {'category': 'model_error'}} if status == 'failed' else {})
    conn.execute('INSERT INTO runs (id, code, kind, status, intent, request, created_at, identity, material) '
                 "VALUES (?, ?, 'research', ?, 'user_question', ?, '2026-11-05T16:00:00+08:00', ?, NULL)",
                 (run_id, sample['code'], status, json.dumps(REQUEST), json.dumps(identity)))
    if status != 'done':
        return
    base: dict = {
        'market_date': market_date or sample['valuation_calc']['as_of'],
        'question': '上次研究的风险与检查点现在怎样？',
        'table': [],
    }
    if sample['code'][:6] == BODY['document']['code'][:6]:
        base |= {'document': BODY['document'], 'table': BODY['table']}
    default_body = {
        'period': '2026-09-30',
        'stance': {'action': sample['action'], 'text': '', 'cites': []},
        'valuation_calc': sample['valuation_calc'],
        **({'prior': {'report_id': prior, 'period': '2026-06-30'}} if prior else {}),
    }
    stored = base | (body if body is not None else default_body)
    conn.execute("INSERT INTO reports (id, run_id, code, period, passed, verdict, created_at, body) "
                 "VALUES (?, ?, ?, '2026-09-30', ?, ?, '2026-11-05T17:00:00+08:00', ?)",
                 (run_id, run_id, sample['code'], passed, verdict, json.dumps(stored, ensure_ascii=False)))


def test_experiment_counts_only_listed_runs_with_every_outcome(tmp_path):
    stability = _load()
    database = tmp_path / 'copy.db'
    conn = db.migrate_database(database)
    for report_id in (116, 125, 132, 118, 127, 134):
        _trial(conn, report_id, SAMPLES[report_id])
    _trial(conn, 117, SAMPLES[117])  # A real rerun of the same day that is not part of this group.
    _trial(conn, 9001, SAMPLES[116], status='failed')
    unpriced = {'rule': 'valuation-v1', 'not_priced': True, 'as_of': '2026-11-05', 'close': 41.0}
    _trial(conn, 9003, SAMPLES[116], body={'period': '2026-09-30', 'stance': {'action': '回避', 'text': '', 'cites': []},
                                           'valuation_calc': unpriced, 'prior': {'report_id': 37, 'period': '2026-06-30'}})
    _trial(conn, 9004, SAMPLES[118], passed=0, body={'period': '2026-09-30', 'failure': {'stage': 'check', 'category': 'citation_calculation'}})
    _trial(conn, 9005, SAMPLES[118], status='running')
    conn.commit()
    conn.close()
    runs = [116, 125, 132, 9001, 9002, 9003, 118, 127, 134, 9004, 9005]

    result = stability.experiment([(database, run) for run in runs], 'new')
    summary = result['summary']
    assert [r['run'] for r in result['runs']] == runs and 117 not in {r['report'] for r in result['runs']}
    assert summary['outcomes'] == {'priced': 6, 'not_priced': 1, 'unpassed': 1, 'failed': 1, 'unfinished': 1, 'missing': 1}
    assert (summary['label'], summary['requested'], summary['companies'], summary['unassigned']) == ('new', 11, 2, [9002])
    cable, catl = result['companies']
    assert (cable['code'], catl['code']) == ('603606', '300750')
    assert cable['outcomes'] == {'priced': 3, 'not_priced': 1, 'failed': 1}
    assert cable['actions'] == {'现在分批': 1, '等价格': 2, '回避': 1} and cable['agreement'] == 0.167
    assert cable['hurdle'] == stability.spread([SAMPLES[r]['valuation_calc']['v2']['support_below'] for r in (116, 125, 132)])
    assert cable['hurdle']['n'] == 3 and catl['hurdle']['n'] == 3
    assert next(r for r in result['runs'] if r['run'] == 9001)['reason'] == 'model_error'
    # Failed runs stay in outcomes. Only observations with an action contribute to stability.
    assert cable['controls']['market.close'] == {'values': [41.0], 'unknown': 0, 'same': True}
    assert cable['controlled'] and not catl['controlled']
    assert 'material.document' in summary['uncontrolled']['300750']
    assert cable['controls']['prior.report']['values'] == ['prior 37']
    assert summary['configs'] == [{'application_sha256': 'a' * 64, 'author': None, 'contract': None,
                                   'explore_model': None, 'reviewer': None, 'code_commit': None, 'profile_sha256': '未记录'}] and not summary['mixed_config']
    assert (summary['compared'], summary['median_agreement']) == (1, 0.167)


def test_experiment_flags_chained_priors_and_reads_one_copy_per_repeat(tmp_path):
    stability = _load()
    chained = tmp_path / 'one-copy.db'
    conn = db.migrate_database(chained)
    # Repeats in one copy: each run takes the previous repeat as its prior; the last also ran a day later.
    _trial(conn, 124, SAMPLES[124], prior=116)
    _trial(conn, 133, SAMPLES[133], prior=124, market_date='2026-11-06')
    conn.commit()
    conn.close()
    result = stability.experiment([(chained, 124), (chained, 133)], 'old')
    assert result['summary']['uncontrolled'] == {'603606': ['market.date', 'prior.report']}

    copies = []
    for name, report_id in (('a', 124), ('b', 133)):
        copies.append(tmp_path / f'{name}.db')
        conn = db.migrate_database(copies[-1])
        _trial(conn, 500, SAMPLES[report_id], app='b' * 64)  # Same run id in each production copy.
        conn.commit()
        conn.close()
    tokens = [f'{path}:500' for path in copies]
    separate = stability.experiment([stability.parse_target(t, chained) for t in tokens], 'old')
    assert separate['summary']['uncontrolled'] == {} and separate['summary']['companies'] == 1
    assert separate['companies'][0]['actions'] == {'等价格': 1, '现在分批': 1}
    # Old and new configurations are separate calls; their identities never merge.
    assert separate['summary']['configs'][0]['application_sha256'] == 'b' * 64
    with pytest.raises(ValueError, match='重复'):
        stability.experiment([(copies[0], 500), (copies[0], 500)])
    for bad in ('x', '0', ':5', 'a.db:'):
        with pytest.raises(ValueError):
            stability.parse_target(bad, chained)


def test_cli_keeps_modes_apart(tmp_path, capsys):
    stability = _load()
    database = tmp_path / 'copy.db'
    conn = db.migrate_database(database)
    _trial(conn, 116, SAMPLES[116])
    conn.commit()
    conn.close()
    assert stability.main(['--db', str(database), '--runs', '116', '9002', '--label', 'new']) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed['summary']['outcomes'] == {'priced': 1, 'missing': 1}
    for argv in (['--runs', '116', '--since', '2026-11-01'], ['--runs', '116', '--code', '603606'], ['--label', 'new'],
                 ['--runs', str(tmp_path / 'absent.db') + ':1']):
        with pytest.raises(SystemExit):
            stability.main(['--db', str(database), *argv])

def test_profiles_separate_same_company_trials_including_failed_runs(tmp_path):
    from a_share_research.model_profile import load_active, run_identity
    default_sha256 = load_active().sha256

    database = tmp_path / 'profiles.db'
    conn = db.migrate_database(database)
    for run in (116, 125, 132):
        _trial(conn, run, SAMPLES[run])
    _trial(conn, 9001, SAMPLES[116], status='failed')
    # Only the profile metadata changes on these captured same-day trials.
    conn.execute("UPDATE runs SET identity=json_patch(identity, ?) WHERE id IN (125, 132, 9001)",
                 (json.dumps(run_identity(21)),))
    conn.commit()
    natural = _load().observed(conn, '2026-11-01', None)
    conn.close()
    group, = natural['groups']
    assert group['profile_sha256'] == default_sha256 and [r['report'] for r in group['reports']] == [125, 132]
    result = _load().experiment([(database, r) for r in (116, 125, 132, 9001)])
    older, newer = result['profiles']
    assert result['summary']['companies'] == 1 and result['summary']['mixed_config']
    assert older['profile_sha256'] == '未记录' and older['median_agreement'] is None
    assert newer['profile_sha256'] == default_sha256 and newer['outcomes'] == {'priced': 2, 'failed': 1}
    assert newer['median_agreement'] == 1


@pytest.mark.parametrize('role', ['author', 'reviewer'])
def test_research_roles_not_full_profile_partition_stability(tmp_path, role):
    from a_share_research.model_profile import run_identity

    path = tmp_path / 'profiles.db'
    stability = _load()
    conn = db.migrate_database(path)
    for run in range(1, 5):
        _trial(conn, run, SAMPLES[116])
        identity = run_identity(21) | {'profile_sha256': str(run) * 64}
        if run >= 3:
            identity[role]['model'] = 'different'
        conn.execute('UPDATE runs SET identity=? WHERE id=?', (json.dumps(identity), run))
    conn.commit()
    observed = stability.observed(conn, '', None)
    conn.close()
    active = stability.experiment([(path, i) for i in range(1, 5)])
    for groups in (observed['profiles'], observed['groups'], active['profiles'], active['companies']):
        assert [g['profile_sha256s'] for g in groups] == [['1' * 64, '2' * 64], ['3' * 64, '4' * 64]]
        assert all(g['profile_sha256'] is None for g in groups)
    assert [group['runs'] for group in active['companies']] == [[1, 2], [3, 4]]
    assert all(not p['mixed_config'] for p in active['profiles'])


def test_stability_uses_visible_snapshot_and_forecast_express_anchors():
    from a_share_research import disclosure_checks, material

    stability = _load()
    capture = json.loads((Path(__file__).parent / 'data' / 'disclosure-checks.json').read_text())['tushare']
    snapshot = {'status': 'unheld', 'frozen_at': '2026-11-19', 'account': {'version': 1}}
    def controls(snap, table):
        req = {'holdings_context': True, **({'holdings_snapshot': snap} if snap is not None else {})}
        return stability._controls(req, {'table': table}, {})

    original = controls(snapshot, [])
    assert original == controls(snapshot | {'frozen_at': '2026-11-20', 'account': {'version': 2}}, [])
    assert original['holdings.snapshot'] != controls(snapshot | {'status': 'unverified'}, [])['holdings.snapshot']
    assert controls(None, [])['holdings.snapshot'] is None
    for api, code in (('forecast', '603960.SH'), ('express', '605016.SH')):
        rows = capture[api][code]
        normalized = (disclosure_checks.normalize_forecast(rows, code[:6]) if api == 'forecast' else
                      disclosure_checks.normalize_express(rows, code[:6], revenue_basis_matches=None))
        observation = normalized[0]
        anchors, reason = material.estimate_rows([observation], code=code, period=observation['period'],
                                                 announced=observation['announced'], revenue_basis=(None, None),
                                                 retrieved_at='2026-11-16')
        assert not reason and anchors
        assert controls(snapshot, anchors)['material.financials'] != original['material.financials']


def test_stability_partitions_contract_mode_and_period_for_the_same_profile(tmp_path):
    path = tmp_path / 'trials.db'
    conn = db.migrate_database(path)
    # Marked variants of the same real repeat. Only grouping identities differ.
    groups = ((11, 'blind', '2026-09-30'), (12, 'blind', '2026-09-30'),
              (12, 'holdings_context', '2026-09-30'), (12, 'blind', '2026-06-30'))
    targets = []
    for index, (contract, mode, period) in enumerate(groups):
        for i in range(2):
            run = 100 + index * 2 + i
            _trial(conn, run, SAMPLES[116])
            conn.execute("UPDATE runs SET identity=json_set(identity,'$.contract',?), request=? WHERE id=?",
                         (contract, json.dumps(REQUEST | ({'holdings_context': True} if mode != 'blind' else {})), run))
            conn.execute("UPDATE reports SET body=json_set(body,'$.period',?) WHERE id=?", (period, run))
            targets.append((path, run))
    conn.commit()
    stability = _load()
    observed = stability.observed(conn, '2026-11-01', None)
    conn.close()
    active = stability.experiment(targets)
    for rows in (observed['groups'], active['companies']):
        assert {(g['contract'], g['input_mode'], g['period']) for g in rows} == set(groups)
    assert len(active['profiles']) == len(observed['profiles']) == 3
    assert 'median_range_pct' not in observed['summary']


def test_stability_tracks_verdicts_without_conflating_with_stance(tmp_path):
    stability = _load()
    database = tmp_path / 'verdicts.db'
    conn = db.migrate_database(database)
    _trial(conn, 201, SAMPLES[116], verdict='值得继续研究')
    _trial(conn, 202, SAMPLES[116], verdict='需要谨慎')
    _trial(conn, 203, SAMPLES[118], verdict='需要谨慎')
    _trial(conn, 204, SAMPLES[118], verdict='需要谨慎')
    _trial(conn, 9001, SAMPLES[116], status='failed')
    _trial(conn, 9002, SAMPLES[116], passed=0, verdict='不值得研究')
    conn.commit()
    observed = stability.observed(conn, '2026-11-01', None)
    conn.close()
    assert observed['summary'] == {'companies': 2, 'groups': 2, 'with_flip': 0, 'median_range_pct': 0.0}
    assert [r['verdict'] for r in observed['groups'][1]['reports']] == ['值得继续研究', '需要谨慎']

    exp = stability.experiment([(database, r) for r in (201, 202, 203, 204, 9001, 9002)])
    by_run = {r['run']: r for r in exp['runs']}
    assert by_run[201]['verdict'] == '值得继续研究' and by_run[202]['verdict'] == '需要谨慎'
    assert by_run[9001]['verdict'] is None and by_run[9002]['verdict'] is None
    assert exp['summary']['with_disagreement'] == 0 and exp['summary']['with_verdict_disagreement'] == 1
    cable, catl = exp['companies']
    assert (cable['code'], catl['code']) == ('603606', '300750')
    assert (catl['verdicts'], catl['verdict_flips']) == ({'需要谨慎': 2}, 0)
    assert (cable['verdicts'], cable['verdict_flips']) == ({'值得继续研究': 1, '需要谨慎': 1}, 1)


def test_code_commit_replaces_application_sha256_in_unprofiled_mixed_check(tmp_path):
    stability = _load()
    database = tmp_path / 'commits.db'
    conn = db.migrate_database(database)
    _trial(conn, 301, SAMPLES[116], app=None)
    _trial(conn, 302, SAMPLES[125], app=None)
    conn.execute("UPDATE runs SET identity=json_set(identity, '$.code_commit', 'commit-a') WHERE id=301")
    conn.execute("UPDATE runs SET identity=json_set(identity, '$.code_commit', 'commit-b') WHERE id=302")
    conn.commit()
    conn.close()
    exp = stability.experiment([(database, 301), (database, 302)])
    assert exp['summary']['mixed_config'] is True
    assert exp['profiles'][0]['mixed_config'] is True


def test_stability_reads_model_from_author_and_legacy_explore_steps(tmp_path):
    stability = _load()
    database = tmp_path / 'steps.db'
    conn = db.migrate_database(database)
    _insert(conn, 1, '601600.SH', passed=1, action='现在分批', hurdle=8.5, model='legacy-explore-model')
    _insert(conn, 2, '601600.SH', passed=1, action='等价格', hurdle=7.5, model='new-author-model')
    conn.execute("UPDATE calls SET step='author' WHERE run_id=2")
    conn.commit()
    conn.close()

    with stability.connect(database) as ro:
        result = stability.observed(ro, '2026-11-01', None)
    by_report = {r['report']: r['model'] for r in result['groups'][0]['reports']}
    assert by_report == {1: 'legacy-explore-model', 2: 'new-author-model'}

    exp = stability.experiment([(database, 1), (database, 2)])
    assert {c['explore_model'] for c in exp['summary']['configs']} == {'legacy-explore-model', 'new-author-model'}


def _recorded_trial(
    conn,
    run_id: int,
    sample: dict,
    *,
    code_commit: str = 'commit-a',
    profile_sha256: str | None = None,
    call_limit: int = 30,
    pi_version: str | None = '1.8.0',
    author_session: str | None = 'a' * 32,
    review_session: str | None = 'b' * 32,
    support_classifier: dict | None = {'provider': 'openai', 'model': 'gpt-6-luna'},
    issues_classifier: dict | None = {'provider': 'openai', 'model': 'gpt-6-luna'},
    methods: list[dict] | None = [{'card': 'cash-conversion', 'title': '现金流核对', 'method': {'text': '核对回款'}}],
    review_model: str | None = None,
    market_date: str | None = None,
    prior: int | None = 37,
    context: list[dict] | None = None,
    evidence: bool = True,
) -> dict:
    """A run as recorded today; evidence=False stands for a run from before the first-evidence record."""
    from a_share_research import facts
    from a_share_research.material import Material
    from a_share_research.model_profile import load_active, run_identity
    from a_share_research.sources import Document
    from a_share_research.workspace import INITIAL_EVIDENCE, evidence_files, evidence_sha256
    from support.valuation import BODY

    active = load_active()
    sha = profile_sha256 or active.sha256
    _trial(conn, run_id, sample, app=None, prior=prior, market_date=market_date)
    identity = run_identity(call_limit, profile=active.profile, profile_sha256=sha, pi_version=pi_version) | {'code_commit': code_commit}
    conn.execute('UPDATE runs SET identity=? WHERE id=?', (json.dumps(identity, ensure_ascii=False), run_id))
    conn.execute(
        "UPDATE reports SET body=json_set(body, '$.judgment', json(?)) WHERE run_id=?",
        (json.dumps({k: identity[k] for k in ('contract', 'profile_sha256', 'author', 'reviewer')}, ensure_ascii=False), run_id),
    )
    if methods is not None or evidence:
        extra = {'method_catalog': methods} if methods is not None else {}
        mat = Material(
            code=sample['code'], name='东方电缆', doc=Document(**BODY['document']),
            pages={}, raw_pages={}, table=BODY['table'],
            market_date=market_date or sample['valuation_calc']['as_of'],
            extra=extra | ({'context': context} if context is not None else {}),
        )
        if evidence:
            # Recorded the way ResearchSession does when it first writes the workspace.
            mat.extra[INITIAL_EVIDENCE] = evidence_sha256(evidence_files(mat))
        db.save_material(conn, run_id, facts.pack_material(conn, mat.snapshot()))
    author_call = {
        'requested': {k: identity['author'][k] for k in ('provider', 'model')},
        'actual': {k: identity['author'][k] for k in ('provider', 'model')},
        **({'pi_version': pi_version} if pi_version is not None else {}),
        'request_parameters': {
            'max_tokens': identity['author']['max_tokens'],
            'reasoning': identity['author']['reasoning'],
            **({'session_id': author_session} if author_session is not None else {}),
        },
        'stop_reason': 'stop',
    }
    rev_actual_model = review_model or identity['reviewer']['model']
    review_call = {
        'requested': {k: identity['reviewer'][k] for k in ('provider', 'model')},
        'actual': {'provider': identity['reviewer']['provider'], 'model': rev_actual_model},
        **({'pi_version': pi_version} if pi_version is not None else {}),
        'request_parameters': {
            'max_tokens': identity['reviewer']['max_tokens'],
            'reasoning': identity['reviewer']['reasoning'],
            **({'session_id': review_session} if review_session is not None else {}),
        },
        'stop_reason': 'stop',
    }
    db.log_call(conn, run_id, 'author', identity=author_call)
    if support_classifier is not None:
        db.log_call(conn, run_id, 'classify', identity=support_classifier | {'purpose': 'support', 'stop_reason': 'stop', 'pi_version': pi_version})
    db.log_call(conn, run_id, 'review', identity=review_call)
    if issues_classifier is not None:
        db.log_call(conn, run_id, 'classify', identity=issues_classifier | {'purpose': 'issues', 'stop_reason': 'stop', 'pi_version': pi_version})
    return identity


@pytest.mark.parametrize('mutation,kwargs', [
    ('code_commit', {'code_commit': 'commit-b'}),
    ('author_session', {'author_session': 'c' * 32}),
    ('review_session', {'review_session': 'd' * 32}),
    ('methods', {'methods': [{'card': 'cash-conversion', 'title': '现金流核对', 'method': {'text': '改后方法卡'}}]}),
    ('support_classifier', {'support_classifier': {'provider': 'openai', 'model': 'gpt-6-mini'}}),
    ('issues_classifier', {'issues_classifier': {'provider': 'openai', 'model': 'gpt-6-mini'}}),
    ('call_limit', {'call_limit': 15}),
    ('pi_version', {'pi_version': '1.9.0'}),
    ('review_model', {'review_model': 'drifted-reviewer'}),
])
def test_profiled_experiment_detects_mixed_execution_conditions_without_splitting_history(tmp_path, mutation, kwargs):
    stability = _load()
    database = tmp_path / f'{mutation}.db'
    conn = db.migrate_database(database)
    _recorded_trial(conn, 1, SAMPLES[116])
    _recorded_trial(conn, 2, SAMPLES[125], **kwargs)
    conn.commit()

    natural = stability.observed(conn, '2026-11-01', None)
    conn.close()
    # Natural observation partitions only by frozen research roles, contract, mode and period.
    assert natural['summary']['groups'] == 1
    assert [r['report'] for r in natural['groups'][0]['reports']] == [1, 2]

    active = stability.experiment([(database, 1), (database, 2)])
    assert active['summary']['mixed_config'] is True
    assert active['profiles'][0]['mixed_config'] is True
    assert active['summary']['compared'] == 0 and active['summary']['median_agreement'] is None


def test_active_compare_allows_declared_single_classifier_and_retains_both_arms(tmp_path, capsys):
    stability = _load()
    base_a, base_b = tmp_path / 'base_a.db', tmp_path / 'base_b.db'
    cand_a, cand_b = tmp_path / 'cand_a.db', tmp_path / 'cand_b.db'
    mini = {'provider': 'openai', 'model': 'gpt-6-mini'}
    for path, sample_id, clf, sha in (
        (base_a, 116, {'provider': 'openai', 'model': 'gpt-6-luna'}, '1' * 64),
        (base_b, 125, {'provider': 'openai', 'model': 'gpt-6-luna'}, '1' * 64),
        # Unrelated capital/portfolio override changes full profile_sha256 without changing research roles.
        (cand_a, 124, mini, '2' * 64),
        (cand_b, 132, mini, '2' * 64),
    ):
        conn = db.migrate_database(path)
        _recorded_trial(conn, 500, SAMPLES[sample_id], support_classifier=clf, profile_sha256=sha)
        conn.commit()
        conn.close()

    measured = {'instructions': 'prompt-v1', 'tools': 'tools-v1'}
    compared = stability.compare(
        [(base_a, 500), (base_b, 500)],
        [(cand_a, 500), (cand_b, 500)],
        vary='classifier.support',
        baseline_label='luna',
        candidate_label='mini',
        baseline_measured=measured,
        candidate_measured=measured,
    )
    assert compared['comparable'] is True and compared['attributable'] is True
    assert compared['variable_changed'] is True and compared['same_config'] is False
    assert compared['differences'] == ['classifier.support']
    assert compared['undeclared_differences'] == []
    assert compared['missing_conditions'] == []
    assert compared['conditions']['classifier.support']['status'] == 'different'
    assert compared['conditions']['classifier.issues']['status'] == 'same'
    assert compared['conditions']['pi_version'] == {
        'status': 'same', 'declared': 'fixed',
        'baseline': {'value': '1.8.0', 'source': 'recorded'},
        'candidate': {'value': '1.8.0', 'source': 'recorded'},
    }
    assert compared['conditions']['instructions']['baseline'] == {'value': 'prompt-v1', 'source': 'measured'}
    assert compared['baseline']['summary']['label'] == 'luna'
    assert compared['candidate']['summary']['label'] == 'mini'
    from collections import Counter
    for arm, samples in [('baseline', (116, 125)), ('candidate', (124, 132))]:
        assert compared[arm]['companies'][0]['actions'] == Counter(SAMPLES[i]['action'] for i in samples)

    assert stability.main([
        '--runs', f'{base_a}:500', f'{base_b}:500', '--label', 'luna',
        '--against', f'{cand_a}:500', f'{cand_b}:500', '--against-label', 'mini',
        '--vary', 'classifier.support',
        '--measured', 'instructions=prompt-v1', 'tools=tools-v1',
        '--against-measured', 'instructions=prompt-v1', 'tools=tools-v1',
    ]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out['attributable'] is True and cli_out['differences'] == ['classifier.support']

    # An unrelated sessions directory beside a copied database must never be read as its audit log.
    sessions = tmp_path / 'sessions'
    sessions.mkdir()
    (sessions / 'run-500-author.jsonl').write_bytes(b'\xff')
    assert stability.experiment([(base_a, 500)])['summary']['requested'] == 1


@pytest.mark.parametrize('change', ['partial', 'tokens', 'second_variable', 'no_actual', 'wrong_actual', 'invalid_evidence'])
def test_single_change_needs_evidence_for_every_run(tmp_path, change):
    stability = _load()
    path = tmp_path / 'compare.db'
    conn = db.migrate_database(path)
    _recorded_trial(conn, 1, SAMPLES[116])
    _recorded_trial(conn, 2, SAMPLES[116], **({'issues_classifier': None} if change == 'partial' else {}))
    _recorded_trial(conn, 3, SAMPLES[116], support_classifier={'provider': 'openai', 'model': 'other'},
                    pi_version='1.9.0' if change == 'second_variable' else '1.8.0')
    if change in ('no_actual', 'wrong_actual'):
        actual = None if change == 'no_actual' else {'provider': 'openai', 'model': 'not-requested'}
        conn.execute("""UPDATE calls SET identity=json_set(identity, '$.requested', json(?), '$.actual', json(?))
                        WHERE run_id=3 AND json_extract(identity, '$.purpose')='support'""",
                     (json.dumps({'provider': 'openai', 'model': 'other'}), json.dumps(actual)))
    if change == 'invalid_evidence':
        from a_share_research.workspace import INITIAL_EVIDENCE
        conn.execute("UPDATE runs SET material=json_set(material, ?, 'incomplete') WHERE id=2",
                     (f'$.data.extra.{INITIAL_EVIDENCE}',))
    if change == 'tokens':
        conn.execute("""UPDATE calls SET identity=json_set(identity,'$.request_parameters.max_tokens',1)
                        WHERE run_id=3 AND step='author'""")
    conn.commit()
    conn.close()
    measured = {'instructions': 'v1', 'tools': 'tools-v1'}
    result = stability.compare([(path, 1), (path, 2)], [(path, 3)], vary='classifier.support',
                               allow=('pi_version',), baseline_measured=measured, candidate_measured=measured)
    assert not result['attributable']
    if change == 'partial':
        assert 'classifier.issues' in result['missing_conditions']
    elif change in ('no_actual', 'wrong_actual'):
        assert 'classifier.support' in result['missing_conditions']
    elif change == 'invalid_evidence':
        assert 'input' in result['missing_conditions']
    elif change == 'tokens':
        assert 'author' in result['missing_conditions']
    else:
        assert result['comparable'] and result['differences'] == ['classifier.support', 'pi_version']


def test_active_compare_flags_undeclared_code_missing_runtime_and_conflicts(tmp_path):
    stability = _load()
    left, right, no_pi = tmp_path / 'left.db', tmp_path / 'right.db', tmp_path / 'no_pi.db'
    for path, commit, pi_v in ((left, 'commit-a', '1.8.0'), (right, 'commit-b', '1.8.0'), (no_pi, 'commit-a', None)):
        conn = db.migrate_database(path)
        _recorded_trial(conn, 1, SAMPLES[116], code_commit=commit, pi_version=pi_v)
        conn.commit()
        conn.close()

    # 1. Same model profile, declared instructions change, but undeclared code_commit change -> blocks attribution.
    undeclared = stability.compare(
        [(left, 1)], [(right, 1)],
        vary='instructions',
        baseline_measured={'instructions': 'v1', 'tools': 't1'},
        candidate_measured={'instructions': 'v2', 'tools': 't1'},
    )
    assert undeclared['undeclared_differences'] == ['code']
    assert undeclared['comparable'] is False and undeclared['attributable'] is False

    # Explicitly declaring code as an allowed companion change permits comparison while keeping code in differences.
    allowed = stability.compare(
        [(left, 1)], [(right, 1)],
        vary='instructions',
        allow=('code',),
        fixed={'pi_version': '1.8.0'},
        baseline_measured={'instructions': 'v1', 'tools': 't1'},
        candidate_measured={'instructions': 'v2', 'tools': 't1'},
    )
    assert allowed['comparable'] is True and allowed['attributable'] is False
    assert set(allowed['differences']) == {'code', 'instructions'} and allowed['undeclared_differences'] == []

    # Wrong declared fixed value fails verification.
    wrong_fixed = stability.compare(
        [(left, 1)], [(right, 1)],
        vary='instructions',
        allow=('code',),
        fixed={'pi_version': '1.7.0'},
        baseline_measured={'instructions': 'v1', 'tools': 't1'},
        candidate_measured={'instructions': 'v2', 'tools': 't1'},
    )
    assert wrong_fixed['fixed_mismatches'] == ['pi_version']
    assert wrong_fixed['comparable'] is False and wrong_fixed['attributable'] is False

    # 2. Unrecorded Pi runtime version -> marked unknown, cannot establish same configuration or attribution.
    unknown_pi = stability.compare(
        [(left, 1)], [(no_pi, 1)],
        vary='instructions',
        baseline_measured={'instructions': 'v1', 'tools': 't1'},
        candidate_measured={'instructions': 'v1', 'tools': 't1'},
    )
    assert unknown_pi['conditions']['pi_version']['status'] == 'unknown'
    assert unknown_pi['conditions']['pi_version']['candidate'] == {'value': None, 'source': 'unknown'}
    assert 'pi_version' in unknown_pi['missing_conditions']
    assert unknown_pi['same_config'] is False and unknown_pi['comparable'] is False and unknown_pi['attributable'] is False

    # Missing unrecorded instructions/tools without measured values are also marked unknown, never inferred.
    unmeasured = stability.compare([(left, 1)], [(no_pi, 1)], vary='pi_version',
                                   candidate_measured={'pi_version': '1.8.0'})
    assert set(unmeasured['missing_conditions']) == {'instructions', 'tools'}
    assert unmeasured['attributable'] is False

    # When all conditions are verified and identical, same_config is True and attributable is False (variable did not change).
    identical = stability.compare(
        [(left, 1)], [(no_pi, 1)],
        vary='classifier.support',
        baseline_measured={'instructions': 'v1', 'tools': 't1'},
        candidate_measured={'instructions': 'v1', 'tools': 't1', 'pi_version': '1.8.0'},
    )
    assert identical['same_config'] is True and identical['comparable'] is True
    assert identical['variable_changed'] is False and identical['attributable'] is False

    # 3. Measured values must never overwrite or contradict recorded database facts.
    with pytest.raises(ValueError, match='冲突'):
        stability.compare(
            [(left, 1)], [(right, 1)],
            vary='code',
            baseline_measured={'code': 'spoofed', 'instructions': 'v1', 'tools': 't1'},
            candidate_measured={'instructions': 'v1', 'tools': 't1'},
        )


def test_active_pi_drift_including_classifier_does_not_split_history(tmp_path):
    stability = _load()
    path = tmp_path / 'history.db'
    conn = db.migrate_database(path)
    for run_id, version in ((1, '1.9.1'), (2, '1.10.0')):
        _recorded_trial(conn, run_id, SAMPLES[116], code_commit='commit-a', pi_version=version)
    conn.commit()
    obs = stability.observed(conn, '2026-01-01', None)
    assert obs['summary']['groups'] == 1 and len(obs['groups'][0]['reports']) == 2
    fixed = {'instructions': 'v1', 'tools': 't1'}

    def compare():
        return stability.compare([(path, 1)], [(path, 2)], vary='pi_version',
                                 baseline_measured=fixed, candidate_measured=fixed)

    assert compare()['attributable']
    conn.execute("UPDATE calls SET identity=json_set(identity,'$.pi_version','1.9.1') WHERE run_id=2 AND step='classify'")
    conn.commit()
    assert not compare()['comparable']
    conn.close()


def _recheck(note: str) -> list[dict]:
    # Marked variant: one feedback report's claim to recheck, shaped as research._research_context builds it.
    return [{'report_id': 37, 'request': {'feedback': {'text': '核对海外项目回款'}}, 'basis': 'report',
             'claims_to_recheck': {'risks': [{'text': f'海外海缆项目应收账款{note}'}]}}]


@pytest.mark.parametrize('background', ['same', 'changed'])
def test_compare_needs_identical_first_evidence_to_attribute_a_classifier_swap(tmp_path, background):
    """Same sample, instructions, tools and history; only the support classifier changes, plus (negative case)
    the background research hands the model in company.md."""
    stability = _load()
    luna, mini = {'provider': 'openai', 'model': 'gpt-6-luna'}, {'provider': 'openai', 'model': 'gpt-6-mini'}
    arms = []
    for name, sample, classifier, note in (
        ('luna', 116, luna, '尚无回款证据'),
        ('mini', 125, mini, '已全部回款' if background == 'changed' else '尚无回款证据'),
    ):
        path = tmp_path / f'{name}.db'
        conn = db.migrate_database(path)
        _recorded_trial(conn, 500, SAMPLES[sample], support_classifier=classifier, context=_recheck(note))
        conn.commit()
        conn.close()
        arms.append([(path, 500)])
    measured = {'instructions': 'prompt-v1', 'tools': 'tools-v1'}
    result = stability.compare(*arms, vary='classifier.support', baseline_measured=measured, candidate_measured=measured)

    if background == 'changed':
        assert result['conditions']['input']['status'] == 'different'
        assert result['undeclared_differences'] == ['input']
        assert result['comparable'] is False and result['attributable'] is False
    else:
        assert result['conditions']['input']['status'] == 'same'
        assert result['differences'] == ['classifier.support'] and result['attributable'] is True


def test_runs_without_first_evidence_record_stay_observable_but_not_attributable(tmp_path):
    stability = _load()
    old, new = tmp_path / 'old.db', tmp_path / 'new.db'
    for path, evidence, classifier in ((old, False, 'gpt-6-luna'), (new, True, 'gpt-6-mini')):
        conn = db.migrate_database(path)
        for run_id, sample in ((1, 116), (2, 125)):
            _recorded_trial(conn, run_id, SAMPLES[sample], evidence=evidence,
                            support_classifier={'provider': 'openai', 'model': classifier})
        conn.commit()
        conn.close()
    measured = {'instructions': 'prompt-v1', 'tools': 'tools-v1'}
    result = stability.compare([(old, 1), (old, 2)], [(new, 1), (new, 2)], vary='classifier.support',
                               baseline_measured=measured, candidate_measured=measured)
    assert result['conditions']['input']['baseline'] == {'value': None, 'source': 'unknown'}
    assert result['missing_conditions'] == ['input'] and result['attributable'] is False
    # History is read as before: still controlled for its own stability summary and listed beside the new arm.
    old_group, = result['baseline']['companies']
    assert old_group['controlled']
    from collections import Counter
    assert old_group['actions'] == Counter(SAMPLES[i]['action'] for i in (116, 125))
    assert result['baseline']['summary']['compared'] == 1
    # The missing record cannot be supplied by hand.
    with pytest.raises(ValueError, match='任务记录'):
        stability.compare([(old, 1)], [(new, 1)], vary='classifier.support',
                          baseline_measured=measured | {'input': 'claimed'}, candidate_measured=measured)
