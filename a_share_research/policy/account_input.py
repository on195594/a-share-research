"""Verified ledger inputs for monitoring; no cutover writer or legacy side-file fallback."""
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import re
import sqlite3

from a_share_research import db, gate
from a_share_research.account import ledger


class AccountInputError(ValueError):
    """The selected ledger source cannot support a reproducible monitoring read."""


class AnalysisBaselineGap(AccountInputError):
    """New open cycles have no account analysis history yet; initializing it resolves the gap."""

    def __init__(self, account_id, cycles):
        named = '、'.join(f"{c['code']} 周期 {c['cycle_id']}" for c in cycles)
        super().__init__(f'新周期尚未建立账户周期分析：账户 {account_id} {named}；'
                         '须调用 account_cycle_analysis_initialize 建立周期分析，补建分析无需作废成交')


def _object(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise AccountInputError('账本采集来源字段不完整或包含未知字段')


def _sha(value):
    if not isinstance(value, str) or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise AccountInputError('账本采集来源哈希无效')


def _timestamp(value):
    if not isinstance(value, str):
        raise AccountInputError('账本采集记录时间无效')
    try:
        stamp=datetime.fromisoformat(value)
        if stamp.tzinfo is None: raise ValueError
        return stamp
    except ValueError:
        raise AccountInputError('账本采集记录时间须含时区') from None


def policy_window_status(parameters: dict, now: datetime) -> str | None:
    """Return 'not_effective', 'expired', or None for the policy's effective/confirmed window."""
    if 'effective_from' not in parameters:
        if parameters.get('source') == 'policy_file':
            raise ValueError('missing policy period')
        return None
    begin = _timestamp(parameters['effective_from'])
    confirmed = _timestamp(parameters['confirmed_at'])
    end = _timestamp(parameters['effective_to']) if parameters.get('effective_to') is not None else None
    if end is not None and end < begin:
        raise ValueError('invalid policy period')
    if now < begin or now < confirmed:
        return 'not_effective'
    if end is not None and now > end:
        return 'expired'
    return None


def _json(value):
    try:
        return gate.loads_strict(value)
    except gate.DuplicateJSONKey:
        raise AccountInputError('账本输入 JSON 键重复') from None
    except gate.NonFiniteJSONNumber as exc:
        if exc.token in ('NaN', 'Infinity', '-Infinity'):
            raise AccountInputError('账本输入含非有限数字') from None
        # An overflowing literal stays a plain ValueError, which read() reports as a corrupt ledger.
        raise


def _binding(value):
    try:
        ledger.validate_binding(value)
    except ledger.LedgerError as exc:
        raise AccountInputError(str(exc)) from exc


def _asset(value, scope):
    if value is None: return
    _object(value,('portfolio_value','account_scope','recorded_at','portfolio_value_as_of','source','record_id','evidence_hashes'))
    if value['account_scope']!=scope:
        raise AccountInputError('账本资产范围不符')
    if value['source'] not in ('account_observation','account_batch') or type(value['record_id']) is not int or value['record_id']<1:
        raise AccountInputError('账本资产记录身份无效')
    if not isinstance(value['portfolio_value'],str): raise AccountInputError('账本资产金额须为字符串')
    amount=Decimal(value['portfolio_value'])
    if not amount.is_finite() or amount<0: raise AccountInputError('账本资产金额无效')
    recorded=_timestamp(value['recorded_at'])
    if value['portfolio_value_as_of'] is not None and _timestamp(value['portfolio_value_as_of'])>recorded:
        raise AccountInputError('账本估值时点晚于记录时间')
    hashes=value['evidence_hashes']
    if not isinstance(hashes,list) or not hashes: raise AccountInputError('账本资产缺少证据')
    for sha in hashes: _sha(sha)


SOURCE_FIELDS = ('mode', 'updated_at', 'watermark', 'account_version',
                 'last_observation_id', 'last_analysis_id', 'asset')
LEGACY_SOURCE_FIELDS = ('mode', 'source_sha256', 'updated_at', 'watermark',
                        'state_sha256', 'account_version', 'asset')
WATERMARK_FIELDS = ('mode', 'updated_at', 'watermark', 'account_version',
                    'last_observation_id', 'last_analysis_id')


def validate_source(source):
    """Validate a saved source without consulting mutable current database state."""
    try:
        if not isinstance(source, dict):
            raise AccountInputError('账本采集来源结构无效')
        if 'source_sha256' in source or 'state_sha256' in source:
            _object(source, LEGACY_SOURCE_FIELDS)
            _sha(source['source_sha256'])
            _sha(source['state_sha256'])
        else:
            _object(source, SOURCE_FIELDS)
            for key in ('last_observation_id', 'last_analysis_id'):
                if type(source[key]) is not int or source[key] < 0:
                    raise AccountInputError('账本水位编号无效')
        if source['mode']!='ledger': raise AccountInputError('不是账本采集来源')
        _timestamp(source['updated_at'])
        _binding(source['watermark'])
        if type(source['account_version']) is not int or source['account_version']<0:
            raise AccountInputError('账本版本无效')
        _asset(source['asset'],source['watermark']['account_scope'])
        gate.canonical(source)
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError) as exc:
        if isinstance(exc,AccountInputError): raise
        raise AccountInputError('账本采集来源结构无效') from None


