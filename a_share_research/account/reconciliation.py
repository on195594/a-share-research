"""Pure account quantity/cash reconciliation; tolerance is supplied by the caller."""
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, ValidationInfo, field_validator, model_validator

from a_share_research.core import trading_costs


def money(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError('金额须为有限数字')
    try:
        result = Decimal(str(value))
    except Exception:
        raise ValueError('金额须为有限数字') from None
    if not result.is_finite():
        raise ValueError('金额须为有限数字')
    return result


Money = Annotated[Decimal, BeforeValidator(money)]
Code = Annotated[str, Field(pattern=r'^[0-9]{6}$')]
Quantity = Annotated[StrictInt, Field(ge=0)]


def valuation_time(value):
    """An explicit asset valuation instant; never infer a date's time or timezone."""
    if isinstance(value,str):
        if 'T' not in value and ' ' not in value:
            raise ValueError('资产估值时点须为完整日期时间并包含时区')
        value=datetime.fromisoformat(value)
    if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('资产估值时点须为完整日期时间并包含时区')
    return value.astimezone(ZoneInfo('Asia/Shanghai'))


ValuationTime = Annotated[datetime, BeforeValidator(valuation_time)]


class Value(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Opening(Value):
    positions: dict[Code, Quantity]
    cash: Annotated[Money, Field(ge=0)]


Projection = Opening


class Snapshot(Opening):
    total_assets: Annotated[Money, Field(ge=0)]
    market_values: dict[Code, Annotated[Money, Field(ge=0)]]
    portfolio_value_as_of: ValuationTime | None = Field(default=None,exclude_if=lambda value:value is None)

    @field_validator('market_values')
    @classmethod
    def complete_values(cls, values, info: ValidationInfo):
        if 'positions' in info.data:
            held = {code for code, shares in info.data['positions'].items() if shares}
            valued = {code for code, amount in values.items() if amount}
            if missing := held - valued:
                raise ValueError(f"缺 {'、'.join(sorted(missing))} 市值")
            if extra := valued - held:
                raise ValueError(f"{'、'.join(sorted(extra))} 无持仓，请核对市值")
        return values


# Statutory ceilings on one trade's charges: commission at most 3‰ with the customary 5 yuan minimum, transfer and
# exchange fees within 0.1‰, and stamp duty on sells only at the rate in force on the trade date.
COMMISSION_CAP, MINIMUM_COMMISSION, VENUE_FEES = Decimal('0.003'), Decimal(5), Decimal('0.0001')
_STAMP_NOTE = (f'股票卖出印花税按成交日法定税率：{trading_costs.STAMP_TAX_CUT:%Y-%m-%d}（上海时间）起 '
               f'{(Decimal(str(trading_costs.STAMP_TAX_RATE)) * 1000).normalize()}‰，此前 '
               f'{(trading_costs.STAMP_TAX_RATE_BEFORE_CUT * 1000).normalize()}‰；券商单列时照实填写，未单列的卖出按该税率推算并注明，买入不填')


def charge_ceiling(kind: str, amount: Decimal, occurred_at: datetime) -> Decimal:
    stamp = 0 if kind == 'buy' else trading_costs.stamp_tax_rate(occurred_at)
    return max(MINIMUM_COMMISSION, amount * COMMISSION_CAP) + amount * (VENUE_FEES + stamp) + Decimal('0.01')


class Event(Value):
    """一条账本事件，字段按 kind 组合：
    buy/sell 填 code、正 shares 与 price，佣金与过户费填 fees、卖出印花税填 tax，省略 cash（现金变动由程序按股数×价格及费税计算）；
    fees+tax 不超过成交额的法定上限（佣金≤3‰且最低5元、过户与经手费≤0.1‰、卖出印花税）；
    dividend 填 code 与税后到账 cash；adjustment 填 code 与非零 shares（送转）；
    deposit/withdrawal/fee/cash_income 只填正 cash、不带 code，fee 只记不属于某笔成交的扣款。"""

    kind: Literal['buy', 'sell', 'dividend', 'adjustment', 'deposit', 'withdrawal', 'fee', 'cash_income']
    code: Code | None = None
    occurred_at: datetime
    broker_id: str | None = None
    shares: StrictInt = 0
    price: Annotated[Money, Field(ge=0)] = Decimal(0)
    fees: Annotated[Money, Field(ge=0)] = Decimal(0)
    tax: Annotated[Money, Field(ge=0, description=_STAMP_NOTE)] = Decimal(0)
    cash: Annotated[Money, Field(ge=0)] = Decimal(0)
    report_id: Annotated[StrictInt, Field(gt=0)] | None = None
    purpose: Literal['investment', 'stop_loss', 'rebalance'] = 'investment'

    @field_validator('occurred_at', mode='before')
    @classmethod
    def time_value(cls, value):
        if not isinstance(value, (str, datetime)) or isinstance(value, str) and 'T' not in value and ' ' not in value:
            raise ValueError('事件必须提供完整成交日期时间')
        return value

    @field_validator('occurred_at')
    @classmethod
    def timezone(cls, value):
        return (value.replace(tzinfo=ZoneInfo('Asia/Shanghai')) if value.tzinfo is None else value).astimezone(ZoneInfo('Asia/Shanghai'))

    @field_validator('broker_id')
    @classmethod
    def broker(cls, value):
        if value is not None and (not value.strip() or len(value) > 128):
            raise ValueError('券商编号不能为空或超过128字符')
        return value.strip() if value else value

    @model_validator(mode='after')
    def shape(self):
        stock = self.kind in ('buy', 'sell', 'dividend', 'adjustment')
        if stock != (self.code is not None):
            raise ValueError('buy/sell/dividend/adjustment 须填 code；deposit/withdrawal/fee/cash_income 不能填 code，成交佣金与税费填在对应买卖事件的 fees/tax')
        if self.kind in ('buy', 'sell'):
            if self.shares <= 0 or self.price <= 0 or self.cash:
                raise ValueError('买卖须有正股数和价格；成交金额由程序计算，省略 cash，佣金与过户费填 fees、卖出印花税填 tax')
            if self.kind == 'buy' and self.tax:
                raise ValueError('买入不征印花税，tax 须省略；过户费等其他扣费填 fees')
            ceiling = charge_ceiling(self.kind, self.shares * self.price, self.occurred_at)
            if self.fees + self.tax > ceiling:
                raise ValueError(f'fees+tax 超过该笔成交的法定费用上限 {ceiling:.2f} 元；超出部分多为漏记的出入金、分红或利息，'
                                 '按对应现金事件单独入账，无法确定时向用户核实')
        elif self.kind == 'adjustment':
            if not self.shares or self.price or self.cash or self.fees or self.tax:
                raise ValueError('送转调整仅允许非零股数变动')
        elif self.kind == 'dividend':
            if self.shares or self.price or self.fees or self.tax or self.cash <= 0:
                raise ValueError('dividend 只填 code 与税后到账 cash；红利税已从到账金额扣除，省略 shares/price/fees/tax')
        elif self.shares or self.price or self.fees or self.tax or self.cash <= 0:
            raise ValueError(f'{self.kind} 只填正 cash，省略 shares/price/fees/tax')
        if self.kind not in ('buy', 'sell') and (self.report_id is not None or self.purpose != 'investment'):
            raise ValueError('只有成交可填写研究依据和动作类型')
        return self


def identity(event: Event, account_id: str) -> str:
    if not account_id.strip():
        raise ValueError('账户编号不能为空')
    if event.broker_id:
        parts = [account_id, 'broker', event.broker_id]
    else:
        parts = [account_id, event.occurred_at.isoformat(), event.code, event.kind, event.shares,
                 str(event.price.normalize()), str(event.cash.normalize())]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def cash_change(event: Event) -> Decimal:
    """Net ledger cash movement, also used to attribute a day's change to each security."""
    if event.kind in ('buy', 'sell'):
        sign = 1 if event.kind == 'buy' else -1
        return -(sign * event.shares * event.price + event.fees + event.tax)
    return event.cash if event.kind in ('deposit', 'dividend', 'cash_income') else -event.cash


def project(opening: Opening, events: list[Event]) -> Projection:
    positions, cash = dict(opening.positions), opening.cash
    for event in sorted(events, key=lambda item: item.occurred_at):
        if event.kind in ('buy', 'sell'):
            sign = 1 if event.kind == 'buy' else -1
            positions[event.code] = positions.get(event.code, 0) + sign * event.shares
        elif event.kind == 'adjustment':
            positions[event.code] = positions.get(event.code, 0) + event.shares
        cash += cash_change(event)
        if cash < 0 or any(n < 0 for n in positions.values()):
            raise ValueError('事件重放产生负现金或负持仓')
    return Projection(positions={k: v for k, v in positions.items() if v}, cash=cash)


def reconcile(projected: Projection, snapshot: Snapshot, tolerance: Decimal) -> list[dict]:
    tolerance = money(tolerance)
    if tolerance < 0:
        raise ValueError('容差不能为负')
    differences = []
    def compare(field, expected, actual, limit=Decimal(0)):
        if abs(expected - actual) > limit:
            differences.append(dict(field=field, expected=str(expected), actual=str(actual)))
    for code in sorted(set(projected.positions) | set(snapshot.positions)):
        compare('positions.' + code, projected.positions.get(code, 0), snapshot.positions.get(code, 0))
    compare('cash', projected.cash, snapshot.cash, tolerance)
    compare('total_assets', snapshot.cash + sum(snapshot.market_values.values()), snapshot.total_assets, tolerance)
    return differences
