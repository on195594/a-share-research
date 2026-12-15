"""Advance independent capital counterfactuals after the worker freezes its decision."""
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache, lru_cache
import json
import logging
from pathlib import Path
import sqlite3
from time import monotonic
from typing import NamedTuple

from a_share_research import capital_quotes, capital_recommendations, capital_simulation, db, gate, market, stance
from a_share_research.account import nav
from a_share_research.account.reconciliation import Event
from a_share_research.core.stock_codes import to_tushare_stock_code
from a_share_research.policy import registry
from a_share_research.ready_set import RERUN_DISTANCE

log = logging.getLogger(__name__)

COOLDOWN_SECONDS = 900
_PENDING = f"""FROM capital_recommendations r LEFT JOIN capital_simulations s ON s.recommendation_id=r.id
    LEFT JOIN account_books a ON a.is_bound=1 AND a.account_scope=r.account_scope
    WHERE r.proposal ->> '$.decision'='change' AND s.finished IS NOT 1
      AND r.close_day<=?
      AND {capital_recommendations.LATEST_PER_CLOSE_DAY}
      AND EXISTS (SELECT 1 FROM json_each(r.ruling,'$.legs') WHERE value ->> '$.executed_shares'>0)"""
_ACCOUNT_ID = "coalesce(s.account_id, a.account_id)"


class _Cooldown(NamedTuple):
    fingerprint: tuple
    attempted_at: float
    succeeded: bool


_cooldowns: dict[str | int, _Cooldown] = {}


def reset_cooldown() -> None:
    _cooldowns.clear()


def _default_close_day() -> str:
    now = datetime.fromisoformat(db.now())
    day = now.date()
    if now.time() < time(16, 35):
        day -= timedelta(days=1)
    return day.isoformat()


_ACTIVE_TRANSFERS = """FROM account_journal j WHERE j.event ->> '$.kind' IN ('deposit','withdrawal')
                       AND NOT EXISTS (SELECT 1 FROM account_voids v WHERE v.event_id=j.id)"""


def _saved_transfers_match(rows, transfers):
    # On a cold start compare the same interval that _advance has already valued.
    for row in rows:
        frozen = datetime.fromisoformat(row['frozen_at'])
        close = datetime.combine(date.fromisoformat(row['mark_date']), time(15), db.SHANGHAI)
        ids = [t['id'] for t in transfers if t['account_id'] == row['account_id']
               and frozen < datetime.fromisoformat(t['occurred_at']) <= close]
        if ids != json.loads(row['transfer_ids']):
            return False
    return True


def tick(conn, *, close_day: str | None = None, force: bool = False) -> None:
    target_day = close_day or _default_close_day()
    rows = conn.execute(f"""SELECT r.id, {_ACCOUNT_ID} AS account_id, r.snapshot ->> '$.as_of' AS frozen_at,
        s.last_date AS mark_date, s.error AS sim_error, s.state -> '$.transfer_ids' AS transfer_ids
        {_PENDING} ORDER BY r.id""", (target_day,)).fetchall()
    if not rows:
        return

    accounts = sorted({row['account_id'] for row in rows if row['account_id'] is not None})
    transfers = conn.execute(f"""SELECT j.account_id,j.id,j.occurred_at {_ACTIVE_TRANSFERS}
        AND j.account_id IN (SELECT value FROM json_each(?))
        ORDER BY j.account_id,j.id""", (json.dumps(accounts),)).fetchall()
    transfer_ids = tuple((t['account_id'], t['id']) for t in transfers)
    fingerprint = (target_day, tuple(r['id'] for r in rows), transfer_ids)
    key = conn.execute('PRAGMA database_list').fetchone()['file'] or id(conn)
    last = _cooldowns.get(key)
    if not force:
        unchanged = last is not None and last.fingerprint == fingerprint
        if unchanged and (last.succeeded or monotonic() - last.attempted_at < COOLDOWN_SECONDS):
            return
        if all(r['mark_date'] and r['mark_date'] >= target_day and r['sim_error'] is None for r in rows):
            if (last is None or last.fingerprint[2] == transfer_ids) and _saved_transfers_match(rows, transfers):
                _cooldowns[key] = _Cooldown(fingerprint, monotonic(), True)
                return

    _cooldowns[key] = _Cooldown(fingerprint, monotonic(), False)
    advance_all(conn, target_day)
    error = conn.execute(f'SELECT 1 {_PENDING} AND s.error IS NOT NULL LIMIT 1', (target_day,)).fetchone()
    _cooldowns[key] = _Cooldown(fingerprint, monotonic(), error is None)


