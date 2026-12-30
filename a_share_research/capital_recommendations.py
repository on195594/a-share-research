"""Pre-trade capital recommendations and their frozen host inputs and ruling."""
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
import json
import re
import sqlite3
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator, model_validator

from a_share_research import db, gate, research_queries, stance, valuation
from a_share_research.core import boards
from a_share_research.core.trading_costs import Side
from a_share_research.account.reconciliation import Code
from a_share_research.account.positions import PositiveId as Quantity
from a_share_research.policy import domain
from a_share_research.policy.portfolio_scenario import Holding

MAX_ALTERNATIVES = 4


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


Text = Annotated[str, Field(pattern=r'\S')]
ConfirmationStatus = Literal['单卡待二检', '缺独立二检', '首卡未覆盖重大披露', '已独立二检']
StanceAction = Literal['现在分批', '等价格', '回避', '等证据']
CandidateTrial = Literal['not_ready', 'policy_halted', 'framework_unconfirmed', 'executable', 'blocked', 'not_evaluated']
FiniteThreshold = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Fields(BaseModel, strict=True, extra='forbid'):
    pass


class CandidateEvidence(Fields):
    """What decisions froze while two agreeing cards were still required to open a position; only read back."""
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


@dataclass(frozen=True)
class OrderCalendar:
    source: str
    fetched_at: str
    ex_date: date | None
    announced: date | None

    def crosses(self, expiry: date) -> bool:
        return self.ex_date is not None and expiry >= self.ex_date


OrderCalendars = dict[str, OrderCalendar | None]
ORDER_CALENDARS = TypeAdapter(OrderCalendars)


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
    posted_batch_id: int | None = None
    review_items: tuple[ReviewItem, ...] | None = None
    order_calendars: Annotated[OrderCalendars, Field(exclude_if=lambda v: not v)] = field(default_factory=dict)

    @property
    def review_ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.review_items or ())


SNAPSHOT = TypeAdapter(Snapshot)


class HoldingDecision(Fields):
    reason: Text


class RequestedLeg(Fields):
    side: Side
    code: Code
    shares: Quantity


class Order(Fields):
    """Prices the owner can place. Records frozen before prices existed have none."""
    limit_price: FiniteThreshold
    worst_price: FiniteThreshold | None = None  # A sale without one goes ahead at any price.
    review_price: FiniteThreshold | None = None  # Buys only: at or below it, look for news first.
    basis: Text


class PricedLeg(RequestedLeg):
    order: Order


class ProposedLeg(RequestedLeg):
    framework: Text | None = None
    order: Order | None = None


class Change[T: RequestedLeg](Fields):
    legs: list[T] = Field(min_length=1)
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


class Alternative[T: RequestedLeg](Fields):
    legs: list[T] = Field(min_length=1)
    # The host recomputes the amounts of an alternative.
    verdict: Text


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


def _posted_watermark(snapshot: Mapping[str, Any]) -> tuple[int | None, datetime | None]:
    batch = snapshot.get('posted_batch_id')
    return batch, research_queries.aware_shanghai(snapshot['as_of']) if batch is None else None


def postings_since(
    conn: sqlite3.Connection,
    account_id: str | None,
    snapshot: Mapping[str, Any],
    *,
    until_snapshot: Mapping[str, Any] | None = None,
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


def book_key(snapshot: Mapping[str, Any]) -> tuple:
    """The frozen book a recommendation was made for: book cash and the shares of every holding."""
    return (Decimal(snapshot['cash']).normalize(),
            tuple(sorted((code, holding['shares']) for code, holding in snapshot['holdings'].items())))


Origin = Literal['host', 'ai']
# Who a result is credited to. A correction is the owner's, whatever its frozen ruling derived.
Credit = Literal['host', 'ai', 'owner']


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
    second_stop_ratio: str | None  # None on sells, the benchmark and rulings saved before the ratio was frozen.
    valid_until: str
    cash_delta: Decimal
    order: Mapping[str, Any] | None = None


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
            second_stop_ratio=None if (ratio := ruled.get('second_stop_ratio')) is None else str(ratio),
            valid_until=valid_until,
            cash_delta=Decimal(str(ruled['cash_delta'])),
            order=proposal_leg.get('order'),
        ))
    return legs


