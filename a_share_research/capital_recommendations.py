"""Pre-trade capital recommendations and their frozen host inputs and ruling."""
from collections.abc import Collection
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import json
import sqlite3
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator

from a_share_research import db, gate, model_profile
from a_share_research.policy.scenario_request import Code, Quantity
from a_share_research.policy.v0.portfolio_scenario import Holding
from a_share_research.policy.v0.trading_costs import Side


@dataclass(frozen=True)
class PricedHolding(Holding):
    close: Decimal


@dataclass(frozen=True, kw_only=True)
class Snapshot:
    as_of: datetime
    account_scope: str
    cash: Decimal
    total_assets: Decimal
    holdings: dict[str, PricedHolding]
    candidate_closes: dict[str, Decimal]
    pool_high_water: Decimal
    pool_drawdown: Decimal
    identity: str
    activation_id: int
    evidence_refs: dict[str, list[int]]


_SNAPSHOT = TypeAdapter(Snapshot)
Text = Annotated[str, Field(pattern=r'\S')]


class _Fields(BaseModel, strict=True, extra='forbid'):
    pass


class HoldingDecision(_Fields):
    action: Literal['keep', 'reduce', 'exit', 'add']
    reason: Text  # Rationale or a named evidence gap.


class ProposedLeg(_Fields):
    side: Side
    code: Code
    shares: Quantity
    framework: Text | None = None


class Change(_Fields):
    legs: list[ProposedLeg] = Field(min_length=1)
    funding_source: Text
    destination: Text
    reason_vs_keep: Text
    invalidating_evidence: Text
    valid_until: str = Field(pattern=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')

    @field_validator('valid_until')
    @classmethod
    def calendar_date(cls, value: str) -> str:
        date.fromisoformat(value)
        return value


class ResearchAsk(_Fields):
    code: Code
    # Only host-owned public text may cross from an account-aware author into blind research.
    question: Literal['订单与收入增长能否持续？', '利润是否转化为现金流？', '估值依赖哪些关键假设？',
                      '资产负债表有哪些风险？', '近期披露是否改变原有论点？']


class Proposal(_Fields):
    decision: Literal['keep', 'change']
    holdings: dict[Code, HoldingDecision]
    changes: list[Change]
    keep_reason: Text | None = None
    research: list[ResearchAsk] = Field(default_factory=list, max_length=model_profile.PROFILE.limits.capital_research_requests)


def active_research(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT company_key FROM runs u WHERE kind='research' AND status IN ('queued','running') "
        f"AND NOT ({db.HOLDINGS_AWARE}) ORDER BY company_key")]


class ProposalError(ValueError):
    """A decision author can correct this field and resubmit."""


def resolve_sell(proposal: dict, snapshot: Snapshot) -> dict:
    """Read a holding's 'sell' by its legs: every share sold is exit, fewer is reduce, none stays invalid."""
    holdings = proposal.get('holdings')
    if not isinstance(holdings, dict):
        return proposal
    sold = {}
    for change in proposal.get('changes') or []:
        for leg in (change.get('legs') or []) if isinstance(change, dict) else []:
            if isinstance(leg, dict) and leg.get('side') == 'sell' and type(leg.get('shares')) is int:
                sold[leg.get('code')] = sold.get(leg.get('code'), 0) + leg['shares']
    resolved = {}
    for code, holding in holdings.items():
        if isinstance(holding, dict) and holding.get('action') == 'sell' and code in snapshot.holdings and sold.get(code):
            holding = holding | {'action': 'exit' if sold[code] >= snapshot.holdings[code].shares else 'reduce'}
        resolved[code] = holding
    return proposal | {'holdings': resolved}


def validate_proposal(proposal: dict, snapshot: Snapshot, candidate_codes: Collection[str],
                      active_codes: Collection[str]) -> Proposal:
    parsed = Proposal.model_validate(proposal)
    held = snapshot.holdings.keys()
    requested = set()
    for i, ask in enumerate(parsed.research):
        path = f'proposal.research[{i}].code'
        if ask.code not in held and ask.code not in candidate_codes:
            raise ProposalError(f'{path} 须为本次材料中的候选或持仓代码')
        if ask.code in active_codes:
            raise ProposalError(f'{path} 已有排队或运行中的盲深研')
        if ask.code in requested:
            raise ProposalError(f'{path} 重复请求同一家公司')
        requested.add(ask.code)
    if parsed.holdings.keys() != held:
        raise ProposalError(f'proposal.holdings 缺少 {sorted(held - parsed.holdings.keys())}，'
                            f'多出 {sorted(parsed.holdings.keys() - held)}')
    if (parsed.decision == 'change') != bool(parsed.changes):
        raise ProposalError('proposal.changes 在 change 时须列出改变，在 keep 时须为空列表')
    if parsed.decision == 'keep':
        if parsed.keep_reason is None:
            raise ProposalError('proposal.keep_reason 须说明维持理由')
        for code, holding in parsed.holdings.items():
            if holding.action != 'keep':
                raise ProposalError(f'proposal.holdings.{code}.action 在 keep 时须为 keep')
    opened = set(held)
    for i, change in enumerate(parsed.changes):
        if date.fromisoformat(change.valid_until) <= snapshot.as_of.date():
            raise ProposalError(f'proposal.changes[{i}].valid_until 须晚于资金决定日期，供后续交易日执行')
        for j, leg in enumerate(change.legs):
            if leg.side == 'buy' and leg.code not in opened:
                if leg.framework is None:
                    raise ProposalError(f'proposal.changes[{i}].legs[{j}].framework 是新开仓必填字段')
                opened.add(leg.code)
    return parsed


def _record(row: sqlite3.Row) -> dict:
    return dict(row) | {field: json.loads(row[field]) for field in ('snapshot', 'proposal', 'ruling')}


def get(conn: sqlite3.Connection, recommendation_id: int) -> dict | None:
    row = conn.execute('SELECT * FROM capital_recommendations WHERE id=?', (recommendation_id,)).fetchone()
    return _record(row) if row is not None else None


def latest(conn: sqlite3.Connection, account_scope: str) -> dict | None:
    row = conn.execute('SELECT * FROM capital_recommendations WHERE account_scope=? ORDER BY id DESC LIMIT 1',
                       (account_scope,)).fetchone()
    return _record(row) if row is not None else None


def save(conn: sqlite3.Connection, *, request_id: str, created_by: int,
         snapshot: Snapshot, proposal: dict, ruling: dict, candidate_codes: Collection[str]) -> dict:
    frozen = _SNAPSHOT.dump_python(snapshot, mode='json')
    content_hash = gate.digest(dict(snapshot=frozen, proposal=proposal, ruling=ruling))
    with nullcontext() if conn.in_transaction else db.transaction(conn):
        row = conn.execute('SELECT * FROM capital_recommendations WHERE request_id=?', (request_id,)).fetchone()
        if row is None:
            validate_proposal(proposal, snapshot, candidate_codes, active_research(conn))
            row = conn.execute("""INSERT INTO capital_recommendations
                (request_id, created_at, created_by, content_hash, snapshot, proposal, ruling)
                VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                (request_id, db.now(), created_by, content_hash,
                 gate.canonical(frozen), gate.canonical(proposal), gate.canonical(ruling))).fetchone()
        elif row['content_hash'] != content_hash:
            raise ValueError('request_id 已用于不同内容的资金变动建议')
        return _record(row)
