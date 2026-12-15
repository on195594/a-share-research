import json

def test_contract_filter_and_report_counts_use_captured_records(tmp_path, monkeypatch, caplog):
    """Only contract metadata is added to a captured report; financial facts stay intact."""
    import logging
    from pathlib import Path
    import sqlite3
    import sys

    from support import offline_scoring
    offline = offline_scoring.load()

    captured = json.loads(Path(__file__).with_name('data').joinpath('hypotheses_v3.json').read_text())
    database = tmp_path / 'contracts.db'
    with sqlite3.connect(database) as conn:
        for table in ('runs', 'reports'):
            records = captured[table]
            columns = list(records[0])
            conn.execute(f"CREATE TABLE {table} ({','.join(columns)})")
            conn.executemany(f"INSERT INTO {table} VALUES ({','.join('?' for _ in columns)})",
                             [[row[k] for k in columns] for row in records])
        # Give the archived rows their v32 intents without rewriting their requests.
        conn.execute("ALTER TABLE runs ADD COLUMN intent")
        conn.execute("UPDATE runs SET intent=CASE WHEN id=16 THEN 'feedback' WHEN id=88 THEN 'event_review' "
                     "WHEN id>=89 THEN 'continuation' ELSE 'user_question' END")
        conn.execute("ALTER TABLE reports ADD COLUMN coverage")
        conn.execute("UPDATE reports SET coverage=json_extract(body, '$.coverage')")
        conn.commit()
        eligible = offline.load_reports(str(database))
        chosen = eligible[0]['id']
        conn.execute("UPDATE reports SET body=json_set(body, '$.judgment', json(?)) WHERE id=?",
                     (json.dumps({'contract': 1}), chosen))
    all_rows = offline.load_reports(str(database))
    assert all(r['contract'] is None for r in eligible)
    selected = offline.load_reports(str(database), 1)
    assert [r['id'] for r in selected] == [chosen]
    assert all(r['contract'] is None for r in offline.load_reports(str(database), 0))
    assert offline.load_reports(str(database), 999) == []
    assert offline.filter_contract(all_rows, None) == all_rows
    assert offline.contract_counts(selected + selected) == [{'contract': 1, 'label': '1', 'count': 1}]
    assert '未记录' in offline.contract_line(eligible)
    assert offline.load_zone_reports(str(database), 999) == []
    assert offline.load_forecasts(str(database), 999) == []
    assert offline.score_agenda(offline.load_agenda(str(database), 999))["rows"] == []

    output = tmp_path / 'forecast-contracts.json'
    monkeypatch.setattr(sys, 'argv', ['judgment_scoring_offline', '--database', str(database), '--forecasts',
                                    '--contract', '999', '--json', str(output)])
    with caplog.at_level(logging.INFO):
        offline.main()
    assert '按判断契约的入样数：无' in caplog.text
    assert json.loads(output.read_text())['contracts'] == []


def test_batch_contract_is_taken_from_scored_ranking():
    from copy import deepcopy
    from pathlib import Path

    from a_share_research import model_profile
    from support import offline_scoring
    from support.batches import ranked_groups

    offline = offline_scoring.load()
    capture = json.loads(Path(__file__).with_name('data').joinpath('hypotheses_v3.json').read_text())
    batch = deepcopy(capture['batch'])
    batch['h1_meta'] = batch.pop('selection')['ranking'] | {
        'judgment': model_profile.judgment_identity() | {'contract': 1},
    }
    batch['groups'] = ranked_groups(batch['h1_meta']['order'])
    result = offline.score_h1_batch(batch, [], {}, {})
    assert result['contract'] == 1 and result['profile_sha256'] == model_profile.PROFILE_SHA256
    assert offline.contract_counts([result]) == [{'contract': 1, 'label': '1', 'count': 1}]