def previous_change(
    conn: sqlite3.Connection,
    scope: str | None,
    snapshot: Mapping[str, Any],
    *,
    before_close_day: str,
    before_id: int | None = None,
    account_id: str | None = None,
) -> dict[str, Any] | None:
    """Public summary of the immediately preceding executable change on the same frozen book."""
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
    exec_legs = tuple(executable_legs(dict(snapshot=prior_snapshot, proposal=prior_proposal, ruling=prior_ruling)))
    if not exec_legs or book_key(prior_snapshot) != book_key(snapshot):
        return None
    resolved_account = account_id
    if resolved_account is None:
        bound = conn.execute('SELECT account_id FROM account_books WHERE is_bound=1 AND account_scope=?', (scope,)).fetchone()
        resolved_account = bound[0] if bound is not None else None
    ledger_status: LedgerStatus
    if resolved_account is None:
        ledger_status = 'unknown'
    else:
        prior_batch = prior_snapshot.get('posted_batch_id')
        current_batch = snapshot.get('posted_batch_id')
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
        same_book=True,
        ledger_status=ledger_status,
        net_shares=net_trades(prior_ruling['legs']),
        valid_until=max(leg.valid_until for leg in exec_legs),
    )


# The newest recommendation of any decision wins its close day, so a later keep stops an earlier change.
LATEST_PER_CLOSE_DAY = (
    "NOT EXISTS (SELECT 1 FROM capital_recommendations newer "
    "WHERE newer.account_scope=r.account_scope "
    "AND newer.close_day=r.close_day "
    "AND newer.id>r.id)"
)
# Scoring also keeps what the owner corrected: only a rerun on a newer ledger ends an earlier decision's result.
SCORED_PER_CLOSE_DAY = (
    "NOT EXISTS (SELECT 1 FROM capital_recommendations newer "
    "WHERE newer.account_scope=r.account_scope "
    "AND newer.close_day=r.close_day "
    "AND newer.id>r.id "
    "AND newer.id NOT IN (SELECT recommendation_id FROM capital_corrections))"
)


def record_correction(conn: sqlite3.Connection, recommendation_id: int, corrects_id: int, reason: str, *,
                      created_by: int) -> None:
    """Link a replacement to the decision it corrects, inside the caller's write transaction."""
    pair = conn.execute('SELECT account_scope, close_day FROM capital_recommendations WHERE id IN (?,?)',
                        (recommendation_id, corrects_id)).fetchall()
    if len(pair) != 2 or tuple(pair[0]) != tuple(pair[1]):
        raise ValueError('更正须对应同一资金范围、同一收盘日的两份决定')
    conn.execute('INSERT INTO capital_corrections(recommendation_id,corrects_id,reason,created_by,created_at) '
                 'VALUES (?,?,?,?,?)', (recommendation_id, corrects_id, reason, created_by, db.now()))


# Trades that followed the advice are read from the ledger, never declared.
ResponseChoice = Literal['waiting', 'disagreed', 'missed', 'other']
RESPONSE_LABELS: dict[str, str] = {
    'waiting': '等价格',
    'disagreed': '不同意',
    'missed': '没来得及',
    'other': '其他',
}
MAX_RESPONSE_NOTE = 300


def _response_row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(
        id=row['id'],
        recommendation_id=row['recommendation_id'],
        code=row['code'],
        response=row['response'],
        label=RESPONSE_LABELS[row['response']],
        note=row['note'],
        created_at=row['created_at'],
    )


def response_history(conn: sqlite3.Connection, recommendation_id: int) -> dict[str | None, list[dict]]:
    """Newest first within each security. NULL belongs only to the old plan-wide history."""
    groups: dict[str | None, list[dict]] = {}
    for row in conn.execute(
        'SELECT id, recommendation_id, code, response, note, created_at FROM capital_responses '
        'WHERE recommendation_id=? ORDER BY code, id DESC', (recommendation_id,),
    ):
        groups.setdefault(row['code'], []).append(_response_row(row))
    return groups


