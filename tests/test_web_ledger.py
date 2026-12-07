"""Exercise the owner form against the actual bound ledger and its immutable receipts."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from a_share_research import api_keys
from a_share_research.account import evidence, ledger
from a_share_research.tools import registry
from support.accounts import batch, buy, submit
from support.positions import batch as position_batch
from support.positions import event as position_event


@pytest.fixture
def account(book, bind_account):
    conn, principal, directory, sha = book
    directory.rename(directory.with_name('account-evidence'))
    book = conn, principal, directory.with_name('account-evidence'), sha
    bind_account(conn, 'a')
    evidence.record_upload(conn, sha, principal.key_id, filename='成交凭证.pdf', label='资产')
    assert submit(book, batch(book))['status'] == 'posted'
    return book


@pytest.fixture
def show(web, owner_request):
    path = '/account/ledger/new'
    request = owner_request(path)
    csrf = web.csrf_token(web.current_session(request))
    api_keys.enable_web_proxy(web.conn)
    with TestClient(web.app, base_url=web.settings.base_url, headers={'Origin': web.settings.base_url},
                    follow_redirects=False) as client:
        client.cookies.update(request.cookies)

        def visit(fields=None):
            if fields is None:
                return client.get(path)
            return client.post(path, data=dict(fields) | {'csrf': csrf})

        yield visit


@pytest.mark.parametrize('loss', ['after_commit', 'missing_id'])
def test_trade_prefill_and_lost_result_replay_after_ledger_version_changes(web, account, show, monkeypatch, loss):
    conn, principal, directory, sha = account
    page = show()
    # Holdings carry the ledger's company name wherever the form names them.
    assert '成交前现金 59950' in page.text and '贵州茅台 · 100 股' in page.text
    assert '贵州茅台 600519 期末股数' in page.text and 'data-name="贵州茅台"' in page.text
    assert '成交凭证.pdf' in page.text and sha in page.text
    fields = dict(page.context['fields'])
    assert fields['expected_version'] == '1' and fields['ending.600519'] == '100'
    trade = buy(kind='sell', shares=50, price='700', fees='5', tax='17.5', occurred_at='2026-10-11T09:00:00')
    fields.update(kind=trade.kind, code=trade.code, shares=str(trade.shares), price=str(trade.price),
                  fees=str(trade.fees + trade.tax), occurred_at=trade.occurred_at.replace(tzinfo=None).isoformat(),
                  as_of='2026-10-11T15:00:00', trade_ending='50', trade_value='35000',
                  total_assets='129927.5', cash='94927.5', evidence_hashes=sha)

    invoke = registry.invoke

    def lose_receipt(ctx, name, arguments):
        result = invoke(ctx, name, arguments)
        if name == 'account_submit':
            if loss == 'after_commit':
                raise sqlite3.OperationalError('injected failure after posting the original batch')
            result['data'].pop('receipt_id')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(registry, 'invoke', lose_receipt)
        response = show(fields)
    assert '用原编号和原内容重试' in response.text and fields['request_id'] in response.text
    assert '<fieldset disabled>' in response.text and '提交对账</button>' not in response.text
    assert ledger.state(conn, principal, 'a')['version'] == 2
    pending = fields | {'awaiting_reply': '1'}
    restored = show(pending | {'intent': 'restore'})
    assert '基于旧版本 1，当前版本为 2' in restored.text
    assert '用原编号和原内容重试' in restored.text
    assert '我已核对回执，放弃草稿并按当前版本重填' in restored.text
    with web.app.state.gate.slot(), web.app.state.gate.slot():
        busy = show(pending)
        assert '写入或采集名额已满' in busy.text and '用原编号和原内容重试' in busy.text
    retry = show(pending)
    repeated = show(pending)
    assert retry.status_code == repeated.status_code == 303
    assert retry.headers['location'] == repeated.headers['location'] == '/account/receipts/2?request=' + fields['request_id']
    row, = conn.execute('SELECT receipt,request FROM account_batches WHERE id > 1')
    assert json.loads(row['request'])['snapshot']['portfolio_value_as_of'] == '2026-10-11T15:00:00+08:00'
    assert json.loads(row['receipt'])['key_id'] == api_keys.web_proxy_principal(conn).key_id


def test_trade_field_error_and_disabled_form(web, account, show):
    _, _, _, sha = account
    fields = dict(show().context['fields'])
    event = buy()
    fields.update(kind=event.kind, code=event.code, shares=str(event.shares), price=str(event.price),
                  occurred_at=event.occurred_at.isoformat(), fees='0', trade_ending='200', trade_value='0',
                  cash='0', total_assets='0', evidence_hashes=sha)
    reply = show(fields | {'awaiting_reply': '1'})
    assert 'batch.snapshot.market_values: 缺 600519 市值' in reply.text
    assert fields['request_id'] in reply.text and '提交对账</button>' in reply.text
    stale = show(fields | {'expected_version': '0', 'trade_value': '100'})
    assert '对账冲突' in stale.text and '按当前版本重新填写' in stale.text
    assert api_keys.revoke(web.conn, api_keys.web_proxy_principal(web.conn).key_id)
    disabled = show()
    assert 'Web 账户写入未启用' in disabled.text and '<fieldset disabled>' in disabled.text


def test_reopened_position_uses_selected_registered_profile(bound_book, show):
    _, conn, principal, directory, sha = bound_book
    closing_trade = position_batch((conn, principal, directory, sha), [position_event('sell')], shares=0, cash='11200')
    assert ledger.submit(conn, principal, 'a', closing_trade, directory)['status'] == 'posted'
    page = show()
    profile = conn.execute('SELECT profile_identity FROM policy_v0_account_openings').fetchone()[0]
    assert f'<option value="{profile}"' in page.text
    assert f'data-profile="{profile}"' in page.text
    assert '<option value="A通用"' in page.text
    event = position_event(price='10', occurred_at='2026-11-03T10:00:00+08:00')
    fields = dict(page.context['fields']) | {
        'kind': event.kind, 'code': event.code, 'occurred_at': event.occurred_at.isoformat(),
        'price': str(event.price), 'shares': str(event.shares), 'trade_ending': '100', 'trade_value': '1000',
        'cash': '10200', 'total_assets': '11200', 'evidence_hashes': sha,
        'policy_identity': profile, 'framework': 'A通用',
    }
    restored = show(fields | {'intent': 'restore'}).text
    assert 'name="framework" required' in restored and '<option value="A通用" selected>' in restored
    assert show(fields).status_code == 303
    stored = conn.execute('SELECT request FROM account_batches ORDER BY id DESC LIMIT 1').fetchone()[0]
    entry = json.loads(stored)['position_entries']['0']
    assert (entry['policy_identity'], entry['framework']) == (profile, 'A通用')


@pytest.mark.parametrize('framework', ['', 'A通用'])
def test_new_position_posts_only_supplied_policy_context(bound_book, show, framework):
    _, conn, principal, directory, sha = bound_book
    closing_trade = position_batch((conn, principal, directory, sha), [position_event('sell')], shares=0, cash='11200')
    assert ledger.submit(conn, principal, 'a', closing_trade, directory)['status'] == 'posted'
    page = show()
    event = position_event(price='10', occurred_at='2026-11-03T10:00:00+08:00')
    fields = dict(page.context['fields']) | {
        'kind': event.kind, 'code': event.code, 'occurred_at': event.occurred_at.isoformat(),
        'price': str(event.price), 'shares': str(event.shares), 'trade_ending': '100', 'trade_value': '1000',
        'cash': '10200', 'total_assets': '11200', 'evidence_hashes': sha, 'policy_identity': '', 'framework': framework,
    }
    assert show(fields).status_code == 303
    assert ledger.state(conn, principal, 'a')['version'] == 2
    stored = json.loads(conn.execute('SELECT request FROM account_batches ORDER BY id DESC LIMIT 1').fetchone()[0])
    if framework:
        entry = stored['position_entries']['0']
        assert entry['framework'] == framework and 'policy_identity' not in entry
    else:
        assert 'position_entries' not in stored