def source_watermarks(source: dict) -> dict:
    asset = source.get('asset')
    asset_record = (asset.get('source'), asset.get('record_id')) if isinstance(asset, dict) else None
    return {k: source.get(k) for k in WATERMARK_FIELDS} | {'asset_record': asset_record}


def watermarks(conn: sqlite3.Connection) -> dict | None:
    """Read O(1) scalar concurrency watermarks of the bound ledger without replaying history."""
    row = conn.execute('SELECT mode,updated_at,watermark FROM main.account_source WHERE id=1').fetchone()
    if row is None or row[0] != 'ledger':
        return None
    try:
        _timestamp(row[1])
        binding = _json(row[2])
        _binding(binding)
    except (ValueError, TypeError, KeyError, AccountInputError):
        return None
    account = binding['account_id']
    book = conn.execute('SELECT version FROM main.account_books WHERE account_id=?', (account,)).fetchone()
    pos = conn.execute('SELECT version FROM main.account_position_books WHERE account_id=?', (account,)).fetchone()
    opening = conn.execute('SELECT 1 FROM main.policy_v0_account_openings WHERE account_id=?', (account,)).fetchone()
    if book is None or pos is None or opening is None or book[0] != pos[0]:
        return None
    last_obs = conn.execute('SELECT coalesce(MAX(id), 0) FROM main.account_observations WHERE account_id=?',
                            (account,)).fetchone()[0]
    last_analysis = conn.execute('SELECT coalesce(MAX(id), 0) FROM main.account_analysis_history WHERE account_id=?',
                                 (account,)).fetchone()[0]
    try:
        latest = {}
        obs_row = conn.execute(
            "SELECT id, created_at FROM main.account_observations WHERE account_id=? "
            "AND json_extract(observation, '$.total_assets') IS NOT NULL ORDER BY created_at DESC, id DESC LIMIT 1",
            (account,),
        ).fetchone()
        if obs_row is not None:
            latest['account_observation'] = (_timestamp(obs_row[1]), obs_row[0])
        batch_row = conn.execute(
            "SELECT id, created_at FROM main.account_batches WHERE account_id=? AND status='posted' "
            "AND json_extract(request, '$.snapshot.total_assets') IS NOT NULL ORDER BY created_at DESC, id DESC LIMIT 1",
            (account,),
        ).fetchone()
        if batch_row is not None:
            latest['account_batch'] = (_timestamp(batch_row[1]), batch_row[0])
        asset_record = None
        if latest:
            stamp = max(v[0] for v in latest.values())
            tied = [k for k, v in latest.items() if v[0] == stamp]
            chosen = 'account_batch' if 'account_batch' in tied else tied[0]
            asset_record = (chosen, latest[chosen][1])
    except (ValueError, TypeError, sqlite3.Error, AccountInputError):
        return None
    return dict(mode='ledger', updated_at=row[1], watermark=binding,
                account_version=book[0], last_observation_id=last_obs,
                last_analysis_id=last_analysis, asset_record=asset_record)


def _rows(conn, sql, args=()):
    cursor=conn.execute(sql,args)
    fields=[c[0] for c in cursor.description]
    return [dict(zip(fields,row)) for row in cursor]


