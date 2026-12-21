"""Pre-trade capital recommendations and their frozen host inputs and ruling."""
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import json
import re
import sqlite3
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator, model_validator

from a_share_research import db, gate, research_queries, stance, valuation
from a_share_research.core.trading_costs import Side
from a_share_research.account.reconciliation import Code
from a_share_research.account.positions import PositiveId as Quantity
from a_share_research.policy import domain
from a_share_research.policy.portfolio_scenario import Holding

MAX_ALTERNATIVES = 4
KEEP_REASON_CHARS = 200


@dataclass(frozen=True)
class PricedHolding(Holding):
    close: Decimal
    stop_loss_15: Annotated[Decimal | None, Field(exclude_if=lambda v: v is None)] = None
    active_theses: Annotated[tuple[dict, ...], Field(exclude_if=lambda v: not v)] = ()


@dataclass(frozen=True)
class ReviewItem:
    id: str
    code: str | None
    reason_code: str
    text: str
    dedup_key: tuple[str | int | None, ...]
    citable: bool


@dataclass(frozen=True)
class DecisionEvidence:
    id: str
    code: str | None
    text: str
    is_new: bool


@dataclass(frozen=True)
class PreviousDecision:
    recommendation_id: int
    close_day: str
    decision: str
    net_shares: dict[str, int]
    same_ledger: bool | None
    since_close_day: str  # Evidence counts as new from the day this unchanged plan was first proposed.
    evidence_checked: bool  # False when the plan predates the evidence rule, so repeating it must make the case.
    execution: Annotated[dict | None, Field(exclude_if=lambda v: v is None)] = None


Text = Annotated[str, Field(pattern=r'\S')]
ConfirmationStatus = Literal['单卡待二检', '缺独立二检', '首卡未覆盖重大披露', '已独立二检']
StanceAction = Literal['现在分批', '等价格', '回避', '等证据']
CandidateTrial = Literal['not_ready', 'policy_halted', 'framework_unconfirmed', 'executable', 'blocked', 'not_evaluated']
FiniteThreshold = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Fields(BaseModel, strict=True, extra='forbid'):
    pass


class CandidateEvidence(Fields):
    code: Code
    name: Text
    ready: bool
    thresholds: list[FiniteThreshold | None] = Field(min_length=1)
    stance_actions: list[StanceAction] = Field(min_length=1)
    confirmation: ConfirmationStatus
    trial: CandidateTrial
    blocker_code: Text | None = None

    @model_validator(mode='after')
    def check_consistency(self) -> 'CandidateEvidence':
        if len(self.stance_actions) != len(self.thresholds):
            raise ValueError('stance_actions 长度须与 thresholds 一致')
        expected_cards = 1 if self.confirmation == '单卡待二检' else 2
        if len(self.thresholds) != expected_cards:
            raise ValueError(f'confirmation={self.confirmation} 须对应 {expected_cards} 张卡的 thresholds 与 stance_actions')
        if self.ready:
            if self.confirmation != '已独立二检':
                raise ValueError('ready=true 的候选 confirmation 须为 已独立二检')
            if any(t is None for t in self.thresholds):
                raise ValueError('ready=true 的候选 thresholds 不得含空值')
            if self.trial == 'not_ready':
                raise ValueError('ready=true 的候选 trial 不得为 not_ready')
        elif self.trial != 'not_ready':
            raise ValueError('ready=false 的候选 trial 须为 not_ready')
        if self.trial == 'blocked':
            if self.blocker_code is None:
                raise ValueError('trial=blocked 须提供 blocker_code')
        elif self.trial != 'policy_halted' and self.blocker_code is not None:
            raise ValueError(f'trial={self.trial} 不得携带 blocker_code')
        return self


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
    addable_codes: tuple[str, ...] = ()  # Held codes at or below their blind card's buy threshold.
    posted_batch_id: int | None = None
    candidate_evidence: tuple[CandidateEvidence, ...] | None = None
    review_items: tuple[ReviewItem, ...] | None = None
    citable_evidence: tuple[DecisionEvidence, ...] | None = None
    previous_decision: PreviousDecision | None = None

    @property
    def review_ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.review_items or ())


SNAPSHOT = TypeAdapter(Snapshot)


class HoldingDecision(Fields):
    reason: Text = Field(description='持有、减仓或退出的依据，或指名缺哪项证据')