def latest_responses(conn: sqlite3.Connection, recommendation_id: int) -> dict[str, Any]:
    groups = response_history(conn, recommendation_id)
    legacy = groups.pop(None, [])
    return dict(owner_response=legacy[0] if legacy else None,
                owner_responses={code: items[0] for code, items in groups.items()})


def _response_code(conn: sqlite3.Connection, scope: str | None, recommendation_id: int, code: str | None) -> str:
    row = conn.execute("""
        SELECT r.account_scope, r.proposal ->> '$.decision' AS decision, r.ruling -> '$.legs' AS legs,
               (SELECT max(id) FROM capital_recommendations newer
                WHERE newer.account_scope=r.account_scope AND newer.close_day=r.close_day AND newer.id>r.id) AS newer_id,
               by.recommendation_id AS corrected_by
        FROM capital_recommendations r
        LEFT JOIN capital_corrections by ON by.corrects_id=r.id
        WHERE r.id=?
    """, (recommendation_id,)).fetchone()
    if row is None or scope is None or row['account_scope'] != scope:
        raise research_queries.RequestError('没有找到这份资金建议', 404)
    if row['decision'] != 'change':
        raise research_queries.RequestError('维持现状的建议无需登记调仓处理', 409)
    if row['corrected_by'] is not None:
        raise research_queries.RequestError(f"这份建议已被 #{row['corrected_by']} 更正，请对更正后的建议登记", 409)
    if row['newer_id'] is not None:
        raise research_queries.RequestError(f"这份建议已被同日更新的 #{row['newer_id']} 取代，请对最新建议登记", 409)
    legs = json.loads(row['legs'])
    if code is None:
        if len(legs) != 1:
            raise research_queries.RequestError('请指定这份建议中要登记的证券代码', 422)
        code = legs[0]['code']
    if not any(leg['code'] == code and leg['executed_shares'] for leg in legs):
        raise research_queries.RequestError('该证券不在这份建议的获准调仓清单中', 422)
    return code


def record_response(conn: sqlite3.Connection, scope: str | None, recommendation_id: int,
                    response: str, note: str | None = None, *, code: str | None = None, created_by: int) -> dict[str, Any]:
    """Append an owner response inside the caller's authorized write transaction; exact repeats return the latest row."""
    if response not in RESPONSE_LABELS:
        raise research_queries.RequestError(f'处理结果无效：{response}', 422)
    clean_note = (note or '').strip() or None
    if clean_note is not None and len(clean_note) > MAX_RESPONSE_NOTE:
        raise research_queries.RequestError(f'备注不能超过 {MAX_RESPONSE_NOTE} 字', 422)
    if response == 'other' and not clean_note:
        raise research_queries.RequestError('选择「其他」时请写明具体原因', 422)
    code = _response_code(conn, scope, recommendation_id, code)
    current = latest_responses(conn, recommendation_id)['owner_responses'].get(code)
    if current is not None and current['response'] == response and current['note'] == clean_note:
        return current
    row = conn.execute(
        'INSERT INTO capital_responses(recommendation_id, code, response, note, created_by, created_at) '
        'VALUES (?, ?, ?, ?, ?, ?) RETURNING id, recommendation_id, code, response, note, created_at',
        (recommendation_id, code, response, clean_note, created_by, db.now()),
    ).fetchone()
    return _response_row(row)


class Proposal[T: RequestedLeg = ProposedLeg, A: RequestedLeg = ProposedLeg](Fields):
    decision: Literal['keep', 'change']
    holdings: dict[Code, HoldingDecision]
    changes: list[Change[T]]
    review_responses: dict[str, Text] = Field(default_factory=dict)
    keep_reason: Text | None = None
    alternatives: list[Alternative[A]] = Field(default_factory=list, max_length=MAX_ALTERNATIVES)


class ProposalError(ValueError):
    """A decision author can correct this field and resubmit."""


def _one_leg_per_code(legs: Iterable[ProposedLeg], path: str) -> None:
    """An order's prices belong to its security, so the worst-price ruling needs them to be unique in a plan."""
    if repeated := sorted(code for code, count in Counter(leg.code for leg in legs).items() if count > 1):
        raise ProposalError(f'{path} 同一证券只能有一条交易腿，请合并 {repeated}')