def _transfers(conn, account_id, frozen_at):
    rows = conn.execute(f'SELECT j.id,j.event {_ACTIVE_TRANSFERS} AND j.account_id=? ORDER BY j.id', (account_id,))
    events = [(row['id'], Event.model_validate_json(row['event'])) for row in rows]
    return [(i, e.occurred_at, nav._flow(e)) for i, e in events if e.occurred_at > frozen_at]


def _save(conn, key, account_id, state):
    conn.execute("""INSERT INTO capital_simulations(recommendation_id,account_id,state) VALUES(?,?,?)
        ON CONFLICT(recommendation_id) DO UPDATE SET state=excluded.state,account_id=excluded.account_id,error=NULL""",
                 (key, account_id, gate.canonical(state)))


def _advance(conn, row, through, trading_days, session):
    key = row['id']
    record = capital_recommendations.get(conn, key)
    snap = record['snapshot']
    account_id = row['account_id']
    if account_id is None:
        raise ValueError('冻结建议的资金范围未绑定可读账本，无法归属后续出入金')
    origin = date.fromisoformat(row['close_day'])
    frozen_at = datetime.fromisoformat(snap['as_of'])
    if row['state'] is None:
        state = capital_simulation.start(record, origin.isoformat())
        state['transfer_ids'] = []
        _save(conn, key, account_id, state)
    else:
        state = json.loads(row['state'])
    last = date.fromisoformat(state['result']['mark']['date'])
    publish_from = last
    previous = max(datetime.combine(last, time(15), db.SHANGHAI), frozen_at)
    transfers = _transfers(conn, account_id, frozen_at)
    checkpoints = state['result']['checkpoints'].copy()
    # Backdated or voided transfers change buying power on their original session.
    # Rebuild the open measurement while retaining already published checkpoints.
    if state['transfer_ids'] != [i for i, at, _ in transfers if at <= previous]:
        old_legs = state['result']['legs']
        state = capital_simulation.start(record, origin.isoformat())
        for leg, old in zip(state['result']['legs'], old_legs, strict=True):
            if 'peers' in old:
                leg['peers'] = old['peers']
        last, previous = origin, frozen_at
    if through <= last:
        return
    slippage = Decimal(str(registry._version(conn, snap['identity'])['parameters']['slippage_bps']))
    days = trading_days(last + timedelta(days=1), through)
    if last == origin:
        holdings = snap['holdings']
        baseline = session(origin)
        state['factors'] = {code: str(baseline.factor(code)) for code in holdings}
        breached = {c for c, h in holdings.items() if c != capital_simulation.BENCHMARK
                    and Decimal(h['close']) <= Decimal(h['stop_loss_20'])}
        if breached:
            state = capital_simulation.seed_stops(state, baseline.quotes(breached, state['factors']),
                                                  baseline.limit_down_count)
    for day in days:
        prices = session(day)
        quotes = prices.quotes(capital_simulation.needed_codes(state, day.isoformat()), state['factors'])
        opening = datetime.combine(day, time(9, 30), db.SHANGHAI)
        closing = datetime.combine(day, time(15), db.SHANGHAI)
        early = sum((v for _, at, v in transfers if previous < at <= opening), Decimal(0))
        intraday = sum((v for _, at, v in transfers if max(previous, opening) < at <= closing), Decimal(0))
        state = capital_simulation.advance(state, day.isoformat(), quotes, early, intraday, slippage,
                                           prices.limit_down_count)
        state['factors'].update((c, str(q.adj)) for c, q in quotes.items() if q.adj is not None)
        state['transfer_ids'] = [i for i, at, _ in transfers if at <= closing]
        # A replay is published atomically when it catches up with the previous valuation.
        if day >= publish_from or state['result']['finished']:
            state['result']['checkpoints'].update(checkpoints)
            _save(conn, key, account_id, state)
        if state['result']['finished']:
            break
        previous = closing


