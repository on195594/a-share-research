"""The same captured report and synthetic judgment, read as v2, mixed versions and v3."""
import json
from contextlib import closing
from datetime import date

import pytest

from a_share_research import (
    capital_scoring, db, disclosure_checks, memo, model_profile, reading, ready_set, report, research_queries,
    service, valuation,
)
from a_share_research.policy import registry
from scripts import stability
from support import memos, offline_scoring
from support.continuation import insert_captured_report
from support.policy import scoped_parameters
from support.valuation import BODY, assumptions, material


def versions():
    m = material()
    risk = BODY["risks"][0]
    text = memos.TEXT.replace("需要谨慎：现金转化仍需核对。", BODY["summary"] + "[T.profit_yoy]")
    text = text.replace("现金流波动。", risk["text"] + "[T.fcf 2026-06-30]")
    pricing = valuation.pricing_inputs(assumptions())
    decision = memos.decision(m) | {"valuation": pricing}
    parsed = memo.parse(text, decision, m)
    assert not parsed.problems
    current = {key: BODY[key] for key in ("code", "name", "period", "market_date", "table")}
    current.update({k: parsed.draft[k] for k in report.PUBLISHED_REQUIRED_FIELDS})
    current.update(schema_version=3, judgment=model_profile.judgment_identity(), stance_calc=decision["stance"],
                   valuation_calc=valuation.compute(assumptions(), m.table, m.market_date), open_questions=[])
    report.validate(current)
    legacy = {k: v for k, v in current.items() if k not in ("memo", "evidence_index", "open_questions")}
    legacy.update(schema_version=2, business=BODY["business"], financial=BODY["financial"])
    return legacy, current


def freeze_opportunity(conn):
    policy = registry.register(conn, scoped_parameters())
    active = registry.activate(conn, policy["identity"], expected_id=0, request_id="policy", reason="fixture")
    snapshot = dict(identity=policy["identity"], activation_id=active["id"], account_scope="real", holdings={},
                    candidate_closes={"603606": 20.0}, ready_codes=["603606"], evidence_refs={"report_ids": [2, 3]},
                    candidate_evidence=[dict(code="603606", name=BODY["name"], ready=True, thresholds=[24., 25.],
                                             stance_actions=["现在分批"] * 2, confirmation="已独立二检", trial="executable")])
    conn.execute("""INSERT INTO capital_recommendations
        (request_id, close_day, created_at, created_by, snapshot, proposal, ruling)
        VALUES ('opportunity', '2026-11-06', '2026-11-06T16:00:00+08:00', 1, ?, '{}', '{"legs":[]}')""",
        (json.dumps(snapshot),))


def samples(conn, path):
    scoring = offline_scoring.load()
    agenda = scoring.agenda_sample(scoring.load_agenda(path))
    return dict(v0=scoring.load_reports(path), v1=scoring.load_zone_reports(path),
                v2=scoring.load_forecasts(path), v3=scoring.load_h3_samples(conn),
                v4=scoring._first_stance_per_month(scoring._load_eligible_reports(path)),
                v5=agenda, tally=scoring.agenda_tally(agenda["picked"]), stability=stability.observed(conn, "", None),
                capital=capital_scoring.opportunity_samples(path))


@pytest.fixture
def scored_company(tmp_path):
    path = tmp_path / "scores.db"
    legacy, current = versions()
    with closing(db.migrate_database(path)) as conn:
        requests = (report.ContinuationRun(), report.UserQuestionRun(), report.BlindSecondCheckRun(),
                    report.ContinuationRun(holdings_context=True))
        for i, request in enumerate(requests, 1):
            stamp = f"2026-11-0{i}T16:00:00+08:00"
            run = db.create_run(conn, "603606", status="done", **request.db_fields())
            db.update_run(conn, run, created_at=stamp, finished_at=stamp, identity=json.dumps(legacy["judgment"]))
            insert_captured_report(conn, run, "603606", BODY["name"], BODY["period"], True, BODY["verdict"], legacy)
            conn.execute("UPDATE reports SET created_at=? WHERE run_id=?", (stamp, run))
        scan = conn.execute("INSERT INTO scans(status,requested_at) VALUES ('done',?)", (stamp,)).lastrowid
        conn.execute("""INSERT INTO scan_events
            (scan_id, code, doc_key, title, announced, url, kind, severity, detected_at, action, run_id)
            VALUES (?, '603606', 'notice', '定期报告', '2026-11-02', 'https://example.org/Q3', 'periodic',
                    1, '2026-11-02T09:00:00+08:00', 'queued_review', 2)""", (scan,))
        yield conn, path, legacy, current


