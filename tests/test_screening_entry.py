"""Real published market replay; synthetic fault injection explicitly authorized for entry boundaries."""
import copy
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from a_share_research import db, screening as s

from support.batches import LARGE_RULE, groups as tracked_groups

CAPTURE = json.loads((Path(__file__).parent / "data/screen-entry-market.json").read_text())
DAY, CODE = CAPTURE["trade_date"], CAPTURE["stock"]


@pytest.fixture
def market():
    class Replay:
        def __init__(self):
            self.data = copy.deepcopy(CAPTURE)

        def query(self, api, **params):
            rows = self.data[api][params["ts_code"]] if api == "index_daily" else self.data[api]
            return pd.DataFrame(rows) if rows else pd.DataFrame(columns=["ts_code", "suspend_timing"])

    return Replay()


@pytest.mark.parametrize('version', ['screen-v1.4', 'screen-v1.5', 'screen-v1.6'])
def test_saved_mechanical_rule_controls_research_and_enters_independently(version, market, tmp_path, monkeypatch):
    from a_share_research import batches, service
    from a_share_research.policy import registry
    from support.policy import scoped_parameters

    class Clock(datetime):
        value = datetime.fromisoformat("2026-10-22T18:00:00+08:00")

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)

    # The replay contains published CSI800 and CSI300 rows only.
    monkeypatch.setitem(batches.NEW_RULE, "benchmarks", LARGE_RULE["benchmarks"])
    # Add an immediately due checkpoint to verify its stored groups using the same real session.
    monkeypatch.setitem(batches.NEW_RULE, "horizons_months", [0, 3, 6, 12])
    monkeypatch.setattr(db, "now", lambda: Clock.value.isoformat())
    monkeypatch.setattr(s, "datetime", Clock)
    monkeypatch.setattr(s.market, "client", lambda: market)
    stock = {"code": CODE}
    pools = {"as_of": "20261022", "universe": {"rows": [stock], "small": {"rows": []}},
             "groups": tracked_groups([stock], small=[])}
    monkeypatch.setattr(s, "screen", lambda rule: pools)
    conn = db.migrate_database(tmp_path / "baseline.db")
    manifest = registry.register(conn, scoped_parameters())
    registry.activate(conn, manifest['identity'], expected_id=0, request_id='test', reason='机械入场测试')
    ident = service.create_batch(conn, "mechanical-rule")
    if version == batches.ANNUAL_VERSION:
        assert s.tick(conn)
        expected_runs = [(CODE[:6], 'queued')]
    else:
        # Existing monthly cohorts start here with their original freeze and completed research step.
        rule = batches.NEW_RULE | {"version": version, "picks": 5, "small": batches.NEW_RULE["small"] | {"picks": 3}}
        pools['groups'].update(tracked_groups(None, q5=[CODE], sq3=[]))
        s._save(conn, ident, rule=rule, **pools, status="frozen", frozen_at=db.now())
        expected_runs = []
    row = s.load(conn.execute("SELECT * FROM batches WHERE id=?", (ident,)).fetchone())
    assert row["status"] == "frozen" and row["entry"] is None and row["frozen_at"] == db.now()
    assert all(row[field] == value for field, value in pools.items())
    assert [tuple(r) for r in conn.execute("SELECT code,status FROM runs")] == expected_runs
    Clock.value = datetime.fromisoformat("2026-10-23T18:00:00+08:00")
    assert s.tick(conn)
    entered = s.load(conn.execute("SELECT * FROM batches WHERE id=?", (ident,)).fetchone())
    assert entered["entry"]["date"] == DAY and entered["status"] == "tracking"
    assert entered["entry"]["prices"] == {CODE: {"filled": True, "open": 24.42, "adj": 13.2697}}
    assert entered["marks"]["horizons"] == {"0m": s.returns(entered)}
    groups = {"Q20", "S10"} if version == batches.ANNUAL_VERSION else {"Q5", "Q20", "SQ3", "S10"}
    assert set(s.returns(entered)["values"]) == groups | set(LARGE_RULE["benchmarks"])
    assert entered['h1_meta'] is None and 'L5' not in entered['groups']
    assert conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 0
    conn.close()


