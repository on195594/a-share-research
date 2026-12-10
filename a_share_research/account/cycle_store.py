"""Append-only, versioned analysis of an economic holding cycle."""
from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext
from datetime import date, datetime

from a_share_research import db, gate
from a_share_research.account import LedgerError, account_key, evidence
from a_share_research.account.cycle_models import (
    AlertOpen, AlertUpdate, CycleAlert, CycleAnalysisState, CycleAnalysisUpdateRequest,
    CyclePolicyBaseline, L3Condition, L3Update, Thesis, ThesisRewrite, TierUpdate,
)


def _revision(row) -> dict:
    state = CycleAnalysisState.model_validate_json(row['snapshot'])
    return dict(account_id=row['account_id'], cycle_id=row['cycle_id'], company_key=row['company_key'],
                version=row['version'], source=row['source'], actor_key_id=row['actor_key_id'],
                recorded_at=row['created_at'], request_hash=row['request_hash'],
                evidence_hashes=json.loads(row['evidence_hashes']), snapshot=state.model_dump(mode='json'))


def current(conn: sqlite3.Connection, account_id: str, cycle_id: str) -> dict | None:
    row = conn.execute('SELECT * FROM account_analysis_history WHERE account_id=? AND cycle_id=? '
                       'ORDER BY version DESC LIMIT 1', (account_key(account_id), cycle_id)).fetchone()
    return _revision(row) if row is not None else None


def current_all(conn: sqlite3.Connection, account_id: str) -> dict[str, dict]:
    rows = conn.execute('''SELECT h.* FROM account_analysis_history h
        JOIN (SELECT account_id,cycle_id,max(version) AS version FROM account_analysis_history
              WHERE account_id=? GROUP BY account_id,cycle_id) latest USING (account_id,cycle_id,version)
        ORDER BY h.cycle_id''', (account_key(account_id),))
    return {row['cycle_id']: _revision(row) for row in rows}


def history(conn: sqlite3.Connection, account_id: str, cycle_id: str, *, after_version: int = -1,
            limit: int = 100) -> dict:
    if type(after_version) is not int or after_version < -1 or type(limit) is not int or not 1 <= limit <= 1000:
        raise LedgerError('历史分页参数无效', 422)
    rows = conn.execute('SELECT * FROM account_analysis_history WHERE account_id=? AND cycle_id=? AND version>? '
                        'ORDER BY version LIMIT ?', (account_key(account_id), cycle_id, after_version, limit)).fetchall()
    return {'revisions': [_revision(row) for row in rows],
            'next_after_version': rows[-1]['version'] if rows else after_version}


def _open_cycle(conn, account_id, cycle_id):
    row = conn.execute('SELECT b.version,p.version,p.projection FROM account_books b JOIN account_position_books p '
                       'USING(account_id) WHERE b.account_id=?', (account_id,)).fetchone()
    if row is None:
        raise LedgerError('账户或成本期初不存在', 404)
    if row[0] != row[1]:
        raise LedgerError('账户与成本版本不一致')
    cycle = next((c for c in json.loads(row[2])['cycles'] if c['cycle_id'] == cycle_id), None)
    if cycle is None:
        raise LedgerError('账户持仓周期不存在，分析历史保留只读', 404)
    if cycle['exit_date'] is not None:
        raise LedgerError('已关闭持仓周期不能更新分析状态')
    return cycle['code'], row[0]


def _saved(conn, account_id, cycle_id, request):
    row = conn.execute('SELECT * FROM account_analysis_history WHERE account_id=? AND cycle_id=? AND request_hash=?',
                       (account_id, cycle_id, gate.digest(request))).fetchone()
    return _revision(row) if row is not None else None


def _append(conn, account_id, cycle_id, code, version, source, actor_key_id, request, hashes, state):
    row = conn.execute('''INSERT INTO account_analysis_history
        (account_id,cycle_id,company_key,version,source,actor_key_id,created_at,request_hash,request,evidence_hashes,snapshot)
        VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING *''',
        (account_id, cycle_id, code, version, source, actor_key_id, db.now(), gate.digest(request),
         gate.canonical(request), gate.canonical(hashes), gate.canonical(state.model_dump(mode='json')))).fetchone()
    return _revision(row)


def _check_version(expected, actual):
    if expected != actual or (expected is not None and type(expected) is not int):
        raise LedgerError(f'分析状态版本冲突，当前版本 {actual}')