def validate_legs(legs: Collection[ProposedLeg], *, held: Collection[str], candidate_codes: Collection[str],
                  frameworks: Mapping[str, str | None] | None = None,
                  path_prefix: str = 'legs') -> None:
    """Check that each leg names a researched or held company and opens under the framework of its industry."""
    allowed = set(held) | set(candidate_codes)
    _one_leg_per_code(legs, path_prefix)
    for j, leg in enumerate(legs):
        code_path = f'{path_prefix}[{j}].code'
        if leg.code not in allowed:
            raise ProposalError(f'{code_path} 须为本次材料中的候选或持仓代码')
        if leg.framework is not None and leg.framework not in domain.FRAMEWORK_ALIASES:
            raise ProposalError(f'{path_prefix}[{j}].framework 须为有效框架（A/B/C/D/E/F 或全称）')
        if leg.side == 'buy' and leg.code not in held and leg.code != domain.BENCHMARK:
            path = f'{path_prefix}[{j}].framework'
            if frameworks is not None:
                expected = frameworks.get(leg.code)
                if expected is None:
                    raise ProposalError(f'{code_path} {leg.code} 的行业未确认，材料未给出框架，暂不新开仓')
                if domain.FRAMEWORK_ALIASES.get(leg.framework or '') != expected:
                    raise ProposalError(f'{path} 须为 {expected}，即材料中该公司按行业给出的框架')
            elif leg.framework is None:
                raise ProposalError(f'{path} 是新开仓必填字段')


def _validate_order(leg: ProposedLeg, order: Order, close: Decimal, path: str) -> None:
    """An order must be placeable next session, and its prices must be in the order the owner meets them."""
    low, high = boards.daily_limits(leg.code, close)
    prices = {name: Decimal(str(value)) for name in ('limit_price', 'worst_price', 'review_price')
              if (value := getattr(order, name)) is not None}
    for name, price in prices.items():
        if price % boards.tick(leg.code):
            raise ProposalError(f'{path}.{name} 须为 {boards.tick(leg.code)} 元的整数倍')
        if not low <= price <= high:
            raise ProposalError(f'{path}.{name} 须在次日涨跌停价 {low}–{high} 元内')
    limit, worst, review = prices['limit_price'], prices.get('worst_price'), prices.get('review_price')
    if leg.side == 'buy':
        if worst is None or review is None or not review < limit <= worst:
            raise ProposalError(f'{path} 买入须给全三个价格，且 review_price < limit_price ≤ worst_price')
    elif review is not None or (worst is not None and worst > limit):
        raise ProposalError(f'{path} 卖出不填 review_price，worst_price 不得高于 limit_price')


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
    _one_leg_per_code((leg for change in parsed.changes for leg in change.legs), 'proposal.changes')
    for i, change in enumerate(parsed.changes):
        expiry = date.fromisoformat(change.valid_until)
        if expiry <= snapshot.as_of.date():
            raise ProposalError(f'proposal.changes[{i}].valid_until 须晚于资金决定日期，供后续交易日执行')
        validate_legs(change.legs, held=held, candidate_codes=candidate_codes, frameworks=frameworks,
                      path_prefix=f'proposal.changes[{i}].legs')
        for j, leg in enumerate(change.legs):
            if leg.order is not None:
                close = snapshot.holdings[leg.code].close if leg.code in held else snapshot.candidate_closes[leg.code]
                _validate_order(leg, leg.order, close, f'proposal.changes[{i}].legs[{j}].order')
                calendar = snapshot.order_calendars.get(leg.code)
                if calendar is None:
                    raise ProposalError(f'{leg.code} 未能核实除权除息日，不能确定挂单有效期')
                if calendar.crosses(expiry):
                    raise ProposalError(f'proposal.changes[{i}].valid_until 须早于 {leg.code} 除权除息日 {calendar.ex_date}')
    for i, alternative in enumerate(parsed.alternatives):
        validate_legs(alternative.legs, held=held, candidate_codes=candidate_codes, frameworks=frameworks,
                      path_prefix=f'proposal.alternatives[{i}].legs')
    return parsed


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
    optional = ('posted_batch_id', 'review_items')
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