def test_mark_only_carries_a_close_for_a_full_day_halt(market):
    code = CODE[:6]
    batch = dict(entry=dict(date=DAY, prices={code: dict(filled=True)}), rule=LARGE_RULE)
    previous = s.mark_on(market, batch, DAY)
    assert previous["prices"][code]["close"] == 24.9
    # screen-entry-market: remove just this ticker's bar, leaving the daily feed populated.
    market.data["daily"][0]["ts_code"] = "000001.SZ"
    halt = dict(ts_code=CODE, suspend_type="S", suspend_timing="13:00-13:30")
    market.data["suspend_d"] = [halt]
    with pytest.raises(s.ScreenError, match="行情未发布"):
        s.mark_on(market, batch, DAY, previous)
    halt["suspend_timing"] = None
    assert s.mark_on(market, batch, DAY, previous)["prices"] == previous["prices"]


def test_late_bar_does_not_move_a_due_horizon_to_the_retry_day(market, monkeypatch):
    code = CODE[:6]
    entry = dict(date=DAY, prices=s.entry_prices(market, DAY, [code]),
                 benchmarks=s.benchmark_prices(market, DAY, DAY, 'open', LARGE_RULE['benchmarks']))
    batch = dict(entry=entry, rule=LARGE_RULE | {'horizons_months': [0]},
                 groups=tracked_groups([{'code': code}], q5=[code], l5=[code]))
    original = s.mark_on(market, batch, DAY)
    market.data['daily'][0]['ts_code'] = '000001.SZ'
    market.data['suspend_d'] = [dict(ts_code=CODE, suspend_type='S', suspend_timing='13:00-13:30')]
    with pytest.raises(s.ScreenError, match='行情未发布'):
        s.update_marks(market, batch, DAY)
    assert 'marks' not in batch
    # Use the next session only as a clock; keep the captured prices unchanged.
    later = '20261026'
    market.data['daily'][0]['ts_code'] = CODE
    monkeypatch.setattr(s.market, 'trade_days', lambda *args: [DAY, later])
    monkeypatch.setattr(s, 'benchmark_prices', lambda *args: original['benchmarks'])
    marks = s.update_marks(market, batch, later)
    assert marks['latest']['date'] == later
    assert marks['horizons']['0m'] == s.returns(batch | {'marks': {'latest': original}})


def test_published_entry_and_benchmarks_keep_original_formula(market):
    assert s.entry_prices(market, DAY, [CODE])[CODE] == {"filled": True, "open": 24.42, "adj": 13.2697}
    entry = s.benchmark_prices(market, DAY, DAY, "open", LARGE_RULE["benchmarks"])
    mark = s.benchmark_prices(market, DAY, DAY, "close", LARGE_RULE["benchmarks"])
    for code in LARGE_RULE["benchmarks"]:
        price_code = s.PRICE_INDEX[code]
        total, price = CAPTURE["index_daily"][code][0], CAPTURE["index_daily"][price_code][0]
        assert entry[code] == {"date": DAY, "value": total["pre_close"] * price["open"] / price["pre_close"]}
        assert mark[code] == {"date": DAY, "value": total["close"]}


@pytest.mark.parametrize("code,field", [("H00906.CSI", "close"), ("H00906.CSI", "pre_close"),
                                        ("000906.SH", "open"), ("000906.SH", "pre_close")])
@pytest.mark.parametrize("value", [None, 0.0, -1.0, float("nan"), float("inf")])
def test_bad_benchmark_numbers_are_retryable(market, code, field, value):
    market.data["index_daily"][code][0][field] = value
    with pytest.raises(s.ScreenError):
        s.benchmark_prices(market, DAY, DAY, "open", LARGE_RULE["benchmarks"])


@pytest.mark.parametrize("code", ["H00906.CSI", "000906.SH"])
@pytest.mark.parametrize("field,value", [("trade_date", "20261022"), ("ts_code", "wrong-code")])
def test_benchmark_identity_must_match(market, code, field, value):
    market.data["index_daily"][code][0][field] = value
    with pytest.raises(s.ScreenError):
        s.benchmark_prices(market, DAY, DAY, "open", LARGE_RULE["benchmarks"])


@pytest.mark.parametrize("pre_close,open_price", [(1e308, 1e308), (1e-300, 1e-300)])
def test_derived_benchmark_must_be_finite_positive(market, pre_close, open_price):
    market.data["index_daily"]["H00906.CSI"][0]["pre_close"] = pre_close
    market.data["index_daily"]["000906.SH"][0]["open"] = open_price
    with pytest.raises(s.ScreenError):
        s.benchmark_prices(market, DAY, DAY, "open", LARGE_RULE["benchmarks"])


@pytest.mark.parametrize("timing,filled", [(None, False), ("", False), ("09:30-10:00", False),
                                          ("09:00-09:30", True), ("13:00-13:30", True)])
