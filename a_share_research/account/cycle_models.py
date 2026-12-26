"""Immutable-history value contracts for a holding cycle and its evidence-backed revisions."""
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StrictBool, StrictInt, model_validator

from a_share_research.account.positions import PositiveId, Text
from a_share_research.account.reconciliation import Code, Money, Value


def _review_due(value: str) -> str:
    if len(value) == 10:
        return date.fromisoformat(value).isoformat()
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError('预警复核时间须有时区')
    return parsed.isoformat()


ReviewDue = Annotated[str, AfterValidator(_review_due)]
Version = Annotated[StrictInt, Field(ge=0)]
Cadence = Literal['quarterly', 'semiannual', 'annual', 'event', 'unspecified']
L3Status = Literal['pending', 'not_triggered', 'watch', 'triggered']
# A thesis condition under observation or already met: the holding may be kept or sold, not added to.
ADDS_PAUSED_BY: tuple[L3Status, ...] = ('watch', 'triggered')
TierStatus = Literal['pending', 'completed']
AlertLevel = Literal['yellow', 'red']
AlertCategory = Literal['holding_deterioration', 'entry_valuation', 'unverified']


class Thesis(Value):
    id: PositiveId
    holding_id: PositiveId | None = None
    version: PositiveId
    l1: Text
    l2: Text
    rewrite_reason: Text
    status: Literal['active', 'superseded']
    created_at: datetime


class L3Condition(Value):
    id: PositiveId
    holding_id: PositiveId | None = None
    condition_text: Text
    origin_type: Literal['original', 'recovered', 'new_monitoring'] = 'original'
    status: L3Status = 'pending'
    evidence: str | None = None
    as_of: date | None = None
    next_review_date: date | None = None
    temporary_exit_rule: str | None = None
    created_at: datetime
    updated_at: datetime
    thesis_version_id: PositiveId | None = None
    is_active: StrictBool | Literal[0, 1] = True
    retired_at: datetime | None = None
    retired_reason: str | None = None
    condition_scope: Literal['aggregate', 'core_driver', 'non_core', 'governance', 'legacy_unclassified'] = 'legacy_unclassified'
    action_level: Literal['review', 'reduce', 'exit', 'legacy_unclassified'] = 'legacy_unclassified'
    materiality_basis: str | None = None
    evidence_cadence: Cadence = 'unspecified'


class CycleAlert(Value):
    id: PositiveId
    holding_id: PositiveId | None = None
    code: Code
    level: AlertLevel
    category: AlertCategory
    reason_code: Text
    reason: Text
    status: Literal['active', 'pending', 'resolved'] = 'active'
    evidence: str | None = None
    opened_at: datetime
    review_due: ReviewDue | None = None
    resolved_at: datetime | None = None
    resolution_evidence: str | None = None
    updated_at: datetime


class TierState(Value):
    holding_id: PositiveId | None = None
    tier1_status: Literal['pending', 'completed', 'exempted'] = 'pending'
    tier2_status: TierStatus = 'pending'
    tier3_status: TierStatus = 'pending'
    exit_path: str | None = None
    exit_target_pct: Money | None = None
    exemption_framework: str | None = None
    exemption_declared_at: datetime | None = None
    peg_method: str | None = None
    updated_at: datetime | None = None


class CyclePolicyBaseline(Value):
    policy_identity: Text
    framework: Text
    framework_confident: StrictBool
    stop_loss_pct: tuple[Decimal, Decimal]
    main_entry_ratio: Decimal
    seed_reference_cost: Annotated[Money, Field(gt=0)] | None = None
    seed_stop_loss: tuple[Money, Money] | None = None
    seed_initial_shares: PositiveId | None = None
    seed_main_entry_basis: Money | None = None
    seed_additions_since_main: Money = Decimal('0')
    dividend_checked_through: date | None = None

    @model_validator(mode='after')
    def policy_parameters(self):
        first, second = self.stop_loss_pct
        if not 0 < second <= first <= 1 or self.main_entry_ratio <= 0:
            raise ValueError('止损系数须满足 0 < 第二档 <= 第一档 <= 1，主仓加仓比例须为正')
        if self.seed_stop_loss is not None:
            first, second = self.seed_stop_loss
            if self.seed_reference_cost is None or not 0 < second <= first:
                raise ValueError('期初止损须有参考成本，且 0 < 第二档 <= 第一档')
        if (self.seed_main_entry_basis is None) != (self.seed_initial_shares is None):
            raise ValueError('期初主仓金额与初始股数须同时提供')
        return self


class CycleAnalysisState(Value):
    policy_baseline: CyclePolicyBaseline | None = None
    theses: list[Thesis] = Field(default_factory=list)
    active_thesis_version: StrictInt | None = None
    l3_conditions: list[L3Condition] = Field(default_factory=list)
    alerts: list[CycleAlert] = Field(default_factory=list)
    tier: TierState = Field(default_factory=TierState)

    @property
    def adds_paused(self) -> bool:
        return any(c.is_active and c.status in ADDS_PAUSED_BY for c in self.l3_conditions)


class CycleBaselineInitRequest(Value):
    expected_account_version: Version
    expected_version: Version | None = None
    evidence_hashes: list[Text] = Field(min_length=1)
    framework: Text
    framework_confident: StrictBool


class L3Update(Value):
    kind: Literal['l3']
    id: PositiveId
    status: L3Status
    as_of: date
    evidence: Text
    next_review_date: date | None = None
    evidence_cadence: Cadence | None = None


class AlertUpdate(Value):
    kind: Literal['alert']
    id: PositiveId
    status: Literal['pending', 'resolved']
    evidence: Text


class TierUpdate(Value):
    kind: Literal['tier']
    tier: Literal['tier1', 'tier2', 'tier3']
    status: TierStatus
    # Entry-time exemptions and exit-path configuration are not ordinary status changes.


class Condition(Value):
    condition: Text
    scope: Literal['aggregate', 'core_driver', 'non_core', 'governance']
    action: Literal['review', 'reduce', 'exit']
    materiality_basis: Text
    temporary_exit_rule: Text
    evidence_cadence: Cadence = 'unspecified'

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
    level: AlertLevel
    category: AlertCategory
    reason_code: Text
    reason: Text
    evidence: Text
    review_due: ReviewDue | None = None


Change = Annotated[L3Update | AlertUpdate | TierUpdate | ThesisRewrite | AlertOpen, Field(discriminator='kind')]


class CycleAnalysisUpdateRequest(Value):
    expected_version: Version
    evidence_hashes: list[Text] = Field(min_length=1)
    reason: Text
    changes: list[Change] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_targets(self):
        targets = [(c.kind, c.tier if isinstance(c, TierUpdate) else
                    c.reason_code if isinstance(c, AlertOpen) else
                    0 if isinstance(c, ThesisRewrite) else c.id) for c in self.changes]
        if {'thesis', 'l3'} <= {kind for kind, _ in targets}:
            raise ValueError('论点重写与 L3 状态更新须分批提交')
        if len(targets) != len(set(targets)):
            raise ValueError('同一批次不能重复更新同一状态')
        return self
