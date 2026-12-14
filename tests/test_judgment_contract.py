import json
from pathlib import Path

from jinja2 import Environment, meta

from a_share_research import contract, forecasts, gate, research_mcp, stance, valuation


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_27_DIGEST = "b4b6b6fdca79fdc6167653ef619aacd270ab8fc6479adeb5dbd1e24cbd9c78d2"


def _contract_templates():
    # Include the text behind {% include %}, including conditional output-schema sections.
    pending = ["explore_system.j2", "compose_system.j2", "review_system.j2", "repair_system.j2",
               "repair_continuation.j2", "protocol.j2", "output_schema.j2", "patch_schema.j2", "events.j2"]
    templates = {}
    env = Environment()
    while pending:
        name = pending.pop()
        if name in templates:
            continue
        source = (ROOT / "a_share_research" / "prompts" / name).read_text(encoding="utf-8")
        templates[name] = source
        pending.extend(meta.find_referenced_templates(env.parse(source)))
    return templates


def _surface_digest(templates):
    def normalized(text):
        return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())

    tools = {tool.name: tool.input_schema for tool in research_mcp.CONTROL_TOOLS}
    # gate owns canonical JSON encoding; the judgment thresholds in forecasts,
    # stance and valuation modules belong to this contract surface.
    return gate.digest({
        "templates": {name: normalized(source) for name, source in templates.items()},
        "tool_schemas": {name: tools[name] for name in ("submit_draft", "submit_patch", "review_decide")},
        "gate": {name: value for name, value in vars(gate).items() if name.isupper()},
        "forecasts": {"CONFIDENCE": forecasts.CONFIDENCE, "MIN_FORECASTS": forecasts.MIN_FORECASTS},
        "stance": {"BOUNDARY": str(stance.BOUNDARY), "WAIT_MONTHS": stance.WAIT_MONTHS},
        "valuation": {"HURDLE_RATE": str(valuation.HURDLE_RATE), "STRETCHED_RATE": str(valuation.STRETCHED_RATE),
                      "MAX_EXIT_PE": valuation.MAX_EXIT_PE},
        "method_cards": {p.name: normalized(p.read_text(encoding="utf-8")) for p in (ROOT / "method-cards").glob("*.md")},
    })


def test_contract_27_surface_digest():
    assert contract.JUDGMENT_CONTRACT == 27
    assert _surface_digest(_contract_templates()) == CONTRACT_27_DIGEST


def test_contract_surface_detects_one_changed_template_character():
    templates = _contract_templates()
    original = _surface_digest(templates)
    templates["review_system.j2"] = templates["review_system.j2"].replace("复核员", "复核人", 1)
    assert _surface_digest(templates) != original


def test_contract_filter_and_report_counts_use_captured_records(tmp_path, monkeypatch, caplog):
    """Only contract metadata is added to a captured report; financial facts stay intact."""
    import logging
    from pathlib import Path
    import sqlite3
    import sys

    from a_share_research import validation, zones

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
        eligible = validation.load_reports(str(database))
        chosen = eligible[0]['id']
        conn.execute("UPDATE reports SET body=json_set(body, '$.judgment', json(?)) WHERE id=?",
                     (json.dumps({'contract': 1}), chosen))
    all_rows = validation.load_reports(str(database))
    assert all(r['contract'] is None for r in eligible)
    selected = validation.load_reports(str(database), 1)
    assert [r['id'] for r in selected] == [chosen]
    assert all(r['contract'] is None for r in validation.load_reports(str(database), 0))
    assert validation.load_reports(str(database), 999) == []
    assert validation.filter_contract(all_rows, None) == all_rows
    assert validation.contract_counts(selected + selected) == [{'contract': 1, 'label': '1', 'count': 1}]
    assert '未记录' in validation.contract_line(eligible)
    assert zones.load_reports(str(database), 999) == []
    assert validation.load_forecasts(str(database), 999) == []
    assert validation.score_agenda(validation.load_agenda(str(database), 999))["rows"] == []

    output = tmp_path / 'forecast-contracts.json'
    monkeypatch.setattr(sys, 'argv', ['validation', '--database', str(database), '--forecasts',
                                    '--contract', '999', '--json', str(output)])
    with caplog.at_level(logging.INFO):
        validation.main()
    assert '按判断契约的入样数：无' in caplog.text
    assert json.loads(output.read_text())['contracts'] == []


def test_batch_contract_is_taken_from_scored_ranking():
    from copy import deepcopy
    from pathlib import Path

    from a_share_research import hypotheses, model_profile, validation
    from support.batches import ranked_groups

    capture = json.loads(Path(__file__).with_name('data').joinpath('hypotheses_v3.json').read_text())
    batch = deepcopy(capture['batch'])
    batch['h1_meta'] = batch.pop('selection')['ranking'] | {
        'judgment': model_profile.judgment_identity() | {'contract': 1},
    }
    batch['groups'] = ranked_groups(batch['h1_meta']['order'])
    result = hypotheses.score_batch(batch, [], {}, {})
    assert result['contract'] == 1 and result['profile_sha256'] == model_profile.PROFILE_SHA256
    assert validation.contract_counts([result]) == [{'contract': 1, 'label': '1', 'count': 1}]


def test_contract_filter_runs_before_first_report_dedup(tmp_path):
    """A contract-1 rerun in the same month is that contract's first report; unfiltered dedup is unchanged."""
    from pathlib import Path

    from a_share_research import agenda, db, validation, zones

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

    assert [r['id'] for r in validation.load_reports(path)] == [700]  # original unfiltered dedup kept
    assert [r['id'] for r in validation.load_reports(path, 1)] == [701]
    assert [r['id'] for r in validation.load_reports(path, 0)] == [700]
    assert {(f['report'], f['first']) for f in validation.load_forecasts(path)} >= {(700, True), (701, False)}
    assert {f['report'] for f in validation.load_forecasts(path, 1) if f['first']} == {701}
    assert [r['id'] for r in agenda.sample(validation.load_agenda(path))['picked']] == [700]
    assert [r['id'] for r in agenda.sample(validation.load_agenda(path, 1))['picked']] == [701]
    assert [r['id'] for r in zones.load_reports(path, 1)] == [701]


def test_current_contract_version_records_changes():
    from a_share_research import contract

    changes = {version: note for version, _, note in contract.CHANGES}
    assert contract.JUDGMENT_CONTRACT == 27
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


# D1 acceptance of each contract from 26 on records its independent second-check conclusion here. Admission still
# defaults to inherit at run time (owner, 2026-12-13); this only makes a contract bump without the review fail loudly.
SECOND_CHECK_REVIEWS = {26: 'admitted', 27: 'admitted'}


def test_every_contract_records_its_independent_second_check_review():
    from a_share_research import contract

    assert set(SECOND_CHECK_REVIEWS) == set(range(contract.MIN_INDEPENDENT_SECOND_CHECK_CONTRACT,
                                                  contract.JUDGMENT_CONTRACT + 1)), (
        '升契约须在 D1 验收中核查独立二检兼容性，并在 SECOND_CHECK_REVIEWS 记录 admitted 或 revoked')
    revoked = {version for version, review in SECOND_CHECK_REVIEWS.items() if review == 'revoked'}
    assert set(SECOND_CHECK_REVIEWS.values()) <= {'admitted', 'revoked'}
    assert revoked == contract.REVOKED_INDEPENDENT_SECOND_CHECK_CONTRACTS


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
