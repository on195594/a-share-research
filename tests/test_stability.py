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
    identity = run_identity(call_limit, profile=active.profile, profile_sha256=sha) | {'code_commit': code_commit}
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
