"""Structural position replay and cost-basis store contracts; no broker or investment evidence."""
from decimal import Decimal, localcontext
import json
import sqlite3

import pytest
from pydantic import ValidationError

from a_share_research import api_keys, gate
from a_share_research.account import evidence, ledger, positions, position_store
from a_share_research.account.positions import MissingBasis, PositionEntry, PositionSeed, replay
from a_share_research.account.reconciliation import Event
from support import positions as pos_support


@pytest.fixture
def position_book(tmp_path):
    from support.positions import cost_book

    yield from cost_book(tmp_path)


def seed(**overrides):
    return PositionSeed.model_validate(dict(cycle_id='legacy:7', code='600001', shares=100, cost_price='10',
                                            buy_date='2026-01-01') | overrides)


def entry():
    return PositionEntry(name='Structural fixture')


def event(kind, day='2026-11-11', **overrides):
    values = dict(kind=kind, occurred_at=day + 'T10:00:00+08:00')
    if kind in ('buy', 'sell', 'dividend', 'adjustment'):
        values['code'] = '600001'
    return Event.model_validate(values | overrides)


def reopened_records():
    return [('close', event('sell', shares=100, price='12')),
            ('reopen', event('buy', '2026-11-12', shares=50, price='9')),
            ('dividend', event('dividend', '2026-11-13', cash='20'))]


# --- Pure position replay ---


def test_seed_keeps_explicit_cost_and_does_not_invent_historical_cashflows():
    result = replay([seed()], [], {})
    cycle = result['cycles'][0]
    assert result['positions'] == {'600001': 100}
    assert cycle['cost_price'] == '10' and cycle['cycle_id'] == 'legacy:7'
    assert all(Decimal(cycle[field]) == 0 for field in ('invested_since_opening', 'sale_cash_since_opening',
                                                          'dividends_since_opening', 'realized_pnl_since_opening'))
    assert result['cash_flow_scope'] == 'since_opening'


def test_seeded_partial_sale_buy_dividend_split_preserves_economic_cost():
    result = replay([seed()], [('sell', event('sell', shares=20, price='12', fees='1', tax='1')),
                               ('buy', event('buy', shares=20, price='20', fees='5')),
                               ('dividend', event('dividend', cash='30')), ('split', event('adjustment', shares=100))], {})
    cycle = result['cycles'][0]
    assert result['positions'] == {'600001': 200}
    assert cycle['cost_price'] == '6.025'
    assert cycle['realized_pnl_since_opening'] == '38'
    assert cycle['invested_since_opening'] == '405'
    assert cycle['sale_cash_since_opening'] == '238'
    assert cycle['dividends_since_opening'] == '30'
    assert result['events'][0]['realized_pnl'] == '38'
    assert {r['cycle_id'] for r in result['events']} == {'legacy:7'}


def test_close_and_reopen_has_stable_new_identity_and_explicit_policy():
    result = replay([seed()], [('close', event('sell', shares=100, price='12')),
                               ('reopen', event('buy', '2026-11-12', shares=50, price='9', fees='5'))], {'reopen': entry()})
    old, new = result['cycles']
    assert old['shares'] == 0 and old['exit_date'] == '2026-11-11' and old['exit_price'] == '12'
    assert new['cycle_id'] == 'event:reopen'
    assert new['name'] == 'Structural fixture' and new['cost_price'] == '9.1'
    assert result['positions'] == {'600001': 50}


def test_new_opening_without_metadata_opens_an_economic_cycle():
    result = replay([], [('buy', event('buy', shares=100, price='10'))], {})
    cycle, = result['cycles']
    assert cycle['cycle_id'] == 'event:buy' and cycle['shares'] == 100 and cycle['cost_price'] == '10'
    assert cycle['name'] is None


@pytest.mark.parametrize('field', ['policy_identity', 'framework', 'framework_confident'])
def test_policy_fields_are_rejected_on_economic_entry(field):
    with pytest.raises(ValidationError):
        PositionEntry.model_validate({'name': 'structural', field: 'retired'})


@pytest.mark.parametrize('records,entries', [
    ([('buy', event('buy', shares=1, price='10'))], {'buy': entry()}),
    ([('sell', event('sell', shares=1, price='10'))], {'sell': entry()}),
    ([('cash', event('deposit', cash='10'))], {'cash': entry()}),
    ([], {'missing': entry()}),
])
def test_entry_metadata_must_not_be_silently_discarded(records, entries):
    with pytest.raises(ValueError, match='开仓元数据'):
        replay([seed()], records, entries)