def test_opening_halt_overrides_later_daily_bar(market, timing, filled):
    market.data["suspend_d"] = [{"ts_code": CODE, "suspend_timing": timing}]
    assert s.entry_prices(market, DAY, [CODE])[CODE]["filled"] is filled


@pytest.mark.parametrize("timing", ["unknown", "10:00-09:30", "09:30-10:00,13:00-14:00", 930])
def test_unknown_suspension_interval_retries_instead_of_guessing(market, timing):
    market.data["suspend_d"] = [{"ts_code": CODE, "suspend_timing": timing}]
    with pytest.raises(s.ScreenError, match="停牌时段无效"):
        s.entry_prices(market, DAY, [CODE])


def test_invalid_benchmark_keeps_frozen_then_retries_with_frozen_rules(market, tmp_path, monkeypatch):
    class Clock(datetime):
        value = datetime.fromisoformat("2026-10-23T17:00:00+08:00")

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)

    monkeypatch.setattr(s, "datetime", Clock)
    monkeypatch.setattr(db, "now", lambda: Clock.value.isoformat())
    monkeypatch.setattr(s.market, "client", lambda: market)
    conn = db.migrate_database(tmp_path / "synthetic-batch.db")
    try:
        rule = json.dumps(LARGE_RULE)
        conn.execute("INSERT INTO batches (status,created_at,rule,groups,frozen_at) VALUES (?,?,?,?,?)",
                     ("frozen", db.now(), rule, json.dumps(tracked_groups([{'code':CODE}], q5=[CODE], l5=[CODE])), "2026-10-22T18:00:00+08:00"))
        market.data["index_daily"]["H00906.CSI"][0]["close"] = 0
        assert s.tick(conn) is True
        failed = s.load(conn.execute("SELECT * FROM batches").fetchone())
        assert failed["status"] == "frozen" and failed["entry"] is None and failed["error"]
        assert conn.execute("SELECT step FROM batches").fetchone()[0] is None
        market.data = copy.deepcopy(CAPTURE)
        monkeypatch.setitem(LARGE_RULE, "benchmarks", {"H00300.CSI": "changed default"})
        assert s.tick(conn) is False
        Clock.value = datetime.fromisoformat("2026-10-23T17:30:00+08:00")
        assert s.tick(conn) is True
        row = conn.execute("SELECT * FROM batches").fetchone()
        tracked = s.load(row)
        assert row["rule"] == rule and tracked["error"] is None
        assert tracked["status"] == "tracking" and tracked["entry"]["date"] == DAY
        assert set(tracked["entry"]["benchmarks"]) == set(json.loads(rule)["benchmarks"])
        assert set(tracked["marks"]["latest"]["benchmarks"]) == set(json.loads(rule)["benchmarks"])
        assert s.returns(tracked)["date"] == DAY
    finally:
        conn.close()


def test_release_check_sees_entry_in_progress_and_restart_releases_it(market, tmp_path, monkeypatch):
    from a_share_research import deploy

    class Clock(datetime):
        value = datetime.fromisoformat("2026-10-23T17:00:00+08:00")

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)

    monkeypatch.setattr(s, "datetime", Clock)
    monkeypatch.setattr(db, "now", lambda: Clock.value.isoformat())
    monkeypatch.setattr(s.market, "client", lambda: market)
    database = tmp_path / "entry-claim.db"
    conn = db.migrate_database(database)
    try:
        conn.execute("INSERT INTO batches (status,created_at,rule,groups,frozen_at) VALUES (?,?,?,?,?)",
                     ("frozen", db.now(), json.dumps(LARGE_RULE), json.dumps(tracked_groups([{'code':CODE}], q5=[CODE], l5=[CODE])), "2026-10-22T18:00:00+08:00"))
        deploy.idle(database, hold_frozen=False)  # merely awaiting entry
        priced = s.entry_prices

        def interrupted(*args):
            # The slow worker is fetching opens: a release must not stop it now.
            with pytest.raises(RuntimeError, match="尚未空闲"):
                deploy.idle(database, hold_frozen=False)
            raise KeyboardInterrupt("worker stopped mid-entry")

        monkeypatch.setattr(s, "entry_prices", interrupted)
        with pytest.raises(KeyboardInterrupt):
            s.tick(conn)
        assert conn.execute("SELECT status, step FROM batches").fetchone()[:] == ("frozen", "entry")
        s.recover(conn)
        deploy.idle(database, hold_frozen=False)
        monkeypatch.setattr(s, "entry_prices", priced)
        assert s.tick(conn) is True
        row = conn.execute("SELECT status, step FROM batches").fetchone()
        assert row[:] == ("tracking", None)
    finally:
        conn.close()


