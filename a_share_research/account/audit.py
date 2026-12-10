"""Read-only logical account-journal checks; evidence files are checked separately."""
from datetime import datetime
from decimal import Decimal

from a_share_research import gate
from a_share_research.account.reconciliation import Event, Opening, Snapshot, identity, project, reconcile


def _rows(conn, table, account_id):
    query = f'SELECT * FROM {table}'
    if account_id is None:
        cursor = conn.execute(query)
    elif table == 'account_voids':
        cursor = conn.execute(query + ' WHERE event_id IN (SELECT id FROM account_journal WHERE account_id=?)'
                              ' OR batch_id IN (SELECT id FROM account_batches WHERE account_id=?)',
                              (account_id, account_id))
    else:
        cursor = conn.execute(query + ' WHERE account_id=?', (account_id,))
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def inspect(conn, *, account_id: str | None = None) -> list[str]:
    """Detect inconsistent ownership, receipts and projections without repairing anything."""
    problems = []
    books = {r['account_id']: r for r in _rows(conn, 'account_books', account_id)}
    batches = {r['id']: r for r in _rows(conn, 'account_batches', account_id)}
    journal = {r['id']: r for r in _rows(conn, 'account_journal', account_id)}
    voids = _rows(conn, 'account_voids', account_id)
    void_ids = {r['event_id'] for r in voids}
    parsed = {}
    for row in journal.values():
        label = f"账户事件 {row['id']}"
        batch = batches.get(row['batch_id'])
        if row['account_id'] not in books or not batch or batch['account_id'] != row['account_id']:
            problems.append(label + '：账户/批次归属不一致')
        elif batch['status'] != 'posted':
            problems.append(label + '：事件属于未入账批次')
        try:
            event = Event.model_validate_json(row['event'])
            parsed[row['id']] = event
            if row['business_id'] != identity(event, row['account_id']):
                problems.append(label + '：业务身份不一致')
            if row['company_key'] != event.code or row['occurred_at'] != event.occurred_at.isoformat():
                problems.append(label + '：公司/时间与事件载荷不一致')
        except (ValueError, TypeError):
            problems.append(label + '：事件载荷非法')
    for row in voids:
        event, batch = journal.get(row['event_id']), batches.get(row['batch_id'])
        if not event or not batch or event['account_id'] != batch['account_id'] or batch['status'] != 'posted':
            problems.append(f"账户作废 {row['event_id']}：账户/批次归属或状态不一致")
        elif event['batch_id'] >= row['batch_id']:
            problems.append(f"账户作废 {row['event_id']}：不能作废本批或未来事件")
    for row in batches.values():
        label = f"账户批次 {row['id']}"
        if row['account_id'] not in books:
            problems.append(label + '：账户不存在')
        try:
            request, receipt = gate.loads_strict(row['request']), gate.loads_strict(row['receipt'])
            if not isinstance(request, dict) or not isinstance(receipt, dict):
                raise ValueError
            if gate.digest(request) != row['request_hash']:
                problems.append(label + '：请求哈希不一致')
            expected = {'receipt_id': row['id'], 'account_id': row['account_id'],
                        'request_hash': row['request_hash'], 'status': row['status']}
            if any(receipt.get(k) != v for k, v in expected.items()):
                problems.append(label + '：回执身份/状态不一致')
            if row['status'] == 'posted':
                if not request.get('evidence_hashes') or receipt.get('evidence_hashes') != request['evidence_hashes']:
                    problems.append(label + '：入账凭证与回执不一致')
                after = Opening.model_validate(receipt['after'])
                snapshot = Snapshot.model_validate(request['snapshot'])
                if reconcile(after, snapshot, Decimal(books[row['account_id']]['tolerance'])):
                    problems.append(label + '：入账快照与回执不一致')
            added = sum(e['batch_id'] == row['id'] for e in journal.values())
            voided = sum(v['batch_id'] == row['id'] for v in voids)
            if receipt.get('added') != added or receipt.get('voided') != voided:
                problems.append(label + '：回执事件计数不一致')
            if row['status'] != 'posted' and (added or voided or receipt.get('before') != receipt.get('after')):
                problems.append(label + '：未入账回执改变账户')
        except (ValueError, TypeError, ArithmeticError, KeyError):
            problems.append(label + '：请求或回执非法')
    for account, book in books.items():
        label = f'账户 {account}'
        active = [r for r in journal.values() if r['account_id'] == account and r['id'] not in void_ids]
        ids = [r['business_id'] for r in active]
        if len(ids) != len(set(ids)):
            problems.append(label + '：有效业务身份重复')
        try:
            opening = Opening.model_validate_json(book['opening'])
            projected = Opening.model_validate_json(book['projection'])
            events = [parsed[r['id']] for r in sorted(active, key=lambda r: r['id'])]
            if any(e.occurred_at < datetime.fromisoformat(book['opened_at']) for e in events):
                problems.append(label + '：事件早于期初')
            if project(opening, events) != projected:
                problems.append(label + '：事件重放与投影不一致')
        except (ValueError, TypeError, KeyError):
            problems.append(label + '：期初/事件无法重放')
        changing_batches = {r['batch_id'] for r in journal.values() if r['account_id'] == account}
        changing_batches |= {r['batch_id'] for r in voids
                             if batches.get(r['batch_id'], {}).get('account_id') == account}
        if book['version'] != len(changing_batches):
            problems.append(label + '：账本版本与入账批次不一致')
    return problems