@pytest.mark.parametrize('records', [
    [('oversell', event('sell', shares=101, price='10'))],
    [('zero', event('adjustment', shares=-100))],
    [('negative', event('adjustment', shares=-101))],
    [('early', event('sell', '2025-12-31', shares=1, price='10'))],
    [('close', event('sell', shares=100, price='10')), ('late_dividend', event('dividend', cash='1'))],
])
def test_impossible_or_ambiguous_cycle_changes_fail(records):
    with pytest.raises(ValueError):
        replay([seed()], records, {})


def test_cash_events_do_not_create_cycles_and_stock_without_cycle_fails():
    result = replay([], [('deposit', event('deposit', cash='100')), ('fee', event('fee', cash='1'))], {})
    assert result['cycles'] == result['events'] == [] and result['positions'] == {}
    for action in (event('sell', shares=1, price='10'), event('dividend', cash='1'), event('adjustment', shares=1)):
        with pytest.raises(ValueError, match='活动生命周期'):
            replay([], [('stock', action)], {})


def test_same_time_input_order_and_chronological_sort_are_preserved():
    sell = event('sell', '2026-11-12', shares=100, price='10')
    buy = event('buy', '2026-11-11', shares=100, price='10')
    result = replay([], [('sell', sell), ('buy', buy)], {'buy': entry()})
    assert [r['business_id'] for r in result['events']] == ['buy', 'sell']
    with pytest.raises(ValueError, match='活动生命周期'):
        replay([], [('sell', event('sell', shares=100, price='10')), ('buy', buy)], {'buy': entry()})


def test_duplicate_seed_ids_codes_and_business_ids_are_rejected():
    for second in (seed(cycle_id='different'), seed(code='600002')):
        with pytest.raises(ValueError, match='重复'):
            replay([seed(), second], [], {})
    with pytest.raises(ValueError, match='业务身份重复'):
        replay([seed()], [('dup', event('dividend', cash='1'))] * 2, {})
    with pytest.raises(ValueError, match='身份与已有周期冲突'):
        replay([seed(cycle_id='event:reopen')], [('close', event('sell', shares=100, price='10')),
                                                ('reopen', event('buy', shares=100, price='10'))], {'reopen': entry()})


def test_fixed_decimal_context_and_inputs_remain_unchanged():
    opening = seed()
    buy = event('buy', shares=1, price='11')
    with localcontext() as context:
        context.prec = 6
        a = replay([opening], [('buy', buy)], {})
    with localcontext() as context:
        context.prec = 40
        b = replay([opening], [('buy', buy)], {})
    assert a == b
    assert opening.shares == 100 and opening.cost_price == Decimal('10') and buy.shares == 1


@pytest.mark.parametrize('overrides', [{'shares': True}, {'shares': 0}, {'cost_price': 0}, {'cost_price': 'NaN'},
                                       {'cycle_id': ' '}, {'policy_identity': ''}])
def test_invalid_opening_basis_is_rejected(overrides):
    with pytest.raises(ValidationError):
        seed(**overrides)


def test_reopened_and_closed_cycle_dividend_binding():
    with pytest.raises(MissingBasis, match='明确指定周期'):
        replay([seed()], reopened_records(), {'reopen': entry()})

    paid_old = replay([seed()], reopened_records(), {'reopen': entry()}, dividend_cycles={'dividend': 'legacy:7'})
    old, new = paid_old['cycles']
    assert old['shares'] == 0 and old['exit_date'] == '2026-11-11' and old['exit_price'] == '12'
    assert old['dividends_since_opening'] == '20' and new['dividends_since_opening'] == '0'
    assert paid_old['positions'] == {'600001': 50}
    assert paid_old['events'][-1]['cycle_id'] == 'legacy:7'
    assert paid_old['events'][-1]['before_shares'] == paid_old['events'][-1]['after_shares'] == 0

    paid_new = replay([seed()], reopened_records(), {'reopen': entry()}, dividend_cycles={'dividend': 'event:reopen'})
    old_new, new_new = paid_new['cycles']
    assert old_new['dividends_since_opening'] == '0' and new_new['dividends_since_opening'] == '20'

    closed_only = reopened_records()[::2]
    with pytest.raises(MissingBasis):
        replay([seed()], closed_only, {})
    bound_closed = replay([seed()], closed_only, {}, dividend_cycles={'dividend': 'legacy:7'})
    assert bound_closed['positions'] == {} and bound_closed['cycles'][0]['dividends_since_opening'] == '20'