def _read(conn, directory, row, *, verify_evidence, require_v0_projection, gap_code):
    from a_share_research.account import cycle_analysis, evidence, projection_ids
    from a_share_research.account.reconciliation import Event, Opening, identity, project, reconcile
    from a_share_research.policy.v0 import account_store
    from a_share_research.policy.v0.domain import BENCHMARK

    if len(row)!=3 or row[0]!='ledger': raise AccountInputError('需要显式绑定的账本来源')
    binding=_json(row[2])
    _binding(binding)
    _timestamp(row[1])
    account=binding['account_id']
    books=_rows(conn,'SELECT * FROM main.account_books WHERE account_id=?',(account,))
    position_books=_rows(conn,'SELECT * FROM main.account_position_books WHERE account_id=?',(account,))
    openings=_rows(conn,'SELECT * FROM main.policy_v0_account_openings WHERE account_id=?',(account,))
    if len(books)!=1 or len(position_books)!=1 or len(openings)!=1:
        raise AccountInputError('账本、成本或政策期初尚未完整建立')
    book=books[0]
    analysis_rows=_rows(conn,'SELECT * FROM main.account_analysis_history WHERE account_id=? ORDER BY id',(account,))
    observations=_rows(conn,'SELECT * FROM main.account_observations WHERE account_id=? ORDER BY id',(account,))
    journals=_rows(conn,'SELECT * FROM main.account_journal WHERE account_id=? ORDER BY id',(account,))
    posted_batches=_rows(conn,"SELECT * FROM main.account_batches WHERE account_id=? AND status='posted' ORDER BY id",(account,))
    void_rows=_rows(conn,'SELECT v.* FROM main.account_voids v JOIN main.account_journal j ON j.id=v.event_id WHERE j.account_id=? ORDER BY v.event_id',(account,))
    voids={r['event_id'] for r in void_rows}
    batches={r['id']:r for r in posted_batches}
    for item in journals:
        event=Event.model_validate(_json(item['event']))
        if (item['batch_id'] not in batches or item['business_id']!=identity(event,account)
                or item['company_key']!=event.code or item['occurred_at']!=event.occurred_at.isoformat()
                or event.occurred_at<_timestamp(book['opened_at'])):
            raise AccountInputError('账本事件归属或身份不一致')
    for item in void_rows:
        original=next(r for r in journals if r['id']==item['event_id'])
        if item['batch_id'] not in batches or item['batch_id']<=original['batch_id']:
            raise AccountInputError('账本作废批次归属不一致')
    active=sorted((r for r in journals if r['id'] not in voids),key=lambda r:r['id'])
    if len({r['business_id'] for r in active})!=len(active): raise AccountInputError('账本有效事件身份重复')
    projection=project(Opening.model_validate(_json(book['opening'])),[Event.model_validate(_json(r['event'])) for r in active])
    if projection!=Opening.model_validate(_json(book['projection'])):
        raise AccountInputError('账本资金投影与事件重放不一致')
    versions={r['batch_id'] for r in journals}|{r['batch_id'] for r in void_rows}
    if book['version']!=len(versions): raise AccountInputError('账本版本与入账批次不一致')
    try:
        account_store.project(conn,account)
        gap=None
    except account_store.PolicyProjectionGap as exc:
        # The economic replay inside project() already matched both books before the gap.
        gap=exc
    cost=_json(position_books[0]['projection'])
    ids=projection_ids.lookup(conn,account,'cycle')
    analysed={r['holding_id'] for r in analysis_rows}
    unanalysed=[]
    for cycle in cost['cycles']:
        hid=ids[cycle['cycle_id']]
        # The benchmark sleeve is quasi-cash with no thesis to analyse.
        if cycle['exit_date'] is not None or cycle['code']==BENCHMARK: continue
        # A new cycle may await its analysis branch; display reads show it, monitoring refuses below.
        # Any saved revision makes it a branch that must verify, even if its baseline is gone.
        if cycle['legacy_holding_id'] is None and hid not in analysed:
            unanalysed.append(cycle)
            continue
        cycle_analysis.projected_snapshot(conn,account,cycle['cycle_id'],hid,cycle['code'])
    hashes={book['opening_evidence']}
    hashes.update(_json(position_books[0]['evidence_hashes']))
    hashes.update(_json(openings[0]['evidence_hashes']))
    legacy_ids=set()
    for history in analysis_rows:
        request=_json(history['request'])
        _json(history['snapshot'])
        hashes.update(_json(history['evidence_hashes']))
        if history['source']=='journal_baseline':
            revision=request['initialize']['legacy_revision_id']
            if revision is not None: legacy_ids.add(revision)
    for revision in sorted(legacy_ids):
        original=_rows(conn,"SELECT request,snapshot,evidence_hashes FROM main.account_analysis_history WHERE id=? AND account_id=''",(revision,))
        if len(original)!=1: raise AccountInputError('账户分析的原始基线不存在')
        _json(original[0]['request'])
        _json(original[0]['snapshot'])
        hashes.update(_json(original[0]['evidence_hashes']))
    candidates=[]
    def asset(kind,item,total,refs,as_of):
        if total is not None:
            if as_of is not None and as_of>_timestamp(item['created_at']):
                raise AccountInputError('保存的资产估值时点晚于记录时间')
            candidates.append(dict(portfolio_value=str(total),account_scope=binding['account_scope'],
                recorded_at=item['created_at'],portfolio_value_as_of=as_of.isoformat() if as_of is not None else None,
                source=kind,record_id=item['id'],
                evidence_hashes=sorted(set(refs))))
    for item in observations:
        raw=_json(item['observation'])
        observation=ledger.Observation.model_validate(raw)
        hashes.add(item['evidence'])
        asset('account_observation',item,observation.total_assets,[item['evidence']],observation.portfolio_value_as_of)
    for item in posted_batches:
        raw=_json(item['request'])
        batch=ledger.Batch.model_validate(raw)
        receipt=_json(item['receipt'])
        expected=dict(receipt_id=item['id'],account_id=account,request_hash=item['request_hash'],status='posted',mode='shadow',evidence_hashes=batch.evidence_hashes)
        if (any(receipt.get(k)!=v for k,v in expected.items())
                or receipt.get('added')!=sum(r['batch_id']==item['id'] for r in journals)
                or receipt.get('voided')!=sum(r['batch_id']==item['id'] for r in void_rows)
                or batch.snapshot is None or not batch.evidence_hashes):
            raise AccountInputError('账户已入账快照与回执不一致')
        if reconcile(Opening.model_validate(receipt['after']),batch.snapshot,Decimal(book['tolerance'])):
            raise AccountInputError('账户已入账快照未与回执资金股数对平')
        hashes.update(batch.evidence_hashes)
        asset('account_batch',item,batch.snapshot.total_assets,batch.evidence_hashes,batch.snapshot.portfolio_value_as_of)
    evidence.check_projection_files(directory / 'account-evidence', hashes, verify_evidence=verify_evidence)
    # Record time selects the latest saved evidence; it never becomes a valuation time.
    latest={}
    for candidate in candidates:
        kind=candidate['source']
        previous=latest.get(kind)
        if previous is None or (_timestamp(candidate['recorded_at']),candidate['record_id']) > (_timestamp(previous['recorded_at']),previous['record_id']):
            latest[kind]=candidate
    selected=None
    if latest:
        stamp=max(_timestamp(a['recorded_at']) for a in latest.values())
        tied=[a for a in latest.values() if _timestamp(a['recorded_at'])==stamp]
        if len({Decimal(a['portfolio_value']) for a in tied})>1:
            raise AccountInputError('同一记录时点的资产观察与入账快照金额冲突，不能猜测先后')
        # Equal amounts at the same instant: prefer the reconciled batch; preserve its reference.
        selected=next((a for a in tied if a['source']=='account_batch'),tied[0])
    last_obs_id=max((item['id'] for item in observations),default=0)
    last_analysis_id=max((item['id'] for item in analysis_rows),default=0)
    result=dict(mode='ledger',updated_at=row[1],watermark=binding,account_version=book['version'],
                last_observation_id=last_obs_id,last_analysis_id=last_analysis_id,asset=selected)
    validate_source(result)
    if require_v0_projection:
        if gap is not None:
            raise gap
        if unanalysed:
            raise AnalysisBaselineGap(account,unanalysed)
    # A company-scoped read names only that company's gaps; other holdings' codes and cycles stay out.
    gaps=[str(gap)] if gap is not None and gap_code in (None, gap.code) else []
    # The cycle named by the framework gap is repaired first; do not give it a second instruction.
    pending=[c for c in unanalysed if (gap is None or c['cycle_id']!=gap.cycle_id) and gap_code in (None, c['code'])]
    if pending: gaps.append(str(AnalysisBaselineGap(account,pending)))
    return result, gaps


def read(conn: sqlite3.Connection, directory: Path, row, *, verify_evidence: bool = True,
         require_v0_projection: bool = True, gap_code: str | None = None):
    """Verify the ledger snapshot; display reads may inspect file metadata only.

    Evaluation inputs require a complete v0 projection and return the source; a missing
    v0 context raises PolicyProjectionGap, and a missing new-cycle analysis raises
    AnalysisBaselineGap, only after every other check passed. Display reads pass
    require_v0_projection=False and get (source, policy_gaps) instead, limited to
    gap_code's company when given.
    """
    from a_share_research.policy.v0 import account_store
    try:
        with nullcontext() if conn.in_transaction else db.transaction(conn,immediate=False):
            source,gaps=_read(conn,Path(directory),row,verify_evidence=verify_evidence,
                              require_v0_projection=require_v0_projection,gap_code=gap_code)
    except (ValueError, TypeError, KeyError, IndexError, ArithmeticError, sqlite3.Error, OSError, RecursionError) as exc:
        if isinstance(exc,(AccountInputError,account_store.PolicyProjectionGap)): raise
        raise AccountInputError('无法核对账本、资产证据或账户周期分析') from None
    return source if require_v0_projection else (source,gaps)
