"""Persistence/transport contracts with an explicitly synthetic empty account; no market calls."""
from copy import deepcopy
import sqlite3
import threading

import pytest

from a_share_research import api_keys, db
from a_share_research.policy import registry, service
from support.policy import bind_empty_ledger, scoped_parameters


def run(setup, request_id='monitor-once', expected=None):
    path,conn,principals,_,activation,_,_=setup
    return service.evaluate_monitor(conn,principals['assistant'],path,request_id,activation['id'] if expected is None else expected)


def test_capture_receipt_binds_identity_source_inputs_and_is_idempotent(policy_setup):
    setup = policy_setup
    path,conn,principals,manifest,activation,bundle,captured=setup
    result=run(setup)
    assert result['mode']=='service_monitor_capture'
    assert result['identity']==manifest['identity'] and result['activation_id']==activation['id']
    assert result['input']==bundle.model_dump(mode='json')
    assert 'input_hash' not in result and 'result_hash' not in result
    context=result['capture_context']
    assert context['source']['account_id']=='a'
    assert context['request']=={'action':'policy.monitor','expected_activation_id':activation['id']}
    assert context['source']==service.watermarks(conn)
    assert run(setup)==result
    assert len(captured)==1
    registry.activate(conn,manifest['identity'],expected_id=activation['id'],
                      request_id='next-after-receipt',reason='receipt lookup must precede pointer check')
    assert run(setup)==result and len(captured)==1
    with pytest.raises(registry.PolicyError) as changed: run(setup, 'no-original-receipt')
    assert changed.value.code == 'policy_activation_changed'
    assert len(captured)==1
    assert registry.evaluation(conn,principals['assistant'],result['id'])==result
    assert registry.inspect(conn)==[]


@pytest.mark.parametrize('case',['missing','wrong-pointer','unauthorized'])
def test_invalid_source_or_access_fails_before_collection(policy_setup,case):
    setup = policy_setup
    path,conn,principals,_,_,_,captured=setup
    if case=='missing': conn.execute('UPDATE account_books SET is_bound=0')
    if case=='unauthorized': assert api_keys.revoke(conn, principals['assistant'].key_id)
    with pytest.raises(registry.PolicyError) as error:
        run(setup,expected=999 if case=='wrong-pointer' else None)
    assert error.value.code is None
    assert captured==[]
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0]==0


def test_no_activation_never_collects(policy_setup):
    setup = policy_setup
    _,conn,_,_,_,_,captured=setup
    conn.execute('DROP TRIGGER policy_activations_no_delete')
    conn.execute('DELETE FROM policy_activations')
    with pytest.raises(registry.PolicyError,match='登记并启用') as error:
        run(setup)
    assert error.value.code is None
    assert captured==[]


@pytest.mark.parametrize('change', ['policy','source','revocation','both'])
def test_changes_during_capture_reject_without_receipt(policy_setup,monkeypatch,change):
    path,conn,principals,manifest,activation,bundle,_=policy_setup
    def collect(*args):
        other=db.migrate_database(path)
        try:
            if change in ('policy','both'):
                registry.activate(other,manifest['identity'],expected_id=activation['id'],request_id='next',reason='changed')
            if change in ('source','both'):
                other.execute('UPDATE account_books SET is_bound=0')
            if change=='revocation':
                api_keys.revoke(other,principals['assistant'].key_id)
        finally:
            other.close()
        return bundle
    monkeypatch.setattr(service,'_collect',collect)
    with pytest.raises(registry.PolicyError):
        run(policy_setup)
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0]==0


def test_storage_fault_does_not_save_receipt(policy_setup):
    conn=policy_setup[1]
    conn.execute("CREATE TRIGGER fail_capture BEFORE INSERT ON policy_evaluations BEGIN SELECT RAISE(ABORT,'disk fault'); END")
    with pytest.raises(sqlite3.IntegrityError,match='disk fault'):
        run(policy_setup)
    assert not conn.in_transaction
    assert conn.execute('SELECT count(*) FROM policy_evaluations').fetchone()[0]==0