@pytest.mark.parametrize('bindings', [
    {'missing': 'legacy:7'}, {'close': 'legacy:7'}, {'reopen': 'legacy:7'},
    {'dividend': 'missing'}, {'dividend': ''},
])
def test_dividend_binding_must_name_existing_dividend_and_cycle(bindings):
    with pytest.raises(ValueError, match='分红归属'):
        replay([seed()], reopened_records(), {'reopen': entry()}, dividend_cycles=bindings)


def test_dividend_binding_rejects_wrong_company_and_pre_buy_date():
    extra = seed(code='600002', cycle_id='legacy:8')
    with pytest.raises(ValueError, match='公司不匹配'):
        replay([seed(), extra], reopened_records(), {'reopen': entry()}, dividend_cycles={'dividend': 'legacy:8'})
    with pytest.raises(ValueError, match='早于'):
        replay([seed()], [('early', event('dividend', '2025-12-31', cash='1'))], {},
               dividend_cycles={'early': 'legacy:7'})


def test_dividend_cannot_bind_future_unopened_cycle():
    records = [('dividend', event('dividend', cash='1')), ('buy', event('buy', '2026-11-12', shares=1, price='10'))]
    with pytest.raises(ValueError, match='周期不存在'):
        replay([], records, {'buy': entry()}, dividend_cycles={'dividend': 'event:buy'})


# --- Cost-basis SQLite store ---


def test_explicit_seed_is_idempotent_immutable_and_not_lifetime_cashflow(position_book):
    book = position_book
    first = pos_support.initialize(book)
    assert pos_support.initialize(book) == first
    assert first['cash_flow_scope'] == 'since_opening'
    cycle = first['projection']['cycles'][0]
    assert cycle['cycle_id'] == 'legacy:1' and cycle['name'] == 'Structural'
    assert cycle['cost_price'] == '10' and cycle['invested_since_opening'] == '0'
    assert cycle['realized_pnl_since_opening'] == cycle['dividends_since_opening'] == '0'
    with pytest.raises(ledger.LedgerError, match='不能覆盖'):
        pos_support.initialize(book, [pos_support.seed(cost_price='11')])
    for sql in ('UPDATE account_books SET cost_basis=cost_basis', 'DELETE FROM account_books'):
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            book[0].execute(sql)


@pytest.mark.parametrize('seeds,match', [([pos_support.seed(shares=99)], '股数'), ([pos_support.seed(buy_date='2026-11-02')], '日期')])
def test_seed_quantity_and_date_must_match_account_opening(position_book, seeds, match):
    book = position_book
    with pytest.raises(ledger.LedgerError, match=match):
        pos_support.initialize(book, seeds)
    assert book[0].execute('SELECT count(cost_basis) FROM account_books').fetchone()[0] == 0


def test_missing_evidence_or_late_initialization_is_rejected(position_book):
    book = position_book
    with pytest.raises(ledger.LedgerError, match='证据'):
        pos_support.initialize(book, hashes=[])
    with pytest.raises(evidence.EvidenceError):
        pos_support.initialize(book, hashes=['0' * 64])
    assert pos_support.submit(book, pos_support.batch(book, [pos_support.event()]))['status'] == 'posted'
    with pytest.raises(ledger.LedgerError, match='首笔入账前'):
        pos_support.initialize(book)