LAGGED = json.loads((Path(__file__).parent / "data/screen-entry-lagged-benchmarks.json").read_text())


class LaggedReplay:
    """2026-10-26 as published at 17:41: price indexes and stocks are out, total-return indexes stop at 10-23.

    `published` adds the later-captured 10-26 total-return rows for those benchmarks, as they appeared that evening.
    """

    def __init__(self, published=()):
        self.published, self.calls = set(published), []

    def query(self, api, **params):
        self.calls.append(api)
        later = LAGGED["published_later"]
        if api == "index_daily":
            code = params["ts_code"]
            rows = LAGGED["index_daily"][code] + (later["index_daily"].get(code, []) if code in self.published else [])
            rows = [r for r in rows if params["start_date"] <= r["trade_date"] <= params["end_date"]]
        elif api == "trade_cal":
            rows = [r for r in later["trade_cal"] if params["start_date"] <= r["cal_date"] <= params["end_date"]]
        else:
            rows = LAGGED[api]
        return pd.DataFrame(rows) if rows else pd.DataFrame(columns=["ts_code", "suspend_timing", "trade_date"])


def test_entry_open_uses_previous_close_while_total_return_lags():
    day = LAGGED["trade_date"]
    entry = s.benchmark_prices(LaggedReplay(), day, day, "open", LARGE_RULE["benchmarks"])
    for code in LARGE_RULE["benchmarks"]:
        price_code = s.PRICE_INDEX[code]
        prev_close = next(r["close"] for r in LAGGED["index_daily"][code] if r["trade_date"] == "20261023")
        price = next(r for r in LAGGED["index_daily"][price_code] if r["trade_date"] == day)
        assert entry[code] == {"date": day, "value": prev_close * price["open"] / price["pre_close"]}
    # Closes still need the day itself.
    with pytest.raises(s.ScreenError, match="未发布"):
        s.benchmark_prices(LaggedReplay(), day, day, "close", LARGE_RULE["benchmarks"])
    assert s.benchmark_day(LaggedReplay(), day, day, LARGE_RULE["benchmarks"]) is None
    assert s.benchmark_day(LaggedReplay(), "20261022", day, LARGE_RULE["benchmarks"]) == "20261023"


def test_lagging_benchmarks_enter_then_mark_once_both_are_published(tmp_path, monkeypatch):
    class Clock(datetime):
        value = datetime.fromisoformat("2026-10-26T17:41:00+08:00")

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)

    def at(moment):
        Clock.value = datetime.fromisoformat(moment)

    market = LaggedReplay()
    monkeypatch.setattr(s, "datetime", Clock)
    monkeypatch.setattr(db, "now", lambda: Clock.value.isoformat())
    monkeypatch.setattr(s.market, "client", lambda: market)
    code, day = LAGGED["stock"], LAGGED["trade_date"]
    later = LAGGED["published_later"]["index_daily"]
    conn = db.migrate_database(tmp_path / "lagged-batch.db")

    def batch():
        return s.load(conn.execute("SELECT * FROM batches").fetchone())

    try:
        conn.execute("INSERT INTO batches (status,created_at,rule,groups,frozen_at) VALUES (?,?,?,?,?)",
                     ("frozen", db.now(), json.dumps(LARGE_RULE), json.dumps(tracked_groups([{'code':code}], q5=[code], l5=[code])), "2026-10-25T00:19:04+08:00"))
        # 17:41: stocks and price indexes are out, total-return indexes are not. Enter, but no mark yet.
        assert s.tick(conn) is True
        b = batch()
        assert b["status"] == "tracking" and b["error"] is None and b["entry"]["date"] == day
        assert b["entry"]["prices"][code] == {"filled": True, "open": 24.94, "adj": 13.2697}
        entry = b["entry"]
        assert "latest" not in b["marks"] and "checked" not in b["marks"] and s.returns(b) is None
        assert s.tick(conn) is False  # throttled for RETRY_MINUTES

        # 18:12: only one benchmark has published; still no mark.
        market.published = {"H00906.CSI"}
        at("2026-10-26T18:12:00+08:00")
        assert s.tick(conn) is True
        b = batch()
        assert "latest" not in b["marks"] and "checked" not in b["marks"] and b["marks"]["attempted"] == db.now()

        # 19:31: both published. Mark the day, stop checking for it, keep the entry.
        market.published = {"H00906.CSI", "H00300.CSI"}
        at("2026-10-26T19:31:00+08:00")
        assert s.tick(conn) is True
        b = batch()
        assert b["entry"] == entry
        assert b["marks"]["checked"] == day and b["marks"]["attempted"] is None
        result = s.returns(b)
        assert result["date"] == day
        for bench in LARGE_RULE["benchmarks"]:
            assert result["values"][bench] == later[bench][0]["close"] / entry["benchmarks"][bench]["value"] - 1
        assert s.tick(conn) is False  # done for today

        # Next evening the new day's benchmarks lag again: keep the saved mark without revaluing it.
        at("2026-10-27T17:30:00+08:00")
        market.calls.clear()
        assert s.tick(conn) is True
        b2 = batch()
        assert b2["marks"]["latest"] == b["marks"]["latest"] and b2["marks"]["checked"] == day
        assert b2["marks"]["attempted"] == db.now()
        assert not {"daily", "adj_factor"} & set(market.calls)
    finally:
        conn.close()