def _checked_files(conn, hashes):
    if not hashes:
        raise LedgerError('周期分析须有明确证据', 422)
    directory = evidence.directory_for(conn)
    return directory, evidence.precheck_all(directory, hashes)


def initialize_baseline(conn: sqlite3.Connection, account_id: str, cycle_id: str, baseline: CyclePolicyBaseline,
                        evidence_hashes: list[str], *, expected_account_version: int, expected_version: int | None = None,
                        actor_key_id: int | None = None) -> dict:
    account_id = account_key(account_id)
    baseline = CyclePolicyBaseline.model_validate(baseline)
    request = dict(baseline=baseline.model_dump(mode='json'), expected_account_version=expected_account_version,
                   expected_version=expected_version, evidence_hashes=evidence_hashes)
    directory, checked = _checked_files(conn, evidence_hashes)
    with nullcontext() if conn.in_transaction else db.transaction(conn):
        if _saved(conn, account_id, cycle_id, request) is not None:
            return current(conn, account_id, cycle_id)
        code, account_version = _open_cycle(conn, account_id, cycle_id)
        if type(expected_account_version) is not int or expected_account_version != account_version:
            raise LedgerError(f'账户版本冲突，当前版本 {account_version}')
        latest = current(conn, account_id, cycle_id)
        state = CycleAnalysisState.model_validate(latest['snapshot']) if latest else CycleAnalysisState()
        if state.policy_baseline is not None:
            raise LedgerError('周期开仓基线已存在，不能覆盖')
        previous = latest['version'] if latest else None
        if expected_version is not None:
            _check_version(expected_version, previous)
        for sha in evidence_hashes:
            evidence.verify_checked(directory, sha, checked)
        state.policy_baseline = baseline
        return _append(conn, account_id, cycle_id, code, previous + 1 if latest else 0, 'policy_baseline',
                       actor_key_id, request, evidence_hashes, state)


def _entity(rows, identity):
    matches = [row for row in rows if row.id == identity]
    if len(matches) != 1:
        raise LedgerError('本周期状态实体不存在或不唯一')
    return matches[0]


def _next_id(conn, field):
    # Entity references from recorded analyses stay unique, including superseded revisions.
    return conn.execute("""SELECT coalesce(max(json_extract(e.value,'$.id')),0)+1
                           FROM account_analysis_history h,json_each(h.snapshot,?) e""", ('$.' + field,)).fetchone()[0]


def _rewrite(conn, state, change, stamp):
    active = [c for c in state.l3_conditions if c.is_active]
    if set(change.retire_l3_ids) != {c.id for c in active}:
        raise LedgerError('退休编号须完整覆盖本持仓周期全部活动 L3')
    prior = [t for t in state.theses if t.status == 'active']
    if len(prior) > 1:
        raise LedgerError('活动论点不唯一，须先核对基线')
    for thesis in prior:
        thesis.status = 'superseded'
    version = max((t.version for t in state.theses), default=0) + 1
    thesis_id = _next_id(conn, 'theses')
    state.theses.append(Thesis(id=thesis_id, version=version, l1=change.l1, l2=change.l2,
                               rewrite_reason=change.rewrite_reason, status='active', created_at=stamp))
    state.active_thesis_version = version
    for item in active:
        item.is_active = False
        item.retired_at = item.updated_at = stamp
        item.retired_reason = change.rewrite_reason
    first = _next_id(conn, 'l3_conditions')
    for index, item in enumerate(change.new_l3, first):
        state.l3_conditions.append(L3Condition(
            id=index, condition_text=item.condition, origin_type='new_monitoring', condition_scope=item.scope,
            action_level=item.action, materiality_basis=item.materiality_basis, temporary_exit_rule=item.temporary_exit_rule,
            evidence_cadence=item.evidence_cadence, created_at=stamp, updated_at=stamp, thesis_version_id=thesis_id))


def _open_alert(conn, state, code, change, stamp):
    matches = [a for a in state.alerts if a.reason_code == change.reason_code and a.status != 'resolved']
    if len(matches) > 1:
        raise LedgerError('同一原因的未解除预警不唯一')
    if matches:
        alert = matches[0]
        alert.level, alert.category, alert.reason = change.level, change.category, change.reason
        alert.evidence, alert.updated_at = change.evidence, stamp
        if change.reason_code != 'price_stop2_liquidity_defer' or alert.review_due is None:
            alert.review_due = change.review_due
    else:
        next_id = max(_next_id(conn, 'alerts'), max((a.id for a in state.alerts), default=0) + 1)
        state.alerts.append(CycleAlert(id=next_id, code=code, level=change.level, category=change.category,
            reason_code=change.reason_code, reason=change.reason, evidence=change.evidence, opened_at=stamp,
            review_due=change.review_due, updated_at=stamp))


