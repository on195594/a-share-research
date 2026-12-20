import pytest


@pytest.fixture
def bind_account():
    from a_share_research.account import ledger

    return ledger.bind_account


@pytest.fixture(scope="session")
def local_pi():
    """Use the actual local packages for integration tests; a broken install is not a skip."""
    import os
    from pathlib import Path
    from a_share_research import runner_process

    agent = Path(os.environ.get("PI_AGENT_DIR", Path.home() / ".pi/agent"))
    if os.environ.get("PI_RUNTIME") or (agent / "install").exists():
        return runner_process.resolve_pi_runtime()
    return None


@pytest.fixture(scope="session")
def pi_releases(tmp_path_factory):
    """Only package identities; Python task tests inject the runner instead of loading Pi."""
    import json

    releases = tmp_path_factory.mktemp("pi") / "releases"
    for version in ("1.9.1", "1.10.0"):
        root = releases / version / "node_modules" / "@earendil-works" / "pi-coding-agent"
        root.mkdir(parents=True)
        (root / "package.json").write_text(json.dumps({"name": "@earendil-works/pi-coding-agent", "version": version}))
    return releases


@pytest.fixture(autouse=True)
def offline_pi(monkeypatch, pi_releases):
    monkeypatch.setenv("PI_RUNTIME", str(pi_releases / "1.9.1"))


@pytest.fixture
def pi_pointer(tmp_path, monkeypatch, pi_releases):
    import shutil

    agent = tmp_path / "pi-agent"
    install = agent / "install"
    shutil.copytree(pi_releases, install / "releases")
    pointer = install / "current-version"
    pointer.write_text("1.9.1\n")
    monkeypatch.setenv("PI_AGENT_DIR", str(agent))
    monkeypatch.delenv("PI_RUNTIME", raising=False)
    return pointer


@pytest.fixture(autouse=True)
def isolate_tushare_cache(monkeypatch, tmp_path):
    # Offline market replays may change between calls; never read/write the owner's cache.
    from a_share_research import db
    monkeypatch.setattr(db, "DATA", tmp_path / "data")
    monkeypatch.setenv("TUSHARE_CACHE", "0")


@pytest.fixture
def annual_clock(monkeypatch):
    import json
    from datetime import date
    from pathlib import Path
    from a_share_research import db
    from a_share_research.market import CloseHistory

    captured = json.loads((Path(__file__).parent / "data/backtest-dates.json").read_text())
    days = {date.fromisoformat(day) for day in captured["days"]}

    def trading_days(self, start, end):
        assert min(days) <= start <= end <= max(days)
        return {day for day in days if start <= day <= end}

    monkeypatch.setattr(CloseHistory, "trading_days", trading_days)
    clock = ["2026-05-08T20:00:00+08:00"]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    return clock


@pytest.fixture
def web_module(tmp_path, monkeypatch):
    from a_share_research import db

    monkeypatch.setattr(db, "DATA", tmp_path)
    monkeypatch.setenv("DEV_LOGIN", "1")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://127.0.0.1:8627")
    monkeypatch.setenv("SESSION_SECRET", "isolated-web-connection-" * 2)
    db.migrate_database().close()

    # Keep the routers and compiled templates; isolate the app, gate and database per test.
    from a_share_research import web

    monkeypatch.setattr(web, "settings", web.Settings.from_env())
    monkeypatch.setattr(web, "conn", web.ThreadLocalConnectionProxy())
    monkeypatch.setattr(web, "app", web.create_app())
    try:
        yield web
    finally:
        web.conn.close()


@pytest.fixture
def web(web_module):
    from support.continuation import load
    load(web_module.conn)
    return web_module


@pytest.fixture
def mcp_app(web_module):
    from dataclasses import replace
    from support.mcp import ORIGIN

    def build(database, *, gate=None, base_url=ORIGIN):
        settings = replace(web_module.settings, base_url=base_url, dev_login=False)
        return web_module.create_app(database, gate=gate, settings_override=settings)

    return build


@pytest.fixture
def server(web_module):
    """Single-browser HTTP tests use the real ASGI app without starting Uvicorn."""
    from fastapi.testclient import TestClient
    from a_share_research import api_keys

    url = web_module.settings.base_url
    token = api_keys.create(web_module.conn, 'isolated-http-test')
    with TestClient(web_module.app, base_url=url, follow_redirects=False,
                    headers={'Authorization': 'Bearer ' + token}) as client:
        yield web_module.conn, client, url


@pytest.fixture
def reading_server(server):
    from support.delivery import saved

    conn, client, url = server
    _, report = saved(conn)
    return conn, client, url, report


@pytest.fixture
def mcp_tools(tmp_path, mcp_app):
    from fastapi.testclient import TestClient
    from support.mcp import ORIGIN

    with TestClient(mcp_app(tmp_path / "app.db"), base_url=ORIGIN) as client:
        yield client


@pytest.fixture
def scan_db(tmp_path):
    from a_share_research import db

    connection = db.migrate_database(tmp_path / 'scans.db')
    yield connection
    connection.close()


