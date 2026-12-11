"""Group fixtures for replaying the saved pre-v32 screening captures."""
from a_share_research.batches import NEW_RULE

LARGE_RULE = {k: v for k, v in NEW_RULE.items() if k not in ('small', 'cyclical_industries')} | {
    'version': 'screen-v1.1', 'picks': 5, 'picks_per_industry': 2,
    'benchmarks': {'H00906.CSI': '中证800全收益', 'H00300.CSI': '沪深300全收益'},
}


def groups(large, *, q5=None, l5=None, small=None, sq3=None, sl3=None):
    result = {}
    for name, rows, capacity in [('Q20', large, 20), ('S10', small, 10)]:
        if rows is not None:
            result[name] = dict(codes=[row['code'] for row in rows], candidates=rows, seats=len(rows) or capacity)
    for name, codes, seats in [('Q5', q5, 5), ('L5', l5, 5), ('SQ3', sq3, 3), ('SL3', sl3, 3)]:
        if codes is not None:
            result[name] = dict(codes=codes, seats=seats)
    return result


def ranked_groups(order):
    """Map a captured v31 forced order to its two independently stored v32 groups."""
    half = len(order) // 2
    return {'TOP': dict(codes=order[:half], seats=half), 'BOTTOM': dict(codes=order[-half:], seats=half)}
