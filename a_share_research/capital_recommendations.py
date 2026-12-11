"""Pre-trade capital recommendations and their frozen host inputs and ruling."""
from collections.abc import Collection, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import json
import sqlite3
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator

from a_share_research import db, gate, model_profile, research_queries
from a_share_research.core.trading_costs import Side
from a_share_research.account.reconciliation import Code
from a_share_research.account.positions import PositiveId as Quantity
from a_share_research.prompts import KEEP_REASON_CHARS, MAX_ALTERNATIVES
from a_share_research.policy import domain
from a_share_research.policy.portfolio_scenario import Holding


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
    ready_codes: tuple[str, ...] = ()


SNAPSHOT = TypeAdapter(Snapshot)
Text = Annotated[str, Field(pattern=r'\S')]


class Fields(BaseModel, strict=True, extra='forbid'):
    pass


class HoldingDecision(Fields):
    # Legs say sell, so authors carry the word over; validation resolves it to exit or reduce by the legs.
    action: Literal['keep', 'reduce', 'exit', 'add', 'sell']
    reason: Text  # Rationale or a named evidence gap.


class ProposedLeg(Fields):
    side: Side
    code: Code
    shares: Quantity
    framework: Text | None = None


class Change(Fields):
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


# Append-only: frozen PresetQuestionRef entries reference these questions by zero-based index.
RESEARCH_QUESTIONS = ('订单与收入增长能否持续？', '利润是否转化为现金流？', '估值依赖哪些关键假设？',
                      '资产负债表有哪些风险？', '近期披露是否改变原有论点？',
                      '行业监管定价、外部关税管制或汇率波动是否改变盈利与估值假设？')


class Alternative(Fields):
    legs: list[ProposedLeg] = Field(min_length=1)
    verdict: Text  # Why it was not adopted; the host recomputes its amounts.


LATEST_PER_CLOSE_DAY = (
    "NOT EXISTS (SELECT 1 FROM capital_recommendations newer "
    "WHERE newer.account_scope=r.account_scope "
    "AND substr(newer.request_id,-10)=substr(r.request_id,-10) "
    "AND newer.id>r.id)"
)


class _QuestionRef(Fields):
    code: Code
    index: int = Field(ge=0)


class CardGapRef(_QuestionRef):
    kind: Literal['card_gap']


class PresetQuestionRef(_QuestionRef):
    kind: Literal['preset_question']


ResearchAskTarget = Annotated[CardGapRef | PresetQuestionRef, Field(discriminator='kind')]


class ResearchAsk(Fields):
    target: ResearchAskTarget

    def public_questions(self, gaps: Mapping[str, Sequence[str]]) -> Sequence[str]:
        if isinstance(self.target, CardGapRef):
            return gaps.get(self.target.code, ())
        return RESEARCH_QUESTIONS


class Proposal(Fields):
    decision: Literal['keep', 'change']
    holdings: dict[Code, HoldingDecision]
    changes: list[Change]
    keep_reason: Text | None = None
    alternatives: list[Alternative] = Field(default_factory=list, max_length=MAX_ALTERNATIVES)
    research: list[ResearchAsk] = Field(default_factory=list)


def active_research(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT company_key FROM runs u WHERE kind='research' AND status IN ('queued','running') "
        f"AND NOT ({research_queries.HOLDINGS_AWARE}) ORDER BY company_key")]


class ProposalError(ValueError):
    """A decision author can correct this field and resubmit."""


def _check_research_queue(research: list[ResearchAsk], active_codes: Collection[str]) -> None:
    for i, ask in enumerate(research):
        if ask.target.code in active_codes:
            raise ProposalError(f'proposal.research[{i}].target.code 已有排队或运行中的盲深研')