@pytest.fixture
def conn(scan_db):
    from support.continuation import load

    load(scan_db)
    return scan_db


@pytest.fixture
def disclosure_replay(conn):
    from support.scans import replay_disclosure

    return replay_disclosure(conn)


@pytest.fixture
def policy_setup(tmp_path, monkeypatch):
    from datetime import datetime

    from a_share_research import api_keys, db
    from a_share_research.policy import registry, service
    from support.policy import bind_empty_ledger, scoped_parameters

    path=tmp_path/'app.db'
    conn=db.migrate_database(path)
    principals={role:api_keys.authenticate(conn,api_keys.create(conn,role,role=role))
                for role in ('owner','assistant')}
    parameters=scoped_parameters()
    manifest=registry.register(conn,parameters)
    activation=registry.activate(conn,manifest['identity'],expected_id=0,
                                 request_id='structural-activation',reason='empty-account transport fixture')
    bind_empty_ledger(conn, principals['owner'], tmp_path)
    now = datetime.fromisoformat(db.now())
    bundle = service.Capture(cycles=[], quotes={}, now=now, quote_day=now.date(), ledger_cash=10000,
                             risk_policy=parameters, account_scope='real', research_result={'status': 'ok', 'cards': []})
    captured = []

    def capture(inputs, action, database):
        assert not conn.in_transaction
        captured.append((database, inputs.risk_policy))
        return bundle.model_copy(deep=True, update={'previous_state': inputs.previous_state})

    monkeypatch.setattr(service, '_collect', capture)
    yield path,conn,principals,manifest,activation,bundle,captured
    conn.close()


@pytest.fixture
def ledger_monitor(bound_book, monkeypatch):
    from a_share_research import api_keys
    from a_share_research.policy import registry, service
    from support.policy import NOW, scoped_parameters

    path, conn, principal, directory, sha = bound_book
    owner = api_keys.authenticate(conn, api_keys.create(conn, 'ledger-monitor-owner', role='owner'))
    manifest = registry.register(conn, scoped_parameters())
    active = registry.activate(conn, manifest['identity'], expected_id=0,
                               request_id='ledger-monitor-activate', reason='structural ledger collector')
    calls = []

    def collect(capture, action, database):
        assert not conn.in_transaction
        calls.append(capture)
        capture.now = NOW
        capture.quote_day = NOW.date()
        return capture

    monkeypatch.setattr(service, '_collect', collect)
    return bound_book,owner,active,calls


@pytest.fixture
def bound_book(tmp_path):
    from support.policy import policy_input_book

    yield from policy_input_book(tmp_path)


@pytest.fixture
def owner_request(web):
    from support.web import page_request

    cookie = web.auth.start_session().headers["set-cookie"].split(";", 1)[0]
    return lambda path, **kwargs: page_request(path, cookie=cookie, **kwargs)


@pytest.fixture
def backup_source(tmp_path):
    from datetime import datetime
    from decimal import Decimal

    from a_share_research import api_keys, db
    from a_share_research.account import evidence, ledger, position_store
    from support.backup import research_db

    directory = tmp_path / 'source'
    directory.mkdir(mode=0o700)
    conn, run = research_db(directory, bind=False)
    token = api_keys.create(conn, 'invented-backup-account')
    principal = api_keys.authenticate(conn, token)
    sha = evidence.store(directory / 'account-evidence', b'INVENTED ACCOUNT OPENING; NOT BROKER OR INVESTMENT EVIDENCE')
    ledger.initialize(conn, principal, 'structural', dict(positions={}, cash='10000'),
        datetime.fromisoformat('2026-11-01T00:00:00+08:00'), directory / 'account-evidence', sha, tolerance=Decimal(0))
    position_store.initialize(conn, principal, 'structural', [], directory / 'account-evidence', [sha])
    ledger.bind_account(conn, 'structural')
    # Allocate and delete a run so preserving sqlite_sequence is observably different from MAX(id).
    removed = db.create_run(conn, '600001', status='queued')
    conn.execute('DELETE FROM runs WHERE id=?', (removed,))
    yield directory, conn, principal, sha, run
    conn.close()


@pytest.fixture
def book(tmp_path):
    from datetime import datetime
    from decimal import Decimal

    from a_share_research import api_keys, db
    from a_share_research.account import evidence, ledger
    from a_share_research.account.reconciliation import Opening

    conn = db.migrate_database(tmp_path / 'app.db')
    principal = api_keys.authenticate(conn, api_keys.create(conn, 'account'))
    directory = tmp_path / 'evidence'
    sha = evidence.store(directory, b'Structural account test evidence, not a broker statement')
    ledger.initialize(conn, principal, 'a', Opening(positions={}, cash='200000'),
                      datetime.fromisoformat('2026-10-01T00:00:00+08:00'), directory, sha, tolerance=Decimal('0'))
    yield conn, principal, directory, sha
    conn.close()