def advance_all(conn, close_day: str) -> None:
    through = date.fromisoformat(close_day)
    rows = conn.execute(f'SELECT r.id, r.close_day, s.state, '
                        f'{_ACCOUNT_ID} AS account_id {_PENDING} ORDER BY r.id', (close_day,)).fetchall()

    client = cache(market.client)

    @lru_cache(maxsize=2)
    def session(day):
        return capital_quotes.Session(client(), day.isoformat())

    @cache
    def trading_days(start, end):
        return sorted(market.CloseHistory().trading_days(start, end))

    for row in rows:
        try:
            _advance(conn, row, through, trading_days, session)
        except Exception as exc:
            # Each recommendation is its own retry boundary. Keep the last successfully valued day.
            message = market.redact_error(exc)
            log.error('Capital simulation %s through %s: %s', row['id'], close_day, message)
            conn.execute("""INSERT INTO capital_simulations(recommendation_id,error) VALUES(?,?)
                ON CONFLICT(recommendation_id) DO UPDATE SET error=excluded.error""", (row['id'], message))


def _watch_opportunity_reason(close, thresholds, confirmation: str | None, actions) -> str | None:
    if not thresholds or not stance.within_distance(close, thresholds[0], RERUN_DISTANCE):
        return None
    reasons = []
    if any(t is not None and not stance.within_distance(close, t, Decimal(0)) for t in thresholds):
        reasons.append("价格未到")
    if None in thresholds:
        reasons.append("门槛缺失")
    if confirmation and confirmation != "已独立二检":
        reasons.append(confirmation)
    if any(a and a not in ("等价格", "现在分批") for a in actions):
        reasons.append("立场不支持")
    if reasons and not confirmation:
        reasons.append("确认未记录")
    return "＋".join(reasons) or "未就绪原因未记录"


def opportunity_reason(item: dict, close, plans: dict) -> str | None:
    """Attribute only obstacles recorded at decision time, never a later report or return."""
    if item["ready"]:
        code = item["code"]
        if plans.get('buy_policy_status', {}).get('allowed') is False:
            return '政策停买'
        if 'opening' in item and item['opening']['framework'] is None:
            return '开仓框架未确认'
        if (any(p["code"] == code for p in plans.get("cash_buys", []))
                or any(p["buy_code"] == code for p in plans.get("sell_then_buy", []))):
            return "已就绪未选"
        for block in plans.get("blocked_buys", []):
            if block.get("code") == code:
                reason = block["reason_code"]
                return "现金方案不足一手" if reason == "insufficient_cash" else f"试算受限：{reason}"
        return "无逐股试算记录"
    actions = item.get("stance_actions") or [c["stance_action"] for c in item.get("period_cards", [])]
    if not actions and item.get("card"):
        actions = [item["card"].get("stance_action")]
    return _watch_opportunity_reason(close, item["thresholds"], item.get("confirmation"), actions)


def frozen_opportunity_reason(item: capital_recommendations.CandidateEvidence, close) -> str | None:
    """Attribute obstacles directly from validated structured candidate evidence."""
    if item.ready:
        if item.trial == 'policy_halted':
            return '政策停买'
        if item.trial == 'framework_unconfirmed':
            return '开仓框架未确认'
        if item.trial == 'executable':
            return '已就绪未选'
        if item.trial == 'blocked':
            return '现金方案不足一手' if item.blocker_code == 'insufficient_cash' else f'试算受限：{item.blocker_code}'
        return '无逐股试算记录'
    return _watch_opportunity_reason(close, item.thresholds, item.confirmation, item.stance_actions)