def test_contract_filter_runs_before_first_report_dedup(tmp_path):
    """A contract-1 rerun in the same month is that contract's first report; unfiltered dedup is unchanged."""
    from pathlib import Path

    from a_share_research import db
    from support import offline_scoring

    offline = offline_scoring.load()
    data = Path(__file__).with_name('data')
    row = json.loads(data.joinpath('valuation-warning-reports-20261105.json').read_text())['reports'][0]
    forecast = json.loads(data.joinpath('k7a-forecast-report.json').read_text())['report']
    # Same real report as the diagnostic-isolation test, so all four scored readers accept it.
    body = row['body'] | {'prior': {'report_id': 1, 'period': '2026-06-30'}, 'prior_status': [],
                          'table': forecast['body']['table'], 'checkpoints': forecast['body']['checkpoints']}
    request = json.dumps({'question': '现金流', 'feedback': None})
    conn = db.migrate_database(tmp_path / 'app.db')
    # Marked variant: report 701 is a later same-month rerun of 700 that carries contract 1.
    later = row['created_at'][:11] + '23:59:00+08:00'  # same day, so same month and same agenda period
    for report_id, created, judgment in ((700, row['created_at'], None), (701, later, {'contract': 1})):
        conn.execute('INSERT INTO runs(id,kind,code,status,created_at,intent,request) VALUES (?,?,?,?,?,?,?)',
                     (report_id, 'research', row['code'], 'done', created, 'user_question', request))
        conn.execute('INSERT INTO reports(id,run_id,code,period,passed,body,created_at) VALUES (?,?,?,?,?,?,?)',
                     (report_id, report_id, row['code'], row['period'], 1,
                      json.dumps(body | ({'judgment': judgment} if judgment else {})), created))
    conn.commit()
    conn.close()
    path = str(tmp_path / 'app.db')

    assert [r['id'] for r in offline.load_reports(path)] == [700]  # original unfiltered dedup kept
    assert [r['id'] for r in offline.load_reports(path, 1)] == [701]
    assert [r['id'] for r in offline.load_reports(path, 0)] == [700]
    assert {(f['report'], f['first']) for f in offline.load_forecasts(path)} >= {(700, True), (701, False)}
    assert {f['report'] for f in offline.load_forecasts(path, 1) if f['first']} == {701}
    assert [r['id'] for r in offline.agenda_sample(offline.load_agenda(path))['picked']] == [700]
    assert [r['id'] for r in offline.agenda_sample(offline.load_agenda(path, 1))['picked']] == [701]
    assert [r['id'] for r in offline.load_zone_reports(path, 1)] == [701]


def test_current_contract_version_records_changes():
    from a_share_research import contract

    changes = {version: note for version, _, note in contract.CHANGES}
    assert contract.CHANGES[0][0] == contract.JUDGMENT_CONTRACT == max(changes)
    assert changes[contract.JUDGMENT_CONTRACT].strip() and "valuation_anchor" in changes[19]
    assert "ready:*" in changes[26] and "independent" in changes[26]


def test_independent_second_check_admits_known_contracts_from_the_minimum_unless_revoked(monkeypatch):
    from a_share_research import contract

    assert contract.MIN_INDEPENDENT_SECOND_CHECK_CONTRACT == 26
    assert contract.REVOKED_INDEPENDENT_SECOND_CHECK_CONTRACTS <= {v for v, _, _ in contract.CHANGES if v >= 26}
    for version in range(26, contract.JUDGMENT_CONTRACT + 1):
        expected = version not in contract.REVOKED_INDEPENDENT_SECOND_CHECK_CONTRACTS
        assert contract.supports_independent_second_check(version) is expected
    for version in (None, True, 25, '26', 26.0, contract.JUDGMENT_CONTRACT + 1):
        assert not contract.supports_independent_second_check(version)
    monkeypatch.setattr(contract, 'REVOKED_INDEPENDENT_SECOND_CHECK_CONTRACTS', frozenset({27}))
    assert contract.supports_independent_second_check(26)
    assert not contract.supports_independent_second_check(27)


def test_isolated_blind_material_sql_accepts_event_question_and_rejects_contamination(tmp_path):
    from a_share_research import db, research, research_queries

    conn = db.migrate_database(tmp_path / 'isolation.db')
    try:
        cases = [
            ('clean_empty', {'context': [], 'prior': None}, True),
            ('event_question', {'context': [], 'prior': None, 'question': research.EVENT_QUESTION,
                                'events': [{'title': '重大事项公告'}]}, True),
            ('with_prior', {'context': [], 'prior': {'report_id': 1}}, False),
            ('with_context', {'context': [{'report_id': 1}], 'prior': None}, False),
            ('holdings_flag', {'context': [], 'prior': None, 'holdings_context': True}, False),
            ('holdings_snap', {'context': [], 'prior': None, 'holdings_snapshot': {'status': 'unheld'}}, False),
            ('non_array_ctx', {'context': {}, 'prior': None}, False),
        ]
        for label, extra, expected in cases:
            run_id = db.create_run(conn, '600519', request_id=label, status='done')
            material = json.dumps({'version': 2, 'sha256': 'a' * 64, 'data': {'extra': extra}})
            conn.execute('UPDATE runs SET material=? WHERE id=?', (material, run_id))
            matched = bool(conn.execute(
                f'SELECT 1 FROM runs u WHERE u.id=? AND {research_queries.isolated_blind_material_sql("u.material")}',
                (run_id,),
            ).fetchone())
            assert matched is expected, label
    finally:
        conn.close()