def test_internally_balanced_cash_tamper_cannot_increase_sizing_budget(policy_setup):
    from a_share_research import gate
    from a_share_research.policy.models import MonitorSnapshot

    path, conn, principals, _, active, _, _ = policy_setup
    saved = run(policy_setup)
    account = saved["result"]["account"]
    account["ledger_cash"] = account["portfolio_value"] = "1000000"
    account["denominator_components"]["account_value"] = "1000000"
    MonitorSnapshot.model_validate(saved["result"])  # internally consistent, but not the frozen input
    conn.execute("DROP TRIGGER policy_evaluations_no_update")
    conn.execute("UPDATE policy_evaluations SET result=? WHERE id=?", (gate.canonical(saved["result"]), saved["id"]))
    with pytest.raises(registry.PolicyError, match="评估记录或采集来源损坏"):
        service.position_size(conn, principals["assistant"], path, "cash", active["id"], saved["id"],
                              dict(code="600900", price=29.5, framework="A"))
    assert registry.inspect(conn)
    assert conn.execute("SELECT count(*) FROM policy_evaluations").fetchone()[0] == 1


@pytest.mark.parametrize("action", ["monitor", "daily_brief"])
@pytest.mark.parametrize("tamper", ["action", "fresh", "quote_day", "now", "offset"])
def test_cross_day_signal_cannot_be_promoted_on_read(policy_setup, action, tamper):
    from datetime import date, datetime
    from decimal import Decimal

    from a_share_research import gate, overview
    from a_share_research.policy.domain import PriceQuote
    from a_share_research.tools.registry import Context, ToolError, invoke
    from policy.helpers import stock

    path, conn, principals, _, active, bundle, _ = policy_setup
    bundle.now = datetime.fromisoformat("2026-12-06T10:00:00+08:00")
    if tamper == "offset":
        bundle.now = datetime.fromisoformat("2026-12-05T08:00:00+08:00")
    bundle.quote_day = date(2026, 12, 4)
    position = stock(shares=500)
    condition, = position.analysis.l3_conditions
    condition.status, condition.action_level = "triggered", "exit"
    bundle.cycles = [position]
    bundle.ledger_cash = Decimal(950000)
    bundle.quotes = {"600036": PriceQuote(price=100, quote_date="2026-12-04", quote_time="15:00:03",
                                           previous_close=100, industry_change_pct=0, source="sina")}
    ctx = Context(conn, path, principals["assistant"])
    request = dict(request_id="weekend", expected_activation_id=active["id"])
    evaluate = service.evaluate_monitor if action == "monitor" else service.evaluate_daily_brief
    saved = evaluate(conn, principals["assistant"], path, **request)
    args = dict(evaluation_id=saved["id"])
    assert invoke(ctx, "policy_evaluation", args)["data"] == saved
    result, inputs = saved["result"], saved["input"]
    snapshot = result if action == "monitor" else result["snapshot"]
    assert snapshot["action_status"] == "review_candidate" and snapshot["data_status"] == "complete"
    assert any(item["candidate"] == "trade" for item in snapshot["escalations"])
    if tamper == "offset":
        snapshot.update(as_of="2026-12-04T23:00:00-01:00", action_status="trade_candidate", requires_user_confirmation=True)
        snapshot["holdings"][0]["quote"]["status"] = "fresh"
    elif tamper == "action":
        snapshot.update(action_status="trade_candidate", requires_user_confirmation=True)
    elif tamper == "fresh":
        snapshot["holdings"][0]["quote"]["status"] = "fresh"
    elif tamper == "quote_day":
        inputs["quote_day"] = "2026-12-06"
    else:
        inputs["now"] = "2026-12-06T11:00:00+08:00"
    conn.execute("DROP TRIGGER policy_evaluations_no_update")
    conn.execute("UPDATE policy_evaluations SET input=?,result=? WHERE id=?",
                 (gate.canonical(inputs), gate.canonical(result), saved["id"]))
    with pytest.raises(ToolError) as rejected:
        invoke(ctx, "policy_evaluation", args)
    assert rejected.value.status == 409
    with pytest.raises(registry.PolicyError, match="评估记录或采集来源损坏"):
        evaluate(conn, principals["assistant"], path, **request)
    if action == "monitor":
        with pytest.raises(overview.research_queries.RequestError) as caught:
            overview.monitor_detail(conn, saved["id"])
        assert caught.value.status == 409
        for tool, proposal in [("position_size", dict(code="600900", price=29.5, framework="A")),
                               ("portfolio_scenario", dict(sales={"600036": 100}, fees=5.0))]:
            with pytest.raises(registry.PolicyError, match="评估记录或采集来源损坏"):
                getattr(service, tool)(conn, principals["assistant"], path, tool, active["id"], saved["id"], proposal)
    assert registry.inspect(conn)
    assert conn.execute("SELECT count(*) FROM policy_evaluations").fetchone()[0] == 1