def _apply(conn, state, code, changes):
    stamp = datetime.fromisoformat(db.now())
    for change in changes:
        if isinstance(change, ThesisRewrite):
            _rewrite(conn, state, change, stamp)
        elif isinstance(change, L3Update):
            condition = _entity(state.l3_conditions, change.id)
            if not condition.is_active:
                raise LedgerError('已退役 L3 条件不可更新')
            condition.status, condition.as_of, condition.evidence = change.status, change.as_of, change.evidence
            condition.next_review_date, condition.updated_at = change.next_review_date, stamp
            if change.evidence_cadence is not None:
                condition.evidence_cadence = change.evidence_cadence
        elif isinstance(change, AlertOpen):
            _open_alert(conn, state, code, change, stamp)
        elif isinstance(change, AlertUpdate):
            alert = _entity(state.alerts, change.id)
            if alert.status == 'resolved' or (change.status == 'pending' and alert.status != 'active'):
                raise LedgerError('预警当前状态不允许该更新')
            alert.status, alert.updated_at = change.status, stamp
            if change.status == 'resolved':
                alert.resolved_at, alert.resolution_evidence = stamp, change.evidence
            else:
                alert.evidence = change.evidence
        elif isinstance(change, TierUpdate):
            tier = state.tier
            if tier.exit_path is not None or tier.exemption_framework is not None or tier.tier1_status == 'exempted':
                raise LedgerError('Tier 当前状态不能由普通状态更新更改')
            setattr(tier, change.tier + '_status', change.status)
            tier.updated_at = stamp


def update(conn: sqlite3.Connection, account_id: str, cycle_id: str, request: CycleAnalysisUpdateRequest, *,
           actor_key_id: int | None = None) -> dict:
    account_id = account_key(account_id)
    request = CycleAnalysisUpdateRequest.model_validate(request)
    data = request.model_dump(mode='json')
    directory, checked = _checked_files(conn, request.evidence_hashes)
    with nullcontext() if conn.in_transaction else db.transaction(conn):
        saved = _saved(conn, account_id, cycle_id, data)
        if saved is not None:
            return saved
        code, _ = _open_cycle(conn, account_id, cycle_id)
        latest = current(conn, account_id, cycle_id)
        previous = latest['version'] if latest else 0
        _check_version(request.expected_version, previous)
        for sha in request.evidence_hashes:
            evidence.verify_checked(directory, sha, checked)
        state = CycleAnalysisState.model_validate(latest['snapshot']) if latest else CycleAnalysisState()
        _apply(conn, state, code, request.changes)
        if latest is None:
            # Establish the starting revision atomically so two first updates cannot consume version zero.
            _append(conn, account_id, cycle_id, code, 0, 'cycle_open', actor_key_id,
                    {'source': 'cycle_open'}, request.evidence_hashes, CycleAnalysisState())
        return _append(conn, account_id, cycle_id, code, previous + 1, 'assistant', actor_key_id, data,
                       request.evidence_hashes, state)


def advance_dividend_watermark(conn: sqlite3.Connection, account_id: str, cycle_id: str, checked_through: date,
                              *, expected_version: int | None = None, actor_key_id: int | None = None) -> dict:
    account_id = account_key(account_id)
    if isinstance(checked_through, str):
        checked_through = date.fromisoformat(checked_through)
    if type(checked_through) is not date:
        raise LedgerError('分红核对水位须为日期', 422)
    with nullcontext() if conn.in_transaction else db.transaction(conn):
        code, _ = _open_cycle(conn, account_id, cycle_id)
        latest = current(conn, account_id, cycle_id)
        if latest is None:
            raise LedgerError('尚未建立周期开仓基线')
        state = CycleAnalysisState.model_validate(latest['snapshot'])
        baseline = state.policy_baseline
        if baseline is None:
            raise LedgerError('尚未建立周期开仓基线')
        if baseline.dividend_checked_through is not None and checked_through <= baseline.dividend_checked_through:
            return latest
        if expected_version is not None:
            _check_version(expected_version, latest['version'])
        baseline.dividend_checked_through = checked_through
        data = {'checked_through': checked_through.isoformat(), 'expected_version': expected_version}
        return _append(conn, account_id, cycle_id, code, latest['version'] + 1, 'dividend_watermark',
                       actor_key_id, data, [], state)