class RequestedLeg(Fields):
    side: Side
    code: Code
    shares: Quantity


class ProposedLeg(RequestedLeg):
    framework: Text | None = None


class Change[T: RequestedLeg](Fields):
    legs: list[T] = Field(min_length=1)
    funding_source: Text = Field(description='资金来源')
    destination: Text = Field(description='资金去向')
    reason_vs_keep: Text = Field(description='说明目标仓位为何优于维持、所引证据支持或反对哪个方向，以及这次变动为何值得付费')
    evidence_ids: list[Text] = Field(default_factory=list,
                                     description='evaluate_legs 返回的 evidence_required 各项 satisfied_by 中的编号')
    invalidating_evidence: Text = Field(description='一条可观察的推翻证据')
    valid_until: str = Field(pattern=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$', description='方案有效期')

    @field_validator('valid_until')
    @classmethod
    def calendar_date(cls, value: str) -> str:
        date.fromisoformat(value)
        return value


class Alternative[T: RequestedLeg](Fields):
    legs: list[T] = Field(min_length=1)
    # The host recomputes the amounts of an alternative.
    verdict: Text = Field(description='一句未采纳的原因，不复述金额')


_TASK_VERSION = re.compile(r'#v([1-9][0-9]*)$')


def task_key(scope: str, close_day: str, *, version: int | None = None) -> str:
    """Build the durable task and recommendation key for a scope and exchange close."""
    # Otherwise the first decision for "pool#v1" would reuse the rerun key for "pool".
    if version is None and _TASK_VERSION.search(scope):
        return f'capital-base:{scope}:{close_day}'
    suffix = f'#v{version}' if version is not None else ''
    return f'capital:{scope}{suffix}:{close_day}'


def latest_task(conn: sqlite3.Connection, scope: str | None,
                close_day: str | None = None) -> sqlite3.Row | None:
    """Find the latest task in the requested scope, optionally for a single close."""
    if scope is None:
        return None
    if close_day is None:
        return conn.execute("""
            SELECT id, request_id, scope, close_day, ledger_version, status, recommendation_id, error
            FROM capital_decision_tasks
            WHERE scope=?
            ORDER BY id DESC LIMIT 1
        """, (scope,)).fetchone()
    return conn.execute("""
        SELECT id, request_id, scope, close_day, ledger_version, status, recommendation_id, error
        FROM capital_decision_tasks
        WHERE scope=? AND close_day=?
        ORDER BY id DESC LIMIT 1
    """, (scope, close_day)).fetchone()


def _posted_watermark(snapshot: Snapshot | Mapping[str, Any]) -> tuple[int | None, datetime | None]:
    if isinstance(snapshot, Snapshot):
        batch = snapshot.posted_batch_id
        return batch, research_queries.aware_shanghai(snapshot.as_of.isoformat()) if batch is None else None
    batch = snapshot.get('posted_batch_id')
    return batch, research_queries.aware_shanghai(snapshot['as_of']) if batch is None else None


def postings_since(
    conn: sqlite3.Connection,
    account_id: str | None,
    snapshot: Snapshot | Mapping[str, Any],
    *,
    until_snapshot: Snapshot | Mapping[str, Any] | None = None,
) -> tuple[bool, int]:
    """New economic postings and still-effective trades within the requested snapshot watermark interval."""
    if account_id is None:
        return False, 0
    lower_batch, lower_at = _posted_watermark(snapshot)
    upper_batch, upper_at = _posted_watermark(until_snapshot) if until_snapshot is not None else (None, None)
    rows = conn.execute("""
        SELECT b.id AS batch_id, b.created_at, j.id AS journal_id,
               v.batch_id AS void_batch_id, vb.created_at AS void_created_at
        FROM account_batches b
        LEFT JOIN account_journal j ON j.batch_id=b.id AND j.event ->> '$.kind' IN ('buy','sell')
        LEFT JOIN account_voids v ON v.event_id=j.id
        LEFT JOIN account_batches vb ON vb.id=v.batch_id
        WHERE b.account_id=? AND b.status='posted'
            AND (b.receipt ->> '$.added' > 0 OR b.receipt ->> '$.voided' > 0)
            AND (? IS NULL OR b.id > ?)
            AND (? IS NULL OR b.id <= ?)
    """, (account_id, lower_batch, lower_batch, upper_batch, upper_batch))
    matching_batches: set[int] = set()
    effective_trades = 0
    for row in rows:
        created_at = None
        if lower_at is not None:
            created_at = research_queries.aware_shanghai(row['created_at'])
            if created_at <= lower_at:
                continue
        if upper_at is not None:
            if created_at is None:
                created_at = research_queries.aware_shanghai(row['created_at'])
            if created_at >= upper_at:
                continue
        matching_batches.add(int(row['batch_id']))
        if row['journal_id'] is not None:
            void_batch_id = row['void_batch_id']
            still_effective = void_batch_id is None
            if not still_effective and until_snapshot is not None:
                if upper_batch is not None:
                    still_effective = int(void_batch_id) > upper_batch
                else:
                    assert upper_at is not None
                    still_effective = research_queries.aware_shanghai(row['void_created_at']) >= upper_at
            if still_effective:
                effective_trades += 1
    return bool(matching_batches), effective_trades


def book_key(snapshot: Snapshot | Mapping[str, Any]) -> tuple:
    """The frozen book a recommendation was made for: book cash and the shares of every holding."""
    if isinstance(snapshot, Snapshot):
        return (snapshot.cash.normalize(),
                tuple(sorted((code, holding.shares) for code, holding in snapshot.holdings.items())))
    return (Decimal(snapshot['cash']).normalize(),
            tuple(sorted((code, holding['shares']) for code, holding in snapshot['holdings'].items())))


Origin = Literal['host', 'ai']


def executed_by_side(ruling_legs: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], int]:
    """Sum positive executed shares per (code, side) across main proposal ruled legs."""
    totals: dict[tuple[str, str], int] = {}
    for leg in ruling_legs:
        shares = leg['executed_shares']
        if shares > 0:
            key = (leg['code'], leg['side'])
            totals[key] = totals.get(key, 0) + shares
    return totals


