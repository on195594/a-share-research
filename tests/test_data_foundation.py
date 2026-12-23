"""Invariants of the data foundation: canonical tables, generated identity columns and their checks."""

from datetime import date
import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from a_share_research import db, integrity, reading
from a_share_research.companies import due_report
from a_share_research.core import boards, stock_codes
from a_share_research.core.stock_codes import (
    infer_ts_code, normalize_key, parse_code, to_tushare_security_code, to_tushare_stock_code,
)
from support.backup import research_db
from support.continuation import insert_captured_report
from support.reports import MATERIAL
from support.scans import enqueue_scan
from support.valuation import BODY as VALUATION_BODY, RECORD


def insert_company(conn, table, code):
    """Only code/identity varies; payloads come from captured company evidence."""
    if table == 'runs':
        db.create_run(conn, code)
    elif table == 'disclosure_checks':
        from a_share_research import disclosure_checks
        capture = json.loads((Path(__file__).with_name('data') / 'disclosure-checks.json').read_text())
        report = next(r for r in capture['reports'] if r['report_id'] == 156)
        # Period-shift and cross-company pairing are storage-only identity variants.
        item = disclosure_checks.items({'checkpoints': report['checkpoints']})[0] | {'period': '2025-12-31'}
        observation = disclosure_checks.normalize_forecast(capture['tushare']['forecast']['603960.SH'], '603960')[0]
        check = disclosure_checks.judge(item, observation)
        conn.execute('INSERT INTO disclosure_checks(code,report_id,item_ref,kind,metric,period,source,'
                     'source_identity,announced,outcome,direction,reason,checked_at,observed)'
                     ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (code, report['report_id'], check['ref'], check['kind'], check['metric'], check['period'],
                      check['source'], check['identity'], check['announced'], check['outcome'], check['direction'],
                      check['reason'], report['created_at'], json.dumps(check['observed'])))
    elif table == 'scan_events':
        document = VALUATION_BODY['document']
        scan = enqueue_scan(conn)
        conn.execute(
            'INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) '
            "VALUES (?,?,?,?,?,?,'periodic',2,?,'deferred')",
            (scan, code, document['sha256'], document['title'], document['announced'], document['url'],
             document['retrieved_at']))
    else:
        assert table == 'reports'
        run = db.create_run(conn, RECORD['code'])
        insert_captured_report(conn, run, code, RECORD['name'], RECORD['period'], RECORD['passed'],
                       RECORD['verdict'], VALUATION_BODY)


@pytest.mark.parametrize('table,code,key', [
    ('runs', '603606.SH', '603606'),
    ('reports', '603606', '603606'),
    ('scan_events', '920001.BJ', '920001'),
    ('disclosure_checks', '603606', '603606'),
])
def test_storage_uses_canonical_company_key(tmp_path, table, code, key):
    conn = db.migrate_database(tmp_path / 'app.db')
    insert_company(conn, table, code)
    assert conn.execute(f'SELECT company_key FROM {table} WHERE code=?', (code,)).fetchone()[0] == key
    for invalid in (' ' + code, '603606.SS'):
        with pytest.raises(sqlite3.IntegrityError, match='company_key'):
            insert_company(conn, table, invalid)


def test_integrity_reports_dangling_and_cross_company_relations(tmp_path):
    conn, parent_run = research_db(tmp_path)
    insert_captured_report(conn, parent_run, MATERIAL.code, MATERIAL.name, MATERIAL.doc.period, True, None,
                           {"table": MATERIAL.table})
    parent = conn.execute("SELECT id FROM reports").fetchone()[0]
    other = db.create_run(conn, "000333.SZ")
    conn.execute("UPDATE runs SET request = ? WHERE id = ?", (json.dumps({"parent_report_id": 999}), other))
    orphan = db.create_run(conn, "000333.SZ", "batch-77-000333")

    problems, counts = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == []
    assert counts["dangling_parent_reports"] == [other] and counts["orphan_batch_runs"] == [orphan]

    conn.execute("UPDATE runs SET request = ? WHERE id = ?", (json.dumps({"parent_report_id": parent}), other))
    problems, counts = integrity.check(tmp_path / "app.db", tmp_path / "pdf")
    assert problems == [f"任务 {other}：公司与父报告 {parent} 不一致"] and counts["dangling_parent_reports"] == []


@pytest.fixture
def scan_event(conn):
    document = VALUATION_BODY['document']
    scan = enqueue_scan(conn)
    conn.execute(
        'INSERT INTO scan_events(scan_id,code,doc_key,title,announced,url,kind,severity,detected_at,action) '
        "VALUES (?,?,?,?,?,?,'periodic',2,?,'deferred')",
        (scan, stock_codes.normalize_key(RECORD['code']), document['sha256'], document['title'],
         document['announced'], document['url'], document['retrieved_at']))
    return scan