def test_buy_partial_and_full_sell_then_reopen_without_context_cannot_be_backfilled(position_book):
    book = position_book
    before = pos_support.initialize(book)
    value = pos_support.batch(book, [pos_support.event()])
    bought = pos_support.submit(book, value)
    assert bought['status'] == 'posted' and bought['position_before'] == before['projection']
    assert bought['position_after'] == pos_support.state(book)['projection'] and pos_support.state(book)['version'] == 1
    assert pos_support.state(book)['projection']['cycles'][0]['cost_price'] == '11'
    assert pos_support.submit(book, value) == bought
    sold = pos_support.submit(book, pos_support.batch(book, [pos_support.event('sell', shares=50, price='15', broker_id='sell-1', occurred_at='2026-11-03T10:00:00')], version=1, shares=150, cash='9550'))
    assert sold['status'] == 'posted' and pos_support.state(book)['projection']['cycles'][0]['realized_pnl_since_opening'] == '200'
    closed = pos_support.submit(book, pos_support.batch(book, [pos_support.event('sell', shares=150, price='15', broker_id='sell-2', occurred_at='2026-11-04T10:00:00')], version=2, shares=0, cash='11800'))
    assert closed['status'] == 'posted' and pos_support.state(book)['projection']['cycles'][0]['exit_date'] == '2026-11-04'
    reopen = pos_support.event(price='14', broker_id='reopen', occurred_at='2026-11-05T10:00:00')
    bare = pos_support.batch(book, [reopen], version=3, shares=100, cash='10400')
    opened = pos_support.submit(book, bare)
    assert opened['status'] == 'posted' and pos_support.submit(book, bare) == opened and pos_support.state(book)['version'] == 4
    cycles = pos_support.state(book)['projection']['cycles']
    assert len(cycles) == 2 and cycles[0]['shares'] == 0 and cycles[1]['shares'] == 100
    assert cycles[1]['name'] is None and cycles[1]['cycle_id'].startswith('event:')
    assert position_store.inspect(book[0]) == []
    projection = pos_support.state(book)['projection']
    backfill = pos_support.batch(book, [reopen], version=4, shares=100, cash='10400', entries={'0': {'name': 'Structural'}})
    rejected = pos_support.submit(book, backfill)
    assert rejected['status'] == 'conflict' and rejected['problems'][0]['field'] == 'position_entries'
    assert pos_support.state(book)['version'] == 4 and pos_support.state(book)['projection'] == projection
    reopen_id, = book[0].execute('SELECT max(id) FROM account_journal').fetchone()
    ready = backfill.model_copy(update={'void_event_ids': [reopen_id]})
    result = pos_support.submit(book, ready)
    assert result['status'] == 'posted' and pos_support.submit(book, ready) == result and pos_support.state(book)['version'] == 5
    cycles = pos_support.state(book)['projection']['cycles']
    assert len(cycles) == 2 and cycles[1]['name'] == 'Structural'
    assert position_store.inspect(book[0]) == []
    changed = ready.model_copy(update={'expected_version': 5, 'void_event_ids': [], 'position_entries': {'0': positions.PositionEntry(name='different-name')}})
    assert pos_support.submit(book, changed)['status'] == 'conflict'
    assert pos_support.state(book)['version'] == 5


def test_void_replace_replays_cost_and_retains_original_receipt(position_book):
    book = position_book
    pos_support.initialize(book)
    first = pos_support.submit(book, pos_support.batch(book, [pos_support.event()]))
    journal = book[0].execute('SELECT id,event FROM account_journal').fetchone()
    corrected = pos_support.submit(book, pos_support.batch(book, [pos_support.event(price='14')], version=1, cash='8600', voids=[journal['id']]))
    assert corrected['status'] == 'posted' and corrected['voided'] == 1
    assert pos_support.state(book)['projection']['cycles'][0]['cost_price'] == '12'
    assert book[0].execute('SELECT event FROM account_journal WHERE id=?', (journal['id'],)).fetchone()[0] == journal['event']
    assert ledger.receipt(book[0], book[1], 'a', first['receipt_id']) == first
    assert position_store.inspect(book[0]) == []


def test_projection_sql_failure_rolls_back_financial_events_and_records_failure(position_book):
    book = position_book
    before = pos_support.initialize(book)
    book[0].execute("CREATE TRIGGER reject_position BEFORE UPDATE OF cost_projection ON account_books BEGIN SELECT RAISE(ABORT,'structural projection failure'); END")
    value = pos_support.batch(book, [pos_support.event()])
    failed = pos_support.submit(book, value)
    assert failed['status'] == 'service_failure' and pos_support.state(book) == before
    assert ledger.receipt(book[0], book[1], 'a', failed['receipt_id']) == failed
    assert book[0].execute('SELECT count(*) FROM account_journal').fetchone()[0] == 0
    assert book[0].execute("SELECT count(*) FROM account_batches WHERE status='posted'").fetchone()[0] == 0
    assert ledger.state(book[0], book[1], 'a')['version'] == 0
    book[0].execute('DROP TRIGGER reject_position')
    assert pos_support.submit(book, value)['status'] == 'posted'
    assert position_store.inspect(book[0]) == []


def test_revoked_key_cannot_read_costs(position_book):
    conn, denied, _, _ = position_book
    assert api_keys.revoke(conn, denied.key_id)
    with pytest.raises(ledger.LedgerError) as caught:
        position_store.state(conn, denied, 'a')
    assert caught.value.status == 403