def net_trades(ruling_legs: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Executable net shares per code, positive for a buy."""
    net: dict[str, int] = {}
    for (code, side), shares in executed_by_side(ruling_legs).items():
        net[code] = net.get(code, 0) + (shares if side == 'buy' else -shares)
    return {code: shares for code, shares in sorted(net.items()) if shares}


def stock_trades(net: Mapping[str, int]) -> dict[str, int]:
    """The benchmark sleeve is quasi-cash: its funding lots follow prices and do not make a different plan."""
    return {code: shares for code, shares in net.items() if code != domain.BENCHMARK}


def derive_origin(ruling_legs: Sequence[Mapping[str, Any]], reductions: Mapping[str, Mapping[str, Any]]) -> Origin:
    """Attribute a decision to 'host' only when all executable legs are sells within per-code reductions."""
    totals = executed_by_side(ruling_legs)
    if not totals:
        return 'ai'
    for (code, side), shares in totals.items():
        if side != 'sell':
            return 'ai'
        required = (reductions.get(code) or {}).get('required_shares')
        if required is None or shares > required:
            return 'ai'
    return 'host'


def _legacy_origin(ruling_legs: Sequence[Mapping[str, Any]], reductions: Mapping[str, Mapping[str, Any]]) -> Origin:
    # Pre-M2 compatibility: historical records lacking frozen origin retain per-leg checks so totals do not drift.
    executed = [leg for leg in ruling_legs if leg['executed_shares']]
    if executed and all(
        leg['side'] == 'sell' and leg['code'] in reductions
        and (reductions[leg['code']] or {}).get('required_shares') is not None
        and leg['executed_shares'] <= reductions[leg['code']]['required_shares']
        for leg in executed
    ):
        return 'host'
    return 'ai'


def recommendation_origin(ruling: Mapping[str, Any]) -> Origin:
    """Read frozen recommendation origin, falling back to legacy per-leg attribution only when absent."""
    if 'origin' in ruling:
        origin = ruling['origin']
        if origin == 'host' or origin == 'ai':
            return origin
        raise ValueError(f'资金建议裁决归因无效：{origin!r}')
    return _legacy_origin(ruling['legs'], ruling.get('reductions') or {})


LedgerStatus = Literal['no_postings', 'postings_recorded', 'unknown']


@dataclass(frozen=True)
class ExecutableLeg:
    index: int
    change: int
    code: str
    side: Side
    shares: int
    framework: str | None
    valid_until: str
    cash_delta: Decimal


def joined_executions(
    legs: Sequence[Mapping[str, Any]], changes: Sequence[Mapping[str, Any]],
) -> Iterator[tuple[Mapping[str, Any], int, str, Mapping[str, Any]]]:
    """Join each executed leg to its change, deadline and proposal in host (sell-first) order."""
    proposals = dict(enumerate(
        (change_idx, change['valid_until'], leg)
        for change_idx, change in enumerate(changes)
        for leg in change['legs']
    ))
    for leg in legs:
        if int(leg['executed_shares']):
            yield leg, *proposals[int(leg['index'])]


def executable_legs(record: Mapping[str, Any]) -> list[ExecutableLeg]:
    """Restore the frameworks and settlements needed to simulate or recheck a plan."""
    snapshot = record['snapshot']
    changes = record['proposal']['changes']
    frameworks: dict[str, str | None] = {
        code: holding['framework'] for code, holding in snapshot['holdings'].items()
    }
    first_buy_framework: dict[str, str] = {}
    for change in changes:
        for proposal_leg in change['legs']:
            code = proposal_leg['code']
            fw = proposal_leg.get('framework')
            if proposal_leg['side'] == 'buy' and code != domain.BENCHMARK and fw is not None:
                first_buy_framework.setdefault(code, fw)
    legs: list[ExecutableLeg] = []
    for ruled, change_idx, valid_until, proposal_leg in joined_executions(record['ruling']['legs'], changes):
        index, code, side = int(ruled['index']), ruled['code'], ruled['side']
        framework: str | None = None
        if side == 'buy' and code != domain.BENCHMARK:
            if frameworks.get(code) is None:
                frameworks[code] = proposal_leg.get('framework') or first_buy_framework.get(code)
            framework = frameworks[code]
        legs.append(ExecutableLeg(
            index=index,
            change=change_idx,
            code=code,
            side=side,
            shares=int(ruled['executed_shares']),
            framework=framework,
            valid_until=valid_until,
            cash_delta=Decimal(str(ruled['cash_delta'])),
        ))
    return legs


def previous_recommendation(
    conn: sqlite3.Connection,
    scope: str | None,
    snapshot: Snapshot | Mapping[str, Any],
    *,
    before_close_day: str,
    before_id: int | None = None,
    account_id: str | None = None,
) -> dict[str, Any] | None:
    """The last recommendation of the preceding close, including keep and fully rejected plans."""
    if scope is None:
        return None
    row = conn.execute(
        'SELECT id, close_day, snapshot, proposal, ruling FROM capital_recommendations '
        'WHERE account_scope=? AND (? IS NULL OR id<?) AND close_day<? '
        'ORDER BY close_day DESC, id DESC LIMIT 1',
        (scope, before_id, before_id, before_close_day),
    ).fetchone()
    if row is None:
        return None
    prior_snapshot = json.loads(row['snapshot'])
    prior_proposal, prior_ruling = json.loads(row['proposal']), json.loads(row['ruling'])
    prior_record = dict(
        id=row['id'],
        close_day=row['close_day'],
        snapshot=prior_snapshot,
        proposal=prior_proposal,
        ruling=prior_ruling,
    )
    exec_legs = tuple(executable_legs(prior_record))
    net_shares = net_trades(prior_ruling['legs'])
    resolved_account = account_id
    if resolved_account is None:
        bound = conn.execute('SELECT account_id FROM account_books WHERE is_bound=1 AND account_scope=?', (scope,)).fetchone()
        resolved_account = bound[0] if bound is not None else None
    ledger_status: LedgerStatus
    if resolved_account is None:
        ledger_status = 'unknown'
    else:
        prior_batch = prior_snapshot.get('posted_batch_id')
        current_batch = snapshot.posted_batch_id if isinstance(snapshot, Snapshot) else snapshot.get('posted_batch_id')
        if prior_batch is not None and current_batch is not None and current_batch < prior_batch:
            ledger_status = 'unknown'
        else:
            has_postings, _ = postings_since(conn, resolved_account, prior_snapshot, until_snapshot=snapshot)
            if has_postings:
                ledger_status = 'postings_recorded'
            elif prior_batch is not None and current_batch is not None:
                ledger_status = 'no_postings'
            else:
                ledger_status = 'unknown'
    return dict(
        recommendation_id=row['id'],
        close_day=row['close_day'],
        decision=prior_proposal['decision'],
        same_book=book_key(prior_snapshot) == book_key(snapshot),
        ledger_status=ledger_status,
        net_shares=net_shares,
        valid_until=max((leg.valid_until for leg in exec_legs), default=None),
        legs=exec_legs,
        record=prior_record,
    )


def plan_baseline(conn: sqlite3.Connection, scope: str, snapshot: Snapshot, found: dict[str, Any],
                  *, account_id: str | None) -> dict[str, Any]:
    """The first of the consecutive recommendations that proposed the same net shares on the same ledger.

    Comparing only with the latest one would hide changes that build up over several days of keeping.
    """
    while found['same_book'] and found['ledger_status'] == 'no_postings':
        older = previous_recommendation(conn, scope, snapshot, before_close_day=found['close_day'], account_id=account_id)
        if (older is None or not older['same_book'] or older['ledger_status'] != 'no_postings'
                or stock_trades(older['net_shares']) != stock_trades(found['net_shares'])):
            break
        found = older
    return found


def previous_change(
    conn: sqlite3.Connection,
    scope: str | None,
    snapshot: Snapshot | Mapping[str, Any],
    *,
    before_close_day: str,
    before_id: int | None = None,
    account_id: str | None = None,
) -> dict[str, Any] | None:
    """Public summary of the immediately preceding executable change on the same frozen book."""
    found = previous_recommendation(
        conn, scope, snapshot, before_close_day=before_close_day, before_id=before_id, account_id=account_id,
    )
    if found is None or not found['same_book'] or not found['legs']:
        return None
    return {k: v for k, v in found.items() if k not in ('record', 'legs')}


# The newest recommendation of any decision wins its close day, so a later keep stops an earlier change.
LATEST_PER_CLOSE_DAY = (
    "NOT EXISTS (SELECT 1 FROM capital_recommendations newer "
    "WHERE newer.account_scope=r.account_scope "
    "AND newer.close_day=r.close_day "
    "AND newer.id>r.id)"
)


class Proposal[T: RequestedLeg = ProposedLeg](Fields):
    decision: Literal['keep', 'change']
    holdings: dict[Code, HoldingDecision]
    changes: list[Change[T]]
    review_responses: dict[str, Text] = Field(
        default_factory=dict, description='逐项复查结论（维持、减仓或退出）及依据，与交易腿一致')
    keep_reason: Text | None = Field(default=None, description=(
        f'维持时须填写，限 {KEEP_REASON_CHARS} 字以内：先讲为何不买、最值得等的一家及阻碍和下一步（无对象略）'))
    alternatives: list[Alternative[T]] = Field(default_factory=list, max_length=MAX_ALTERNATIVES)


class ProposalError(ValueError):
    """A decision author can correct this field and resubmit."""


def validate_legs(legs: Collection[ProposedLeg], *, held: Collection[str], candidate_codes: Collection[str],
                  ready_codes: Collection[str], addable_codes: Collection[str],
                  frameworks: Mapping[str, str | None] | None = None,
                  path_prefix: str = 'legs') -> None:
    """Validate candidate membership, readiness, held-position adds and opening frameworks for each leg."""
    allowed = set(held) | set(candidate_codes)
    for j, leg in enumerate(legs):
        code_path = f'{path_prefix}[{j}].code'
        if leg.code not in allowed:
            raise ProposalError(f'{code_path} 须为本次材料中的候选或持仓代码')
        if leg.side == 'buy' and leg.code in held and leg.code != domain.BENCHMARK and leg.code not in addable_codes:
            raise ProposalError(f'{code_path} {leg.code} 收盘价高于有效盲研卡买入门槛或卡片未生效，不可加仓')
        if leg.framework is not None and leg.framework not in domain.FRAMEWORK_ALIASES:
            raise ProposalError(f'{path_prefix}[{j}].framework 须为有效框架（A/B/C/D/E/F 或全称）')
        if leg.side == 'buy' and leg.code not in held:
            path = f'{path_prefix}[{j}].framework'
            if frameworks is not None:
                expected = frameworks.get(leg.code)
                if expected is None:
                    raise ProposalError(f'{code_path} {leg.code} 的行业未确认，材料 opening 未给出框架，暂不新开仓')
                if domain.FRAMEWORK_ALIASES.get(leg.framework or '') != expected:
                    raise ProposalError(f'{path} 须为 {expected}，即材料中该候选 opening 按行业给出的框架')
            elif leg.framework is None:
                raise ProposalError(f'{path} 是新开仓必填字段')
            if leg.code not in ready_codes:
                raise ProposalError(f'{code_path} {leg.code} 尚未就绪（非 ready=true），不可开仓')


def validate_proposal(proposal: dict, snapshot: Snapshot, candidate_codes: Collection[str],
                      *, frameworks: Mapping[str, str | None] | None = None) -> Proposal:
    """Validate the selected holdings and legs against the frozen material and opening frameworks."""
    parsed = Proposal.model_validate(proposal)
    held = snapshot.holdings.keys()
    if parsed.holdings.keys() != held:
        raise ProposalError(f'proposal.holdings 缺少 {sorted(held - parsed.holdings.keys())}，'
                            f'多出 {sorted(parsed.holdings.keys() - held)}')
    expected = set(snapshot.review_ids)
    received = parsed.review_responses.keys()
    if received != expected:
        raise ProposalError(f'proposal.review_responses 缺少 {sorted(expected - received)}，'
                            f'多出 {sorted(received - expected)}')
    if (parsed.decision == 'change') != bool(parsed.changes):
        raise ProposalError('proposal.changes 在 change 时须列出改变，在 keep 时须为空列表')
    if parsed.decision == 'keep':
        if parsed.keep_reason is None:
            raise ProposalError('proposal.keep_reason 须说明维持理由')
        if len(parsed.keep_reason) > KEEP_REASON_CHARS:
            raise ProposalError(f'proposal.keep_reason 共 {len(parsed.keep_reason)} 字，须不超过 {KEEP_REASON_CHARS} 字')
    for i, change in enumerate(parsed.changes):
        if date.fromisoformat(change.valid_until) <= snapshot.as_of.date():
            raise ProposalError(f'proposal.changes[{i}].valid_until 须晚于资金决定日期，供后续交易日执行')
        validate_legs(change.legs, held=held, candidate_codes=candidate_codes, ready_codes=snapshot.ready_codes,
                      addable_codes=snapshot.addable_codes, frameworks=frameworks,
                      path_prefix=f'proposal.changes[{i}].legs')
    for i, alternative in enumerate(parsed.alternatives):
        validate_legs(alternative.legs, held=held, candidate_codes=candidate_codes, ready_codes=snapshot.ready_codes,
                      addable_codes=snapshot.addable_codes, frameworks=frameworks,
                      path_prefix=f'proposal.alternatives[{i}].legs')
    return parsed


def switch_basis(prior: Mapping[str, int], net: Mapping[str, int],
                 new_evidence: Mapping[str, str | None]) -> tuple[list[str], list[str]]:
    """Match newly cited evidence IDs to changed stock quantities; None covers the portfolio."""
    changed = sorted(code for code in net.keys() | prior.keys() if net.get(code) != prior.get(code))
    relevant = [key for key, code in new_evidence.items() if code is None or code in changed]
    return changed, relevant


def evidence_requirements(snapshot: Snapshot, ruling: dict) -> list[dict[str, Any]]:
    """Which citations a plan with these legs must carry, and which evidence IDs would satisfy each."""
    available = snapshot.citable_evidence or ()
    net = stock_trades(net_trades(ruling['legs']))
    previous = snapshot.previous_decision if snapshot.previous_decision and snapshot.previous_decision.same_ledger else None
    prior = stock_trades(previous.net_shares) if previous else {}
    standing = previous is not None and previous.evidence_checked and net == prior
    required = []
    if ruling.get('comparison', {}).get('proposed', {}).get('tradeoff') == '代价超过误差' and net and not standing:
        subjects = sorted({code for code, shares in net.items() if shares < 0} or net.keys())
        required.append(dict(reason='cost_exceeds_error', codes=subjects, new_only=False,
                             satisfied_by=[item.id for item in available if item.code is None or item.code in subjects]))
    if previous:
        changed, relevant = switch_basis(prior, net, {item.id: item.code for item in available if item.is_new})
        if changed:
            required.append(dict(reason='plan_changed_same_ledger', codes=changed, new_only=True, satisfied_by=relevant))
    return required


def _validate_decision_evidence(snapshot: Snapshot, proposal: Proposal, ruling: dict) -> None:
    if proposal.decision == 'keep':
        return
    available = {item.id for item in snapshot.citable_evidence or ()}
    cited = set()
    for i, change in enumerate(proposal.changes):
        if missing := set(change.evidence_ids) - available:
            raise ProposalError(f'proposal.changes[{i}].evidence_ids 中 {sorted(missing)} 不在 snapshot.citable_evidence 内')
        cited.update(change.evidence_ids)

    problems = []
    for need in evidence_requirements(snapshot, ruling):
        if cited.isdisjoint(need['satisfied_by']):
            problems.append(f"代价超过误差，须引用所卖标的 {need['codes']} 或组合级依据"
                            if need['reason'] == 'cost_exceeds_error' else
                            f"账本未变，换案须引用净股数变化标的 {need['codes']} 或组合级的新依据（is_new=true）")
    if problems:
        raise ProposalError('proposal.changes[].evidence_ids ' + '；'.join(problems))


def _actions_from_net(snapshot: Snapshot, net: Mapping[str, int]) -> dict[str, str]:
    return {
        code: ('keep' if delta == 0 else 'add' if delta > 0 else
               'exit' if -delta >= holding.shares else 'reduce')
        for code, holding in snapshot.holdings.items()
        for delta in (net.get(code, 0),)
    }


def _resolved(snapshot: Snapshot, proposal: dict, ruling: dict) -> dict:
    requested_net: dict[str, int] = {}
    for change in proposal['changes']:
        for leg in change['legs']:
            code = leg['code']
            if code in snapshot.holdings:
                requested_net[code] = requested_net.get(code, 0) + (
                    leg['shares'] if leg['side'] == 'buy' else -leg['shares']
                )
    proposed = _actions_from_net(snapshot, requested_net)
    executable = _actions_from_net(snapshot, net_trades(ruling['legs']))
    return proposal | {'holdings': {
        code: holding | dict(proposed_action=proposed[code], action=executable[code])
        for code, holding in proposal['holdings'].items()}}


def _record(row: sqlite3.Row) -> dict:
    return dict(row) | {field: json.loads(row[field]) for field in ('snapshot', 'proposal', 'ruling')}


def get(conn: sqlite3.Connection, recommendation_id: int) -> dict | None:
    row = conn.execute('SELECT * FROM capital_recommendations WHERE id=?', (recommendation_id,)).fetchone()
    return _record(row) if row is not None else None


def validate_candidate_evidence(
    raw: Any,
    *,
    holdings: Any,
    candidate_closes: Any,
    ready_codes: Any,
    ruling_legs: Any,
) -> list[CandidateEvidence]:
    """Validate structured candidate evidence against the frozen holdings, closes, readiness, and ruling legs."""
    if not isinstance(raw, list | tuple):
        raise ValueError('candidate_evidence 须为列表')
    if not isinstance(holdings, Mapping) or not isinstance(candidate_closes, Mapping):
        raise ValueError('快照持仓或候选收盘价无效')
    if not isinstance(ready_codes, list | tuple) or not all(isinstance(c, str) for c in ready_codes):
        raise ValueError('ready_codes 须为字符串列表')
    if not isinstance(ruling_legs, list | tuple):
        raise ValueError('ruling.legs 须为列表')

    items: list[CandidateEvidence] = []
    by_code: dict[str, CandidateEvidence] = {}
    for entry in raw:
        item = entry if isinstance(entry, CandidateEvidence) else CandidateEvidence.model_validate(entry)
        if item.code in by_code:
            raise ValueError(f'candidate_evidence 包含重复代码 {item.code}')
        if item.code in holdings:
            raise ValueError(f'candidate_evidence 不得包含已持仓代码 {item.code}')
        close = valuation.finite_number(candidate_closes.get(item.code))
        if close is None or close <= 0:
            raise ValueError(f'candidate_evidence {item.code} 缺少有效快照收盘价')
        if item.ready:
            if any(action not in ('等价格', '现在分批') for action in item.stance_actions):
                raise ValueError(f'ready=true 候选 {item.code} 立场不支持开仓')
            if any(not stance.within_distance(close, limit, Decimal(0)) for limit in item.thresholds):
                raise ValueError(f'ready=true 候选 {item.code} 收盘价高于冻结门槛')
        items.append(item)
        by_code[item.code] = item

    ready_from_evidence = {item.code for item in items if item.ready}
    if ready_from_evidence != set(ready_codes):
        raise ValueError('candidate_evidence 就绪集合与 snapshot.ready_codes 不一致')

    for leg in ruling_legs:
        if not isinstance(leg, Mapping):
            raise ValueError('ruling.legs 元素须为对象')
        code = leg.get('code')
        executed = leg.get('executed_shares')
        if (leg.get('side') == 'buy' and type(executed) is int and executed > 0
                and code not in holdings and code != domain.BENCHMARK):
            ev = by_code.get(code) if isinstance(code, str) else None
            if ev is None or not ev.ready:
                raise ValueError(f'主裁决可执行新开仓买入 {code} 未对应就绪候选证据')
            if ev.trial in ('policy_halted', 'framework_unconfirmed'):
                raise ValueError(f'主裁决可执行新开仓买入 {code} 与候选试算状态 {ev.trial} 矛盾')
    return items


def save(conn: sqlite3.Connection, *, request_id: str, created_by: int,
         snapshot: Snapshot, proposal: dict, ruling: dict, candidate_codes: Collection[str],
         close_day: str, ledger_version: int | None = None,
         parsed: Proposal | None = None) -> dict:
    """Freeze the requested and executable directions and economic origin after adjudication."""
    if 'origin' in ruling:
        raise ValueError('ruling.origin 由宿主派生，不得外部传入')
    optional = ('posted_batch_id', 'candidate_evidence', 'review_items', 'citable_evidence', 'previous_decision')
    exclude = {key for key in optional if getattr(snapshot, key) is None}
    frozen = SNAPSHOT.dump_python(snapshot, mode='json', exclude=exclude)
    with nullcontext() if conn.in_transaction else db.transaction(conn):
        row = conn.execute('SELECT * FROM capital_recommendations WHERE request_id=?', (request_id,)).fetchone()
        if row is None:
            if parsed is None:
                parsed = validate_proposal(proposal, snapshot, candidate_codes)
            if gate.canonical(parsed.model_dump(exclude_unset=True)) != gate.canonical(proposal):
                raise ValueError('入账内容须与已校验提案一致')
            requested = [leg for change in parsed.changes for leg in change.legs]
            ruled = sorted(ruling['legs'], key=lambda leg: leg['index'])
            if [(i, leg.code, leg.side, leg.shares) for i, leg in enumerate(requested)] != [
                    (leg['index'], leg['code'], leg['side'], leg['requested_shares']) for leg in ruled]:
                raise ValueError('裁决腿与已校验提案不一致')
            _validate_decision_evidence(snapshot, parsed, ruling)
            if snapshot.candidate_evidence is not None:
                validate_candidate_evidence(
                    frozen['candidate_evidence'],
                    holdings=frozen['holdings'],
                    candidate_closes=frozen['candidate_closes'],
                    ready_codes=frozen['ready_codes'],
                    ruling_legs=ruling['legs'],
                )
            include_origin = parsed.decision == 'change'
        else:
            stored_ruling = json.loads(row['ruling'])
            include_origin = ('origin' in stored_ruling) and proposal.get('decision') == 'change'
        frozen_ruling = (
            ruling | {'origin': derive_origin(ruling['legs'], ruling.get('reductions') or {})}
            if include_origin else ruling
        )
        resolved = _resolved(snapshot, proposal, frozen_ruling)
        documents = gate.canonical(frozen), gate.canonical(resolved), gate.canonical(frozen_ruling)
        if row is None:
            row = conn.execute("""INSERT INTO capital_recommendations
                (request_id, close_day, ledger_version, created_at, created_by, snapshot, proposal, ruling)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                (request_id, close_day, ledger_version, db.now(), created_by, *documents)).fetchone()
        elif ((row['snapshot'], row['proposal'], row['ruling']) != documents
              or row['close_day'] != close_day
              or row['ledger_version'] != ledger_version):
            raise ValueError('request_id 已用于不同内容的资金变动建议')
        return _record(row)
