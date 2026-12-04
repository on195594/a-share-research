from decimal import Decimal

from a_share_research.policy.v0.domain import get_stop_loss_pct


def current_stops(framework: str | None, reference: Decimal) -> dict | None:
    """Diagnostic under today's v0 parameters; this is not the identity of a historical policy."""
    if not framework:
        return None
    first, second = get_stop_loss_pct(framework)
    return dict(stop_loss_15=round(float(reference) * first, 3), stop_loss_20=round(float(reference) * second, 3))
