"""Append-only shadow analysis snapshots projected into TEMP tables for monitoring."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import Field, StrictInt, StringConstraints, field_validator, model_validator

from a_share_research import db, gate
from a_share_research.account import ledger
from a_share_research.account.mirror import MANIFEST
from a_share_research.account.reconciliation import Value

TABLES = ('holding_l3_conditions', 'holding_alerts', 'holding_tier_state', 'holding_thesis_versions')
PositiveId = Annotated[StrictInt, Field(gt=0)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class L3Update(Value):
    kind: Literal['l3']
    id: PositiveId
    status: Literal['pending', 'not_triggered', 'watch', 'triggered']
    as_of: date
    evidence: Text
    next_review_date: date | None = None
    evidence_cadence: Literal['quarterly', 'semiannual', 'annual', 'event', 'unspecified'] | None = None


class AlertUpdate(Value):
    kind: Literal['alert']
    id: PositiveId
    status: Literal['pending', 'resolved']
    evidence: Text


class TierUpdate(Value):
    kind: Literal['tier']
    tier: Literal['tier1', 'tier2', 'tier3']
    status: Literal['pending', 'completed']
    # Entry-time exemptions and exit-path configuration are not ordinary status changes.


class Condition(Value):
    condition: Text
    scope: Literal['aggregate', 'core_driver', 'non_core', 'governance']
    action: Literal['review', 'reduce', 'exit']
    materiality_basis: Text
    temporary_exit_rule: Text
    evidence_cadence: Literal['quarterly', 'semiannual', 'annual', 'event', 'unspecified'] = 'unspecified'

    @model_validator(mode='after')
    def action_scope(self):
        if self.scope == 'non_core' and self.action != 'review':
            raise ValueError('non_core 条件仅允许 review')
        return self


class ThesisRewrite(Value):
    kind: Literal['thesis']
    l1: Text
    l2: Text
    rewrite_reason: Text
    retire_l3_ids: list[PositiveId]
    new_l3: list[Condition] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_retirements(self):
        if len(self.retire_l3_ids) != len(set(self.retire_l3_ids)):
            raise ValueError('退休条件编号不能重复')
        return self


class AlertOpen(Value):
    kind: Literal['alert_open']
    level: Literal['yellow', 'red']
    category: Literal['holding_deterioration', 'entry_valuation', 'unverified']
    reason_code: Text
    reason: Text
    evidence: Text
    review_due: str | None = None

    @field_validator('review_due')
    @classmethod
    def due_date(cls, value):
        if value is None:
            return value
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError('预警复核时间须有时区')
        return parsed.isoformat()


Change = Annotated[L3Update | AlertUpdate | TierUpdate | ThesisRewrite | AlertOpen, Field(discriminator='kind')]


class Update(Value):
    expected_version: Annotated[StrictInt, Field(ge=0)]
    evidence_hashes: list[Text] = Field(min_length=1)
    reason: Text
    changes: list[Change] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_targets(self):
        targets = [(c.kind, c.tier if isinstance(c, TierUpdate) else
                    c.reason_code if isinstance(c, AlertOpen) else
                    0 if isinstance(c, ThesisRewrite) else c.id) for c in self.changes]
        if any(isinstance(c, ThesisRewrite) for c in self.changes) and any(isinstance(c, L3Update) for c in self.changes):
            raise ValueError('论点重写与 L3 状态更新须分批提交')
        if len(targets) != len(set(targets)):
            raise ValueError('同一批次不能重复更新同一状态')
        return self


class Choice(Value):
    holding_id: PositiveId
    expected_version: Annotated[StrictInt, Field(ge=0)]
    legacy_hash: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    select: Literal['legacy', 'shadow']


class Rebase(Value):
    choices: list[Choice] = Field(min_length=1)
    evidence_hashes: list[Text] = Field(min_length=1)
    reason: Text

    @model_validator(mode='after')
    def unique_holdings(self):
        ids = [item.holding_id for item in self.choices]
        if len(ids) != len(set(ids)):
            raise ValueError('同批持仓周期不能重复')
        return self


def baseline(conn, holding_id):
    """Read the most recently acknowledged mirror, preserving the original baseline forever."""
    row = conn.execute("SELECT source,request,snapshot FROM main.account_analysis_history WHERE holding_id=? AND account_id=''"
                       " AND source IN ('legacy_baseline','legacy_rebase') ORDER BY version DESC LIMIT 1",
                       (holding_id,)).fetchone()
    if row is None:
        raise ledger.LedgerError('尚未建立分析基线', 404)
    try:
        request, snapshot = json.loads(row[1]), json.loads(row[2])
        if row[0] == 'legacy_baseline':
            return snapshot
        parsed = Rebase.model_validate(request['rebase'])
        choice = next(c for c in parsed.choices if c.holding_id == holding_id)
        if not isinstance(request['legacy_snapshot'], dict):
            raise ValueError
        if choice.legacy_hash is not None and choice.legacy_hash != gate.digest(request['legacy_snapshot']):
            raise ValueError
        return request['legacy_snapshot']
    except (ValueError, TypeError, KeyError, StopIteration):
        raise ledger.LedgerError('已确认基线记录损坏，须检查完整性') from None


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS account_analysis_history (
        id INTEGER PRIMARY KEY, holding_id INTEGER NOT NULL, company_key TEXT,
        version INTEGER NOT NULL, parent_id INTEGER REFERENCES account_analysis_history(id),
        request_hash TEXT NOT NULL, source TEXT NOT NULL, actor_key_id INTEGER,
        created_at TEXT NOT NULL, snapshot_hash TEXT NOT NULL, evidence_hashes TEXT NOT NULL, request TEXT NOT NULL, snapshot TEXT NOT NULL,
        UNIQUE(holding_id,version), UNIQUE(holding_id,request_hash))''')
    conn.execute('CREATE INDEX IF NOT EXISTS account_analysis_company ON account_analysis_history(company_key,id)')
    for operation in ('UPDATE', 'DELETE'):
        conn.execute(f'''CREATE TRIGGER IF NOT EXISTS account_analysis_no_{operation.lower()}
            BEFORE {operation} ON account_analysis_history
            BEGIN SELECT RAISE(ABORT,'analysis history is append-only'); END''')


_LEGACY_COLUMNS = ('id','holding_id','company_key','version','parent_id','request_hash','source','actor_key_id',
                   'created_at','snapshot_hash','evidence_hashes','request','snapshot')
_SCOPED_COLUMNS = (*_LEGACY_COLUMNS,'account_id','cycle_id')
_V31_SCOPED_COLUMNS = tuple(c for c in _SCOPED_COLUMNS if c != 'snapshot_hash')
_TEMP = 'account_analysis_history_scope_migration'


def migrate_scope(conn: sqlite3.Connection) -> None:
    """Rebuild immutable history in the caller's migration transaction, retaining self-parent IDs.

    The replacement table references itself while copying. Deferral permits dropping the
    old self-referencing table; ALTER TABLE then renames the new self-reference atomically.
    Foreign-key deferral lasts until the caller commits or rolls back this transaction.
    """
    if not conn.in_transaction:
        raise ValueError('分析账户作用域迁移须在事务内执行')
    columns = tuple(row[1] for row in conn.execute('PRAGMA table_info(account_analysis_history)'))
    if columns in (_SCOPED_COLUMNS, _V31_SCOPED_COLUMNS):
        return
    if columns != _LEGACY_COLUMNS:
        raise ValueError('分析历史结构不符合迁移输入，不能丢弃或猜测额外列')
    schema = [row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='account_analysis_history'"
        " AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type,name")]
    conn.execute('PRAGMA defer_foreign_keys=ON')
    conn.execute(f'''CREATE TABLE {_TEMP} (
        id INTEGER PRIMARY KEY, holding_id INTEGER NOT NULL, company_key TEXT,
        version INTEGER NOT NULL, parent_id INTEGER REFERENCES {_TEMP}(id),
        request_hash TEXT NOT NULL, source TEXT NOT NULL, actor_key_id INTEGER,
        created_at TEXT NOT NULL, snapshot_hash TEXT NOT NULL, evidence_hashes TEXT NOT NULL,
        request TEXT NOT NULL, snapshot TEXT NOT NULL,
        account_id TEXT NOT NULL DEFAULT '', cycle_id TEXT NOT NULL DEFAULT '',
        CHECK((account_id='' AND cycle_id='') OR (account_id<>'' AND cycle_id<>'')),
        UNIQUE(account_id,holding_id,version), UNIQUE(account_id,holding_id,request_hash))''')
    names = ','.join(_LEGACY_COLUMNS)
    conn.execute(f'INSERT INTO {_TEMP} ({names}) SELECT {names} FROM account_analysis_history')
    if conn.execute(f'PRAGMA foreign_key_check({_TEMP})').fetchone():
        raise ValueError('分析历史父链外键不完整，迁移已停止')
    conn.execute('DROP TABLE account_analysis_history')
    conn.execute(f'ALTER TABLE {_TEMP} RENAME TO account_analysis_history')
    for statement in schema:
        conn.execute(statement)
    conn.execute("CREATE UNIQUE INDEX account_analysis_cycle_version ON account_analysis_history(account_id,cycle_id,version) WHERE account_id<>''")
    conn.execute("CREATE UNIQUE INDEX account_analysis_cycle_request ON account_analysis_history(account_id,cycle_id,request_hash) WHERE account_id<>''")


def latest_revision(conn, holding_id, *, account_id):
    return conn.execute('SELECT * FROM account_analysis_history WHERE holding_id=? AND account_id=? ORDER BY version DESC LIMIT 1',
                        (holding_id, account_id)).fetchone()


def revision_result(row):
    return dict(revision_id=row['id'], holding_id=row['holding_id'], company_key=row['company_key'],
                version=row['version'], parent_id=row['parent_id'], source=row['source'], mode='shadow',
                actor_key_id=row['actor_key_id'], recorded_at=row['created_at'], request_hash=row['request_hash'],
                evidence_hashes=json.loads(row['evidence_hashes']), snapshot=json.loads(row['snapshot']),
                account_id=row['account_id'], cycle_id=row['cycle_id'])


def capture(conn, holding_id):
    result = {}
    for table in TABLES:
        columns = MANIFEST[table]
        rows = conn.execute(f"SELECT {','.join(columns)} FROM main.{table} WHERE holding_id=? ORDER BY 1", (holding_id,))
        result[table] = [dict(zip(columns, row)) for row in rows]
    return result


def insert_revision(conn, holding, version, parent, source, principal, request, hashes, snapshot, *, account_id, cycle_id):
    cursor = conn.execute('''INSERT INTO account_analysis_history
        (holding_id,company_key,version,parent_id,request_hash,source,actor_key_id,created_at,evidence_hashes,request,snapshot,account_id,cycle_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (holding['id'], holding['company_key'], version, parent, gate.digest(request), source, principal.key_id,
         db.now(), gate.canonical(hashes), gate.canonical(request), gate.canonical(snapshot), account_id, cycle_id))
    return revision_result(conn.execute('SELECT * FROM account_analysis_history WHERE id=?', (cursor.lastrowid,)).fetchone())


def current(conn, principal, holding_id: int, *, account_id) -> dict:
    ledger.authorize(conn, principal)
    row = latest_revision(conn, holding_id, account_id=account_id)
    if row is None:
        raise ledger.LedgerError('尚未建立该持仓周期的分析基线', 404)
    return revision_result(row)


def history(conn, principal, holding_id: int, *, account_id, after_id: int = 0, limit: int = 100) -> dict:
    ledger.authorize(conn, principal)
    if type(after_id) is not int or after_id < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ledger.LedgerError('历史分页参数无效', 422)
    rows = conn.execute('SELECT * FROM account_analysis_history WHERE holding_id=? AND account_id=? AND id>? ORDER BY id LIMIT ?',
                        (holding_id, account_id, after_id, limit)).fetchall()
    return {'revisions': [revision_result(r) for r in rows], 'next_after_id': rows[-1]['id'] if rows else after_id}


def _one(snapshot, table, identity):
    rows = [r for r in snapshot[table] if r.get('id', r.get('holding_id')) == identity]
    if len(rows) != 1:
        raise ledger.LedgerError('状态实体不存在或不唯一')
    return rows[0]


def _next_id(conn, snapshot, table):
    # IDs will later populate the legacy-shaped projection, so they must be unique across holdings.
    historical = conn.execute("SELECT max(json_extract(j.value,'$.id')) FROM account_analysis_history h,"
                              " json_each(h.snapshot,?) j", ('$.' + table,)).fetchone()[0] or 0
    legacy = conn.execute(f'SELECT coalesce(max(id),0) FROM {table}').fetchone()[0]
    sequence = conn.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).fetchone()
    issued = sequence[0] if sequence else 0
    return max(historical, legacy, issued, max((r['id'] for r in snapshot[table]), default=0)) + 1


def _rewrite(conn, snapshot, holding_id, change, stamp):
    conditions = snapshot['holding_l3_conditions']
    active = [r for r in conditions if r['is_active']]
    if set(change.retire_l3_ids) != {r['id'] for r in active}:
        raise ledger.LedgerError('退休编号须完整覆盖本持仓周期全部活动 L3')
    theses = snapshot['holding_thesis_versions']
    prior = [r for r in theses if r['status'] == 'active']
    if len(prior) > 1:
        raise ledger.LedgerError('活动论点不唯一，须先核对基线')
    thesis_id = _next_id(conn, snapshot, 'holding_thesis_versions')
    for row in prior:
        row['status'] = 'superseded'
    theses.append(dict(id=thesis_id, holding_id=holding_id, version=max((r['version'] for r in theses), default=0)+1,
                       l1=change.l1, l2=change.l2, rewrite_reason=change.rewrite_reason, status='active', created_at=stamp))
    for row in active:
        row.update(is_active=0, retired_at=stamp, retired_reason=change.rewrite_reason, updated_at=stamp)
    for item in change.new_l3:
        conditions.append(dict(id=_next_id(conn, snapshot, 'holding_l3_conditions'), holding_id=holding_id,
            condition_text=item.condition, origin_type='new_monitoring', status='pending', evidence=None,
            as_of=None, next_review_date=None, temporary_exit_rule=item.temporary_exit_rule,
            created_at=stamp, updated_at=stamp, thesis_version_id=thesis_id, is_active=1,
            retired_at=None, retired_reason=None, condition_scope=item.scope, action_level=item.action,
            materiality_basis=item.materiality_basis, evidence_cadence=item.evidence_cadence))


def _open_alert(conn, snapshot, holding, change, stamp):
    alerts = snapshot['holding_alerts']
    matches = [r for r in alerts if r['reason_code'] == change.reason_code and r['status'] != 'resolved']
    if len(matches) > 1:
        raise ledger.LedgerError('同一原因的未解除预警不唯一')
    if matches:
        row = matches[0]
        due = row['review_due'] if change.reason_code == 'price_stop2_liquidity_defer' and row['review_due'] is not None else change.review_due
        row.update(level=change.level, category=change.category, reason=change.reason, evidence=change.evidence,
                   review_due=due, updated_at=stamp)
    else:
        alerts.append(dict(id=_next_id(conn, snapshot, 'holding_alerts'), holding_id=holding['id'], code=holding['code'],
            level=change.level, category=change.category, reason_code=change.reason_code, reason=change.reason,
            status='active', evidence=change.evidence, opened_at=stamp, review_due=change.review_due,
            resolved_at=None, resolution_evidence=None, updated_at=stamp))


def apply_changes(conn, holding, snapshot, changes):
    """Apply validated changes to one caller-owned snapshot; caller commits the complete revision."""
    holding_id = holding['id']
    stamp = db.now()
    for change in changes:
        if isinstance(change, L3Update):
            row = _one(snapshot, 'holding_l3_conditions', change.id)
            if not row['is_active']:
                raise ledger.LedgerError('已退役 L3 条件不可更新')
            row.update(status=change.status, as_of=change.as_of.isoformat(), evidence=change.evidence,
                       next_review_date=change.next_review_date.isoformat() if change.next_review_date else None,
                       updated_at=stamp)
            if change.evidence_cadence is not None:
                row['evidence_cadence'] = change.evidence_cadence
        elif isinstance(change, AlertUpdate):
            row = _one(snapshot, 'holding_alerts', change.id)
            if row['status'] == 'resolved' or change.status == 'pending' and row['status'] != 'active':
                raise ledger.LedgerError('预警当前状态不允许该更新')
            row.update(status=change.status, updated_at=stamp)
            if change.status == 'resolved':
                row.update(resolved_at=stamp, resolution_evidence=change.evidence)
            else:
                row['evidence'] = change.evidence
        elif isinstance(change, ThesisRewrite):
            _rewrite(conn, snapshot, holding_id, change, stamp)
        elif isinstance(change, AlertOpen):
            _open_alert(conn, snapshot, holding, change, stamp)
        else:
            row = _one(snapshot, 'holding_tier_state', holding_id)
            if (
                row.get('exit_path') is not None
                or row.get('exemption_framework') is not None
                or any(
                    row.get(f'tier{n}_status') not in ('pending', 'completed')
                    for n in (1, 2, 3)
                )
            ):
                raise ledger.LedgerError('Tier 当前状态无效，不能由普通状态更新更改')
            row.update({change.tier + '_status': change.status, 'updated_at': stamp})


def inspect(conn) -> list[str]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_analysis_history'").fetchone():
        return []
    problems, previous, rebases = [], {}, {}
    fields = {row[1] for row in conn.execute('PRAGMA table_info(account_analysis_history)')}
    defaults = ''.join(f", '' AS {name}" for name in ('account_id', 'cycle_id') if name not in fields)
    cursor = conn.execute(f'SELECT *{defaults} FROM account_analysis_history ORDER BY account_id,holding_id,version')
    columns = [c[0] for c in cursor.description]
    for values in cursor:
        row = dict(zip(columns, values))
        label = f"分析历史 {row['id']}"
        subject = (row['account_id'], row['holding_id'])
        parent = previous.get(subject)
        expected = (parent['version'] + 1, parent['id']) if parent else (0, None)
        if (row['version'], row['parent_id']) != expected:
            problems.append(label + '：版本或前序关系不一致')
        if parent and (row['company_key'],row['cycle_id']) != (parent['company_key'],parent['cycle_id']):
            problems.append(label + '：持仓周期公司身份变化')
        try:
            request, snapshot = json.loads(row['request']), json.loads(row['snapshot'])
            hashes = json.loads(row['evidence_hashes'])
            if gate.digest(request) != row['request_hash'] or ('snapshot_hash' in row and row['snapshot_hash'] is not None and gate.digest(snapshot) != row['snapshot_hash']):
                problems.append(label + '：请求或快照哈希不一致')
            if not isinstance(snapshot, dict) or set(snapshot) != set(TABLES):
                raise ValueError
            for table in TABLES:
                states = snapshot[table]
                if not isinstance(states, list) or any(not isinstance(r, dict) or r.get('holding_id') != row['holding_id'] for r in states):
                    raise ValueError
            if row['source'] == 'journal_baseline':
                from a_share_research.account.cycle_analysis import inspect_baseline
                problems.extend(label + '：' + issue for issue in inspect_baseline(conn,row,request,snapshot,hashes))
            elif row['source'] == 'legacy_baseline':
                if row['account_id'] or row['version'] != 0 or hashes or request != {'source':'legacy_baseline', 'holding_id':row['holding_id'], 'snapshot':snapshot}:
                    problems.append(label + '：旧基线来源不一致')
            elif row['source'] == 'assistant':
                parsed = Update.model_validate(request)
                if row['version'] == 0 or parsed.expected_version != row['version'] - 1 or hashes != parsed.evidence_hashes:
                    problems.append(label + '：追加请求版本或证据不一致')
            elif row['source'] == 'legacy_rebase':
                parsed = Rebase.model_validate(request['rebase'])
                choice = next((c for c in parsed.choices if c.holding_id == row['holding_id']), None)
                group_key = request['rebase_hash'] if 'rebase_hash' in request else gate.digest(request['rebase'])
                group = rebases.setdefault(group_key, ({c.holding_id for c in parsed.choices}, set()))
                group[1].add(row['holding_id'])
                expected_snapshot = request['legacy_snapshot'] if choice and choice.select == 'legacy' else json.loads(parent['snapshot']) if parent else None
                if (row['account_id'] or not choice or not parent or choice.expected_version != row['version']-1
                        or (choice.legacy_hash is not None and choice.legacy_hash != gate.digest(request['legacy_snapshot']))
                        or ('rebase_hash' in request and request['rebase_hash'] != gate.digest(request['rebase']))
                        or hashes != parsed.evidence_hashes or snapshot != expected_snapshot):
                    problems.append(label + '：基线协调内容或版本不一致')
            else:
                problems.append(label + '：未知来源')
        except (ValueError, TypeError, KeyError):
            problems.append(label + '：请求或快照非法')
        previous[subject] = row
    for expected, actual in rebases.values():
        if expected != actual:
            problems.append('分析协调批次缺少持仓周期回执')
    return problems
