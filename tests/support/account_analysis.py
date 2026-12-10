"""Structural analysis requests, history and cycle transitions."""

from a_share_research.account import cycle_store
from a_share_research.account.cycle_models import CycleAnalysisState, CycleAnalysisUpdateRequest


def condition(**overrides):
    return dict(condition='Structural replacement condition', scope='core_driver', action='review',
                materiality_basis='Structural materiality', temporary_exit_rule='Structural exit rule',
                evidence_cadence='quarterly') | overrides


def rewrite(**overrides):
    return dict(kind='thesis', l1='Structural replacement L1', l2='Structural replacement L2',
                rewrite_reason='Structural rewrite', retire_l3_ids=[1], new_l3=[condition(), condition(scope='non_core')]) | overrides


def open_alert(reason_code='structural-new', **overrides):
    return dict(kind='alert_open', level='red', category='unverified', reason_code=reason_code,
                reason='Structural alert reason', evidence='Structural alert evidence', review_due='2026-11-12') | overrides


def request(branch, changes=None, version=0, **extra):
    return CycleAnalysisUpdateRequest.model_validate(dict(expected_version=version, evidence_hashes=[branch[3]],
        reason='Structural transition', changes=changes or [dict(kind='l3',id=1,status='watch',
            as_of='2026-11-11',evidence='Structural evidence')]) | extra)


def start_cycle(branch, holding_id=1, *, tier=None, alerts=None):
    """A v32 opening revision with a migrated thesis, pending alerts and one retired condition."""
    conn, principal, _, sha = branch
    stamp = '2026-11-01T00:00:00'
    code = f'60000{holding_id}'
    thesis = dict(id=holding_id, version=1, l1='Structural L1', l2='Structural L2', rewrite_reason='opening',
                  status='active', created_at=stamp)
    conditions = [dict(id=i, condition_text='Structural condition', is_active=active, created_at=stamp,
                       updated_at=stamp) for i, active in ([(1, True),(2, False)] if holding_id == 1 else [(3, True)])]
    if alerts is None:
        alerts = [dict(id=i, code=code, level='yellow', category='unverified', reason_code=f'structural-{i}',
                       reason='Structural alert', status=status, opened_at=stamp, updated_at=stamp)
                  for i, status in enumerate(('active','pending','resolved'), 1)] if holding_id == 1 else []
    state = CycleAnalysisState(theses=[thesis], active_thesis_version=1, l3_conditions=conditions,
                               alerts=alerts, tier=tier or {})
    return cycle_store._append(conn, 'a', f'legacy:{holding_id}', code, 0, 'cycle_open', principal.key_id,
                               {'source':'cycle_open'}, [sha], state)


def append(branch, value, holding_id=1):
    return cycle_store.update(branch[0], 'a', f'legacy:{holding_id}', value, actor_key_id=branch[1].key_id)