def _legacy_opportunity_records(
    key: int, day: str, completed: datetime, snapshot: dict, bought: set[str], message: str | None,
) -> list[tuple[tuple[str, str, str], dict]] | None:
    # Pre-M3 compatibility: legacy decisions without frozen candidate_evidence read the final call message.
    if not message or "ready_codes" not in snapshot:
        return None
    material = json.loads(message)
    if material['close_day'] != day:
        raise ValueError(f"资金建议 #{key} 材料收盘日不符")
    records: list[tuple[tuple[str, str, str], dict]] = []
    for item in material["candidates"]:
        code = item["code"]
        if code in bought or code in snapshot["holdings"]:
            continue
        close = snapshot["candidate_closes"].get(code)
        if item["ready"] != (code in snapshot["ready_codes"]):
            raise ValueError(f"资金建议 #{key} 候选与冻结记录不符")
        reason = opportunity_reason(item, close, material.get("comparisons", {}))
        if reason is not None:
            records.append((
                (code, day[:7], reason),
                dict(id=key, code=to_tushare_stock_code(code), name=item["name"], close_day=day,
                     completed=completed, source="未建议开仓", reason=reason,
                     close=close, thresholds=item["thresholds"], confirmation=item.get("confirmation")),
            ))
    return records


def opportunity_samples(database: str) -> tuple[list[dict], list[int]]:
    """Latest scope, last advice each close, first sighting per company/month/blocker combination."""
    uri = Path(database).expanduser().resolve().as_uri() + "?mode=ro"
    first, missing = {}, []
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        for key, day, created, frozen, proposal, ruling, digest, message in conn.execute("""
            WITH daily AS (
                SELECT max(id) AS id FROM capital_recommendations
                WHERE snapshot ->> '$.account_scope' = (
                    SELECT snapshot ->> '$.account_scope' FROM capital_recommendations ORDER BY id DESC LIMIT 1)
                GROUP BY close_day
            )
            SELECT r.id, r.close_day, r.created_at, r.snapshot, r.proposal, r.ruling, r.content_hash,
                   CASE WHEN r.snapshot -> '$.candidate_evidence' IS NULL
                        THEN coalesce(t.calls ->> '$[#-1].messages[1].content[0].text', t.calls ->> '$[#-1].messages[1].content')
                   END
            FROM daily JOIN capital_recommendations r USING(id)
            LEFT JOIN capital_decision_tasks t ON t.recommendation_id = r.id ORDER BY r.close_day
        """):
            snapshot, ruling = json.loads(frozen), json.loads(ruling)
            if gate.digest(dict(snapshot=snapshot, proposal=json.loads(proposal), ruling=ruling)) != digest:
                raise ValueError(f"资金建议 #{key} 冻结内容校验失败")
            bought = {leg["code"] for leg in ruling["legs"] if leg["side"] == "buy" and leg["executed_shares"] > 0}
            completed = datetime.fromisoformat(created)
            if "candidate_evidence" in snapshot:
                try:
                    evidence = capital_recommendations.validate_candidate_evidence(
                        snapshot["candidate_evidence"],
                        holdings=snapshot.get("holdings"),
                        candidate_closes=snapshot.get("candidate_closes"),
                        ready_codes=snapshot.get("ready_codes"),
                        ruling_legs=ruling.get("legs"),
                    )
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"资金建议 #{key} 冻结候选证据无效：{exc}") from exc
                for item in evidence:
                    if item.code in bought:
                        continue
                    close = snapshot["candidate_closes"][item.code]
                    reason = frozen_opportunity_reason(item, close)
                    if reason is not None:
                        first.setdefault((item.code, day[:7], reason), dict(
                            id=key, code=to_tushare_stock_code(item.code), name=item.name, close_day=day,
                            completed=completed, source="未建议开仓", reason=reason,
                            close=close, thresholds=list(item.thresholds), confirmation=item.confirmation))
                continue
            records = _legacy_opportunity_records(key, day, completed, snapshot, bought, message)
            if records is None:
                missing.append(key)
            else:
                for dedup_key, sample in records:
                    first.setdefault(dedup_key, sample)
    return list(first.values()), missing