@pytest.mark.parametrize('query', [
    lambda conn, code: reading.latest_reports(conn, codes=[code]),
    lambda conn, code: reading.latest_reports(conn, code_prefix=code),
    lambda conn, code: reading.stock_reports(conn, code),
    lambda conn, code: reading.followups(conn, code, 37),
])
def test_read_queries_normalize_company_inputs(conn, query):
    bare = query(conn, '603606')
    assert bare
    assert query(conn, '603606.SH') == bare
    assert query(conn, '603606.SS') == []


@pytest.mark.parametrize("key,suffix", [
    ("603606", "SH"),
    ("000333", "SZ"),
    ("831001", "BJ"),
    ("300750", "SZ"),
])
@pytest.mark.parametrize("explicit_suffix", [False, True])
@pytest.mark.parametrize("padding", ["", " \t\n"])
def test_valid_codes(key, suffix, explicit_suffix, padding):
    code = f"{key}.{suffix}" if explicit_suffix else key
    code = f"{padding}{code}{padding}"
    assert parse_code(code) == (key, suffix if explicit_suffix else None)
    assert normalize_key(code) == key
    assert infer_ts_code(code) == f"{key}.{suffix}"


@pytest.mark.parametrize("code", [
    "603606.SS",
    "abc",
    "60360",
    "6036060",
    "\u0660\u0661\u0662\u0663\u0664\u0665",
    "６０３６０６.SH",
    "603606.sh",
    "603606. SH",
    "603 606",
    "603606\n.SH",
    "603606.SH.extra",
    None,
    "",
    " \t\n",
    603606,
    b"603606",
])
@pytest.mark.parametrize("parse", [parse_code, normalize_key, infer_ts_code])
def test_invalid_codes(code, parse):
    with pytest.raises(ValueError) as error:
        parse(code)
    assert str(error.value) == "股票代码必须为6位数字或带.SH/.SZ/.BJ后缀"


def test_tushare_stock_code_supports_beijing_exchange() -> None:
    assert to_tushare_stock_code("920000") == "920000.BJ"
    assert to_tushare_stock_code("430047.BJ") == "430047.BJ"


def test_exchange_funds_map_to_their_exchange_and_stay_out_of_stock_codes() -> None:
    # Shanghai ETFs are 51/56/58xxxx, Shenzhen ETFs 159xxx; no A-share stock uses these prefixes.
    funds = {"515800": "515800.SH", "510300": "510300.SH", "563300": "563300.SH", "588000": "588000.SH",
             "159915": "159915.SZ"}
    assert {code: to_tushare_security_code(code) for code in funds} == funds
    assert all(boards.exchange_fund(code) for code in funds)
    stocks = {"600900": "600900.SH", "000001": "000001.SZ", "300750": "300750.SZ", "688981": "688981.SH",
              "920000": "920000.BJ"}
    assert {code: to_tushare_security_code(code) for code in stocks} == stocks
    assert not any(boards.exchange_fund(code) for code in stocks)
    with pytest.raises(ValueError):
        to_tushare_stock_code("515800")


@pytest.fixture
def client(web):
    url = web.settings.base_url
    with TestClient(web.app, base_url=url, follow_redirects=False) as browser:
        assert browser.post("/auth/dev", headers={"Origin": url}).status_code == 303
        yield browser


@pytest.fixture(params=[("603606.SH", "603606"), ("603606", "603606.SH")])
def mixed_codes(web, request):
    old, new = request.param
    web.conn.executemany("UPDATE reports SET code = ? WHERE id = ?", [(old, 37), (new, 39)])
    return old, new


def test_latest_reports_deduplicate_mixed_codes(web, mixed_codes):
    for code in ("603606", "603606.SH"):
        assert [r["id"] for r in reading.latest_reports(web.conn, codes=[code])] == [39]
    latest = reading.latest_reports(web.conn)
    assert [r["id"] for r in latest if r["code"][:6] == "603606"] == [39]
    # Other captured companies still retain their latest formal reports.
    assert {(r["code"][:6], r["id"]) for r in latest} == {
        ("603606", 39), ("600519", 11), ("000651", 25),
    }


def test_due_report_follows_statutory_deadlines():
    assert due_report(date(2026, 10, 27)) == ("2026-06-30", "2026 年半年报")
    assert due_report(date(2026, 10, 31)) == ("2026-06-30", "2026 年半年报")  # the deadline day itself is allowed
    assert due_report(date(2026, 11, 1)) == ("2026-09-30", "2026 年三季报")
    # Annual and first-quarter reports share 04-30; until then the third quarter stays the latest due.
    assert due_report(date(2027, 4, 30)) == ("2026-09-30", "2026 年三季报")
    assert due_report(date(2027, 5, 1)) == ("2027-03-31", "2027 年一季报")
    assert due_report(date(2027, 9, 1)) == ("2027-06-30", "2027 年半年报")