def validate_legs(legs: Collection[ProposedLeg], *, held: Collection[str], candidate_codes: Collection[str],
                  ready_codes: Collection[str], frameworks: Mapping[str, str | None] | None = None,
                  path_prefix: str = 'legs', opened: set[str] | None = None) -> set[str]:
    """Validate candidate membership, readiness and opening frameworks for each leg."""
    opened_codes = set(held) if opened is None else set(opened)
    allowed = set(held) | set(candidate_codes)
    for j, leg in enumerate(legs):
        code_path = f'{path_prefix}[{j}].code'
        if leg.code not in allowed:
            raise ProposalError(f'{code_path} 须为本次材料中的候选或持仓代码')
        if leg.framework is not None and leg.framework not in domain.FRAMEWORK_ALIASES:
            raise ProposalError(f'{path_prefix}[{j}].framework 须为有效框架（A/B/C/D/E/F 或全称）')
        if leg.side == 'buy' and leg.code not in opened_codes:
            path = f'{path_prefix}[{j}].framework'
            if frameworks is not None and leg.code in frameworks:
                expected = frameworks[leg.code]
                if expected is None:
                    raise ProposalError(f'{code_path} {leg.code} 的行业未确认，材料 opening '
                                        '未给出框架，暂不新开仓；可在 research 中提出补证问题')
                if leg.framework is None:
                    raise ProposalError(f'{path} 是新开仓必填字段，须为 {expected}')
                if domain.FRAMEWORK_ALIASES.get(leg.framework) != expected:
                    raise ProposalError(f'{path} 须为 {expected}，即材料中该候选 opening 按行业给出的框架')
            elif leg.framework is None:
                raise ProposalError(f'{path} 是新开仓必填字段')
            if leg.code not in ready_codes:
                raise ProposalError(f'{code_path} {leg.code} 尚未就绪，移除该买入腿或选择材料中 ready=true 的候选')
            opened_codes.add(leg.code)
    return opened_codes


def validate_proposal(proposal: dict, snapshot: Snapshot, candidate_codes: Collection[str],
                      active_codes: Collection[str], frameworks: Mapping[str, str | None] | None = None,
                      gaps: Mapping[str, Sequence[str]] | None = None, *, limit: int) -> Proposal:
    """Check a proposal and resolve each holding's 'sell' by its net sold shares.

    frameworks maps a candidate to the framework its material opening used; a new position must use it,
    and a candidate whose industry left it None cannot be opened. gaps maps a company to the gaps of
    its blind card in the material.
    """
    parsed = Proposal.model_validate(proposal)
    if len(parsed.research) > limit:
        raise ProposalError(f'proposal.research 至多可请求 {limit} 家公司')
    held = snapshot.holdings.keys()
    requested = set()
    for i, ask in enumerate(parsed.research):
        target = ask.target
        path = f'proposal.research[{i}].target'
        if target.code not in held and target.code not in candidate_codes:
            raise ProposalError(f'{path}.code 须为本次材料中的候选或持仓代码')
        if target.code in requested:
            raise ProposalError(f'{path}.code 重复请求同一家公司')
        requested.add(target.code)
        choices = ask.public_questions(gaps or {})
        if target.index >= len(choices):
            source = f'{target.code} 卡片 gaps' if isinstance(target, CardGapRef) else 'research_questions'
            raise ProposalError(f'{path}.index 超出 {source} 范围（共 {len(choices)} 项，索引从 0 起）')
        if not choices[target.index].strip():
            raise ProposalError(f'{path}.index 指向空白问题，请选择有内容的一项')
    _check_research_queue(parsed.research, active_codes)
    if parsed.holdings.keys() != held:
        raise ProposalError(f'proposal.holdings 缺少 {sorted(held - parsed.holdings.keys())}，'
                            f'多出 {sorted(parsed.holdings.keys() - held)}')
    if (parsed.decision == 'change') != bool(parsed.changes):
        raise ProposalError('proposal.changes 在 change 时须列出改变，在 keep 时须为空列表')
    if parsed.decision == 'keep':
        if parsed.keep_reason is None:
            raise ProposalError('proposal.keep_reason 须说明维持理由')
        if len(parsed.keep_reason) > KEEP_REASON_CHARS:
            raise ProposalError(f'proposal.keep_reason 共 {len(parsed.keep_reason)} 字，须不超过 {KEEP_REASON_CHARS} 字：'
                                '只写维持的判断与依据，比较过的方案列入 proposal.alternatives，金额由宿主重算展示')
        for code, holding in parsed.holdings.items():
            if holding.action != 'keep':
                raise ProposalError(f'proposal.holdings.{code}.action 在 keep 时须为 keep')
    opened = set(held)
    net_sold = {}
    for i, change in enumerate(parsed.changes):
        if date.fromisoformat(change.valid_until) <= snapshot.as_of.date():
            raise ProposalError(f'proposal.changes[{i}].valid_until 须晚于资金决定日期，供后续交易日执行')
        opened = validate_legs(change.legs, held=held, candidate_codes=candidate_codes, ready_codes=snapshot.ready_codes,
                               frameworks=frameworks, path_prefix=f'proposal.changes[{i}].legs', opened=opened)
        for leg in change.legs:
            net_sold[leg.code] = net_sold.get(leg.code, 0) + (leg.shares if leg.side == 'sell' else -leg.shares)
    for i, alternative in enumerate(parsed.alternatives):
        validate_legs(alternative.legs, held=held, candidate_codes=candidate_codes, ready_codes=snapshot.ready_codes,
                      frameworks=frameworks, path_prefix=f'proposal.alternatives[{i}].legs')
    for code, holding in parsed.holdings.items():
        if holding.action == 'sell':
            sold = net_sold.get(code, 0)
            if sold <= 0:
                raise ProposalError(f'proposal.holdings.{code}.action 为 sell 时须有该股的净卖出腿；不卖出请用 keep 或 add')
            holding.action = 'exit' if sold >= snapshot.holdings[code].shares else 'reduce'
    return parsed