def test_mixed_schemas_preserve_card_forecasts_and_all_scoring_samples(scored_company):
    conn, path, legacy, current = scored_company
    freeze_opportunity(conn)

    prior = dict(prior=dict(report_id=99, period="2026-03-31", question_added=False),
                 prior_status=[dict(ref="risks[0]", status="无法判断", text="尚无回款明细")])
    fields = (*report.CARD_FIELDS, "table", "prior_status")
    projection = research_queries.report_fields_sql(fields)
    for version in ((2, 2, 2, 2), (2, 3, 2, 3), (3, 3, 3, 3)):
        cards = []
        for i, v in enumerate(version, 1):
            body = (current if v == 3 else legacy) | (prior if i in (1, 4) else {})
            conn.execute("UPDATE reports SET body=? WHERE id=?", (json.dumps(body), i))
            row = conn.execute(f"SELECT r.*, {projection} AS fields FROM reports r WHERE id=?", (i,)).fetchone()
            full = report.load_report_body(row["body"])
            small = report.load_report_body(row["fields"], fields=fields)
            assert service.report_view(conn, i)["report"] == full["stored"] == body
            assert full["schema_version"] == small["schema_version"] == v
            assert all(full[k] == small[k] for k in fields)
            assert ("open_questions" in small["stored"]) == ("open_questions" in full["stored"]) == (v == 3)
            card = reading.card(row, full)
            assert bool(card.pop("links")) == (v == 3)
            cards.append((card, disclosure_checks.items(full)))
        conn.commit()
        public = research_queries.company_card(conn, "603606")
        pair = ready_set.period_evidence(conn, public, date(2026, 11, 6))
        assert public["report_id"] == 3 and pair.status == "已独立二检"
        scores = samples(conn, path)
        if version[1] == 2:
            baseline = cards, public, pair, scores
            assert [r["id"] for r in scores["v0"]] == [1, 4]
            assert [r["id"] for r in scores["v1"]] == [1, 2, 3, 4]
            assert [(r["report"], r.get("input_mode", "blind"), r["first"]) for r in scores["v2"]] == [
                (1, "blind", True), (2, "blind", False), (3, "blind", False), (4, "holdings_context", True)]
            assert all(r["base"] == "2026-06-30" and r["forecast"]["period"] == "2026-09-30"
                       and r["forecast"]["metric"] == "T.op_cash" for r in scores["v2"])
            assert [(r["report"], r["prior_report"]) for r in scores["v3"]] == [(2, 1)]
            assert [r["id"] for r in scores["v4"]] == [1, 4]
            assert [r["id"] for r in scores["v5"]["picked"]] == [1, 4]
            assert scores["stability"]["summary"]["groups"] == 1
            assert [r["id"] for r in scores["capital"][0]] == [1] and scores["capital"][1] == []
        else:
            assert (cards, public, pair, scores) == baseline


def test_unrecorded_prior_status_does_not_take_the_first_empty_agenda_slot(scored_company):
    conn, path, legacy, current = scored_company
    prior = dict(report_id=99, period="2026-03-31", question_added=False)
    for i, body in enumerate((legacy, current | {"prior_status": []}), 1):
        conn.execute("UPDATE reports SET body=? WHERE id=?", (json.dumps(body | {"prior": prior}), i))
    conn.commit()
    scoring = offline_scoring.load()
    rows = scoring.load_agenda(path)
    assert [(r["id"], r["prior_status"]) for r in rows] == [(1, None), (2, [])]
    split = scoring.agenda_sample(rows)
    assert [r["id"] for r in split["unrecorded"]] == [1]
    assert [r["id"] for r in split["picked"]] == [2]


def test_second_check_requires_the_first_memo_to_settle_material_disclosure(scored_company):
    conn, _, _, current = scored_company
    conn.execute("UPDATE scan_events SET severity=3, kind='major_risk', title='监管问询'")
    event, = research_queries.events(conn, code="603606")
    source = {"document": BODY["document"] | {"url": event["url"], "title": event["title"],
                                             "announced": event["announced"]},
              "pages": [1, 2], "read_pages": [2], "disposition": "included"}
    paragraph = dict(section="body", text="核对监管问询。",
                     cites=[dict(source="D2", page=2, first=1, last=1, quote="公司已收到监管问询函。")])
    index = [*current["evidence_index"], paragraph]
    covered = current | {"sources": {"D2": source}, "evidence_index": index}
    conn.execute("UPDATE reports SET body=? WHERE id=3", (json.dumps(covered),))
    card = research_queries.company_card(conn, "603606")
    assert research_queries.event_reviews(conn, "603606")[0]["review"]["items"] == ["memo[5]"]

    def check(body, expected):
        assert report.event_evidence(body, event)["state"] == expected
        conn.execute("UPDATE reports SET body=? WHERE id=2", (json.dumps(body),))
        pair = ready_set.period_evidence(conn, card, date(2026, 11, 6))
        assert pair.status == ("已独立二检" if expected == "included" else "首卡未覆盖重大披露")

    check(current | {"sources": {"D2": source | {"read_pages": []}}}, "not_read")
    check(current | {"sources": {"D2": source}}, "read_uncited")
    # The question's first location can differ from the paragraph relying on this disclosure.
    check(covered | {"open_questions": [dict(id="R1.1", where="memo[0]", problem="影响待核")],
                     "evidence_index": [*index[:-1], paragraph | {"question_ids": ["R1.1"]}]}, "open")
    check(covered, "included")