def test_integrity_detects_modified_cost_projection(position_book):
    book = position_book
    pos_support.initialize(book)
    pos_support.submit(book, pos_support.batch(book, [pos_support.event()]))
    assert position_store.inspect(book[0]) == []
    corrupted = pos_support.state(book)['projection']
    corrupted['cycles'][0]['cost_price'] = '999'
    book[0].execute('UPDATE account_books SET cost_projection=?', (gate.canonical(corrupted),))
    assert any('重放不一致' in problem for problem in position_store.inspect(book[0]))


def test_position_entries_preserve_legacy_batch_hashes(position_book):
    book = position_book
    bare = pos_support.batch(book, [pos_support.event()])
    dumped = bare.model_dump(mode='json')
    assert 'position_entries' not in dumped
    legacy_bare = dict(expected_version=0, events=[pos_support.event().model_dump(mode='json')], void_event_ids=[],
                      evidence_hashes=[book[3]], snapshot=bare.snapshot.model_dump(mode='json'))
    assert gate.digest(dumped) == gate.digest(legacy_bare)
    assert json.loads(bare.model_dump_json()) == legacy_bare

    named = pos_support.batch(book, [pos_support.event()], entries={'0': {'name': 'Structural'}})
    legacy_named = {**legacy_bare, 'snapshot': named.snapshot.model_dump(mode='json'),
                    'position_entries': {'0': {'name': 'Structural'}}}
    assert gate.digest(named.model_dump(mode='json')) == gate.digest(legacy_named)


def test_paid_dividend_can_bind_closed_cycle_after_reopening(position_book):
    book = position_book
    pos_support.initialize(book)
    closed = pos_support.submit(book, pos_support.batch(book, [pos_support.event('sell', broker_id='close')], shares=0, cash='11200'))
    assert closed['status'] == 'posted'
    reopened = pos_support.submit(book, pos_support.batch(book, [pos_support.event(broker_id='reopen', occurred_at='2026-11-03T10:00:00')],
                                                        version=1, shares=100, cash='10000', entries={'0': {'name': 'structural-new-cycle'}}))
    assert reopened['status'] == 'posted'
    payment = pos_support.event('dividend', shares=0, price=0, cash='20', broker_id='payment', occurred_at='2026-11-04T10:00:00')
    value = pos_support.batch(book, [payment], version=2, shares=100, cash='10020')
    assert pos_support.submit(book, value)['status'] == 'missing_material'
    bound = value.model_copy(update={'position_dividends': {'0': 'legacy:1'}})
    result = pos_support.submit(book, bound)
    assert result['status'] == 'posted' and pos_support.submit(book, bound) == result
    old, new = pos_support.state(book)['projection']['cycles']
    assert old['shares'] == 0 and old['dividends_since_opening'] == '20' and old['exit_date'] == '2026-11-02'
    assert new['shares'] == 100 and new['dividends_since_opening'] == '0'
    assert position_store.inspect(book[0]) == []


def test_posted_dividend_metadata_cannot_be_added_or_replaced_by_duplicate(position_book):
    book = position_book
    pos_support.initialize(book)
    payment = pos_support.event('dividend', shares=0, price=0, cash='20')
    value = pos_support.batch(book, [payment], shares=100, cash='10020')
    value = value.model_copy(update={'position_distributions': {'0': Decimal('0.2')}})
    assert pos_support.submit(book, value)['status'] == 'posted'
    before = pos_support.state(book)
    for metadata in ({'position_distributions': {'0': Decimal('0.3')}},
                     {'position_dividends': {'0': 'legacy:1'}}):
        retry = value.model_copy(update={'expected_version': 1, **metadata})
        assert pos_support.submit(book, retry)['status'] == 'conflict'
        assert pos_support.state(book) == before
    assert position_store.inspect(book[0]) == []


def test_duplicate_business_event_cannot_carry_conflicting_distribution_metadata(position_book):
    book = position_book
    payment = pos_support.event('dividend', shares=0, price=0, cash='20')
    value = pos_support.batch(book, [payment, payment], shares=100, cash='10020').model_dump(mode='json')
    value['position_distributions'] = {'0': '0.2', '1': '0.3'}
    with pytest.raises(ValueError, match='同一业务事件'):
        ledger.Batch.model_validate(value)
