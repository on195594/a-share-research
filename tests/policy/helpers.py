"""Translate recorded monitor inputs into economic cycles for deterministic tests."""
from datetime import date
from decimal import Decimal

from a_share_research.account.cycle_models import CycleAnalysisState, CyclePolicyBaseline
from a_share_research.account.positions import Cycle
from a_share_research.policy.domain import get_stop_loss_pct
from a_share_research.policy.monitor_engine import CycleFacts


def holding_facts(row, day: date):
    """Old compact stop checks recorded no lots or cost. Only their stop lines enter the check."""
    code = row['code']
    shares = row.get('shares', 1)
    cost = row.get('cost_price', row['stop_loss_15'])
    reference = row.get('reference_cost', cost)
    key = 'legacy:' + str(row.get('id', code))
    cycle = Cycle(cycle_id=key, code=code, shares=shares, name=row['name'], cost_price=cost,
                  buy_date=row.get('buy_date', day))
    baseline = CyclePolicyBaseline(
        policy_identity='policy:archived-input', framework=row.get('framework', 'A通用'),
        framework_confident=row.get('framework_confident', True),
        stop_loss_pct=get_stop_loss_pct(row.get('framework', 'A通用')), main_entry_ratio=Decimal('.5'),
        seed_reference_cost=reference, seed_stop_loss=(row['stop_loss_15'], row['stop_loss_20']),
        seed_initial_shares=shares, seed_main_entry_basis=shares * Decimal(str(reference)))
    theses = [dict(**t, rewrite_reason='archived', status='active') for t in row.get('theses', [])]
    conditions = [dict(id=c['id'], condition_text=c['condition'], status=c['status'], evidence=c['evidence'],
                       as_of=c['as_of'], next_review_date=c['next_review'], temporary_exit_rule=c['temporary_exit_rule'],
                       created_at=c['updated_at'], updated_at=c['updated_at'], thesis_version_id=c['thesis_version_id'],
                       condition_scope=c['scope'], action_level=c['action'], materiality_basis=c['materiality_basis'],
                       evidence_cadence=c['evidence_cadence']) for c in row.get('l3_conditions', [])]
    alerts = [dict(**a, code=code, id=index) for index, a in enumerate(row.get('alerts', []), start=1)]
    state = CycleAnalysisState(policy_baseline=baseline, theses=theses, l3_conditions=conditions,
                               alerts=alerts, tier=row.get('tier', {}))
    return CycleFacts(cycle=cycle, analysis=state)


def stock(code='600036', shares=100, price=100, *, now=None, **updates):
    """A clean, versioned structural holding, with adjustable evidence for monitor cases."""
    from datetime import datetime

    stamp = now or datetime.fromisoformat('2026-11-02T10:00:00+08:00')
    today = stamp.date()
    row = dict(code=code, name='fixture-' + code, shares=shares, cost_price=price,
               stop_loss_15=Decimal(str(price)) * Decimal('.85'), stop_loss_20=Decimal(str(price)) * Decimal('.80'),
               theses=[dict(id=1, version=1, l1='quality', l2='timing', created_at=stamp)],
               l3_conditions=[dict(id=1, condition='fixture', status='not_triggered', evidence='test report',
                   as_of=today, next_review='2099-01-01', temporary_exit_rule='review report', updated_at=stamp,
                   thesis_version_id=1, scope='core_driver', action='review', materiality_basis='core driver',
                   evidence_cadence='quarterly')])
    return holding_facts(row | updates, today)


def snapshot(positions=(), *, day=date(2026, 11, 2), research=None, policy=None, **options):
    from datetime import datetime
    from a_share_research.policy import monitor_engine
    from a_share_research.policy.domain import PriceQuote

    limits = dict(policy_id='fixture', source='policy_file', account_scope='real', currency='CNY',
                  confirmed_at='2025-01-01T00:00:00+08:00', effective_from='2025-01-01T00:00:00+08:00',
                  confirmation_ref='fixture', max_position_risk_pct=2, max_portfolio_risk_pct=8,
                  field_sources=dict(max_position_risk_pct='policy_file', max_portfolio_risk_pct='policy_file'))
    limits.update(policy or {})
    quotes = {p.cycle.code: PriceQuote(price=p.cycle.cost_price, previous_close=p.cycle.cost_price,
                industry_change_pct=0, quote_time='15:00:00', quote_date=day.isoformat(), source='fixture')
              for p in positions}
    kwargs = dict(ledger_cash=100000, account_scope='real', risk_policy=limits, quotes=quotes,
                  now=datetime.fromisoformat(f'{day}T15:10:00+08:00'), research_result=research)
    return monitor_engine.evaluate_monitor(positions, **(kwargs | options))


def validate_research(payload, holdings, day, boards=()):
    """Validate a mutated projection through the production MonitorSnapshot boundary."""
    from a_share_research.policy.models import MonitorSnapshot
    order = [row['code'] for row in payload['research']['holdings']]
    assert set(order) == set(holdings)
    original = snapshot([stock(code, shares=1) for code in order], day=day, policy={'untradable_boards': list(boards)})
    value = original.model_dump() | payload
    # The monitor orders holdings by code; standalone summarize preserves its explicit input order.
    rows = {row['code']: row for row in value['holdings']}
    value['holdings'] = [rows[c] for c in order]
    MonitorSnapshot.model_validate(value)