@pytest.mark.parametrize('horizons, expected', [([0], 'closed'), ([0, 3], 'tracking')])
def test_horizon_write_closes_only_when_all_are_saved(market, tmp_path, monkeypatch, horizons, expected):
    from a_share_research import batches, reading

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat('2026-10-23T18:00:00+08:00').astimezone(tz)

    monkeypatch.setattr(s, 'datetime', Clock)
    monkeypatch.setattr(s.market, 'client', lambda: market)
    conn = db.migrate_database(tmp_path / 'terminal.db')
    try:
        # Zero-month horizon is a test-only clock parameter, not a new investment rule.
        # All entry/mark prices and benchmark inputs are the unmodified captured session.
        rule = LARGE_RULE | {'horizons_months': horizons}
        entry = {'date': DAY, 'prices': s.entry_prices(market, DAY, [CODE]),
                 'benchmarks': s.benchmark_prices(market, DAY, DAY, 'open', rule['benchmarks'])}
        universe = json.loads((Path(__file__).parent / 'data/screen-rows.json').read_text())
        conn.execute('INSERT INTO batches(status,created_at,rule,groups,entry,universe) '
                     'VALUES (?,?,?,?,?,?)',
                     ('tracking', db.now(), json.dumps(rule), json.dumps(tracked_groups([{'code':CODE}], q5=[CODE], l5=[CODE])), json.dumps(entry), json.dumps(universe)))
        assert batches.load(reading.batch(conn, 1))['universe'] == universe
        before = dict(reading.batch(conn, 1))
        writes = []
        conn.set_trace_callback(writes.append)
        assert s.tick(conn)
        row = dict(reading.batch(conn, 1))
        batch = batches.load(row)
        assert batch['status'] == expected and set(batch['marks']['horizons']) == {'0m'}
        assert batch['marks']['horizons']['0m'] == batches.returns(batch)
        assert {k: v for k, v in row.items() if k not in ('status', 'marks', 'updated_at')} == {
            k: v for k, v in before.items() if k not in ('status', 'marks', 'updated_at')}
        updates = [sql for sql in writes if sql.startswith('UPDATE batches')]
        assert len(updates) == 1 and 'marks' in updates[0] and 'status' in updates[0]
        # Invalid detail-only JSON must not enter the polling projection, even while tracking.
        conn.execute("UPDATE batches SET universe='invalid JSON', coverage='invalid JSON'")
        assert not s.tick(conn)
        conn.execute('UPDATE batches SET universe=?, coverage=NULL', (json.dumps(universe),))
        assert batches.load(reading.batch(conn, 1))['universe'] == universe
        if expected == 'closed':
            # Poison a required polling field too: a closed row must not even be selected.
            conn.execute("UPDATE batches SET rule='invalid JSON'")
            def forbidden():
                pytest.fail('closed batch requested a market provider')
            monkeypatch.setattr(s.market, 'client', forbidden)
            changes = conn.total_changes
            assert not s.tick(conn)
            assert conn.total_changes == changes
    finally:
        conn.close()


def test_entry_prices_and_mark_on_reject_duplicate_ts_code(market):
    dup = copy.deepcopy(market.data)
    dup["daily"].append(dict(dup["daily"][0]))
    market.data = dup
    with pytest.raises(s.ScreenError, match="重复证券代码"):
        s.entry_prices(market, DAY, [CODE])

    batch = {"entry": {"date": DAY, "prices": {CODE: {"filled": True, "open": 10.0, "adj": 1.0}}},
             "rule": LARGE_RULE}
    with pytest.raises(s.ScreenError, match="重复证券代码"):
        s.mark_on(market, batch, DAY)