def resolved(proposal: dict, parsed: Proposal) -> dict:
    """The submitted proposal with each holding action as validation resolved it."""
    return proposal | {'holdings': {code: holding | {'action': parsed.holdings[code].action}
                                    for code, holding in proposal['holdings'].items()}}


def _record(row: sqlite3.Row) -> dict:
    return dict(row) | {field: json.loads(row[field]) for field in ('snapshot', 'proposal', 'ruling')}


def get(conn: sqlite3.Connection, recommendation_id: int) -> dict | None:
    row = conn.execute('SELECT * FROM capital_recommendations WHERE id=?', (recommendation_id,)).fetchone()
    return _record(row) if row is not None else None


def save(conn: sqlite3.Connection, *, request_id: str, created_by: int,
         snapshot: Snapshot, proposal: dict, ruling: dict, candidate_codes: Collection[str],
         parsed: Proposal | None = None) -> dict:
    """Save a resolved proposal. If provided, parsed is its validation against the session's frozen material."""
    frozen = SNAPSHOT.dump_python(snapshot, mode='json')
    proposal_json = gate.canonical(proposal)
    content_hash = gate.digest(dict(snapshot=frozen, proposal=proposal, ruling=ruling))
    with nullcontext() if conn.in_transaction else db.transaction(conn):
        row = conn.execute('SELECT * FROM capital_recommendations WHERE request_id=?', (request_id,)).fetchone()
        if row is None:
            if parsed is None:
                limit = model_profile.load_active().profile.limits.capital_research_requests
                parsed = validate_proposal(proposal, snapshot, candidate_codes, active_research(conn), limit=limit)
            elif parsed.research:
                # A blind run can be queued after the session's material was frozen.
                _check_research_queue(parsed.research, active_research(conn))
            if gate.canonical(parsed.model_dump(exclude_unset=True)) != proposal_json:
                raise ValueError('入账内容须与已校验提案一致，proposal.holdings 中的 sell 须先按卖出腿解析为 exit 或 reduce')
            row = conn.execute("""INSERT INTO capital_recommendations
                (request_id, created_at, created_by, content_hash, snapshot, proposal, ruling)
                VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                (request_id, db.now(), created_by, content_hash,
                 gate.canonical(frozen), proposal_json, gate.canonical(ruling))).fetchone()
        elif row['content_hash'] != content_hash:
            raise ValueError('request_id 已用于不同内容的资金变动建议')
        return _record(row)
