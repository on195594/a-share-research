"""Seed legacy holdings and supply fixture quotes to policy monitors."""

from __future__ import annotations

from a_share_research.policy.v0 import db, domain


def mock_price_quotes(monkeypatch, fetch):
    """Supply fixture quotes to both risk views without an industry provider."""
    from a_share_research.policy.v0 import commands_holdings, market_quotes

    monkeypatch.setattr(market_quotes, "fetch_current_price_quotes", fetch)
    monkeypatch.setattr(
        commands_holdings,
        "fetch_monitor_price_quotes",
        lambda codes: (fetch(codes), None),
    )


def seed_position(
    code: str,
    price: float,
    shares: int | None = None,
    *,
    day: str = "2026-01-05",
    fees: float = 0.0,
    notes: str | None = None,
    framework: str = "A通用",
) -> int:
    """Seed one open position the way the retired v0 add-holding stored it."""
    sl15, sl20 = domain.get_stop_loss_pct(framework)
    cost = (price * shares + fees) / shares if shares else price
    with db.db_session() as conn:
        holding_id = conn.execute(
            """INSERT INTO holdings
               (code, cost_price, shares, buy_date, stop_loss_15, stop_loss_20, notes,
                updated_at, framework, initial_shares, main_entry_date, main_entry_basis,
                reference_cost, framework_confident)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
            (code, cost, shares, day, round(price * sl15, 3), round(price * sl20, 3),
             notes, domain.utc_now().isoformat(), framework, shares, day,
             cost * shares if shares else None, price),
        ).lastrowid
        if shares:
            conn.execute(
                """INSERT INTO holding_events
                   (holding_id, code, event_type, event_date, shares, price, fees, created_at)
                   VALUES (?, ?, 'buy', ?, ?, ?, ?, ?)""",
                (holding_id, code, day, shares, price, fees, domain.utc_now().isoformat()),
            )
        conn.execute(
            "INSERT INTO holding_tier_state (holding_id, updated_at) VALUES (?, ?)",
            (holding_id, domain.utc_now().isoformat()),
        )
        conn.commit()
    return int(holding_id)