def test_context_tamper_is_found_in_read_and_inspection(policy_setup):
    setup = policy_setup
    _,conn,principals,_,_,_,_=setup
    result=run(setup)
    conn.execute('DROP TRIGGER policy_evaluations_no_update')
    conn.execute("UPDATE policy_evaluations SET capture_context='{}'")
    with pytest.raises(registry.PolicyError,match='损坏'):
        registry.evaluation(conn,principals['assistant'],result['id'])
    assert registry.inspect(conn)


def test_concurrent_same_request_returns_one_committed_receipt(policy_setup,monkeypatch):
    setup = policy_setup
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    path,conn,principals,_,activation,bundle,_=setup
    barrier=Barrier(2)
    def capture(*a,**k):
        barrier.wait(timeout=5)
        return deepcopy(bundle)
    monkeypatch.setattr(service,'_collect',capture)
    def invoke(_):
        other=sqlite3.connect(path,isolation_level=None,timeout=5)
        other.row_factory=sqlite3.Row
        other.execute('PRAGMA foreign_keys=ON')
        try: return service.evaluate_monitor(other,principals['assistant'],path,'concurrent',activation['id'])
        finally: other.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(invoke,range(2)))
    assert results[0]==results[1]
    assert conn.execute('SELECT COUNT(*) FROM policy_evaluations').fetchone()[0]==1
    assert registry.inspect(conn)==[]


def test_capture_deadline_returns_504_without_waiting_for_the_collector(policy_setup,monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(service, 'CAPTURE_TIMEOUT', 0.05)
    monkeypatch.setattr(service, '_collect', lambda *args: release.wait(5))
    try:
        with pytest.raises(registry.PolicyError) as error:
            run(policy_setup)
        assert error.value.status == 504
        assert policy_setup[1].execute('SELECT count(*) FROM policy_evaluations').fetchone()[0]==0
    finally:
        release.set()


@pytest.mark.parametrize('failure',[ValueError,OSError])
def test_collector_failure_never_echoes_details(policy_setup,monkeypatch,caplog,failure):
    def collect(*args):
        raise failure('private-provider-detail')
    monkeypatch.setattr(service, '_collect',collect)
    with pytest.raises(registry.PolicyError) as error:
        run(policy_setup)
    assert error.value.status == 503 and 'private-provider-detail' not in str(error.value)
    assert failure.__name__ in caplog.text and 'private-provider-detail' not in caplog.text


def test_real_capture_with_explicit_empty_account_needs_no_market_request(tmp_path):
    path=tmp_path/'app.db'
    with db.migrate_database(path) as conn:
        principal=api_keys.authenticate(conn,api_keys.create(conn,'empty-collector'))
        bind_empty_ledger(conn,principal,tmp_path)
        params=scoped_parameters()
        manifest=registry.register(conn,params)
        active=registry.activate(conn,manifest['identity'],expected_id=0,request_id='start',reason='test')
        saved=service.evaluate_monitor(conn,principal,path,'empty',active['id'])
        assert saved['input']['quotes']=={} and saved['input']['cycles']==[]
        assert saved['input']['industry_result'] is None
        assert saved['result']['account']['portfolio_value']=='10000'


def test_changed_machine_code_survives_tools_mapping_but_no_other_conflict(policy_setup):
    setup = policy_setup
    from a_share_research.tools.registry import Context, ToolError, invoke
    path, conn, principals, manifest, activation, _, _ = setup
    registry.activate(conn, manifest['identity'], expected_id=activation['id'],
                      request_id='new-pointer', reason='test exact machine rejection')
    ctx = Context(conn, path, principals['assistant'])
    with pytest.raises(ToolError) as caught:
        invoke(ctx, 'policy_monitor', dict(request_id='no-receipt', expected_activation_id=activation['id']))
    assert caught.value.status == 409 and caught.value.code == 'policy_activation_changed'
    with pytest.raises(ToolError) as caught:
        invoke(ctx, 'policy_monitor', dict(request_id='unknown-pointer', expected_activation_id=999))
    assert caught.value.code == 'conflict'
