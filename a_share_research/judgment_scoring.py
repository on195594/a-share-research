"""Weekly judgment scoring for scheduled runs, executed by the slow worker.

Hermes schedule_run(job='judgment_scoring') only accepts or looks up the week's row; the slow lane
scores V0, V1, H1/H3 and A3 serially against app.db read-only, sharing DATA_DIR/tushare_cache.db.
"""
from collections.abc import Callable
from datetime import date
import json
import logging

from a_share_research import db, gate, market

log = logging.getLogger(__name__)

JOB = 'judgment_scoring'
HORIZONS = ('20d', '60d', '120d')


def signature(name, data):
    """Only mature counts belong here: pending samples and live prices cannot notify."""
    if name == 'V0':
        counts = {}
        for row in data['rows']:
            for horizon in HORIZONS:
                if horizon in row['returns']:
                    source = counts.setdefault(row['source'], dict.fromkeys(HORIZONS, 0))
                    source[horizon] += 1
        return counts
    if name == 'V1':
        return {key: data['summary'][key] for key in ('scored', 'compared')}
    if name == 'H1':
        counts = dict.fromkeys(('3m', '6m', '12m'), 0)
        for group in data['summary']['h1']:
            if group['horizon'] in counts:
                counts[group['horizon']] = group['matured_batches']
        return counts
    if name == 'H3':
        return {g['direction']: {k: g[k] for k in ('matured', 'eligible')}
                for g in data['summary']['h3']}
    if name == 'A3':
        counts = {}
        for group in data['summary']:
            if group['horizon'] in HORIZONS and group['n']:
                rule = counts.setdefault(group['rule'], dict.fromkeys(HORIZONS, 0))
                rule[group['horizon']] += group['n']
        return counts
    raise ValueError('unknown scorer')


def compute(database: str, today) -> dict:
    """Score every cohort serially; the first failure names its scorer."""
    from a_share_research import hypotheses, validation, zones  # provider imports only when scoring

    pro = market.client()
    stages = (
        ('V0', lambda: validation.excess_returns(pro, database, today)),
        ('V1', lambda: validation.forecast_review(validation.score_forecasts(validation.load_forecasts(database)))),
        ('H1/H3', lambda: hypotheses.score(database, pro, today)),
        ('A3', lambda: zones.compute(zones.load_reports(database), today)),
    )
    data = {}
    for stage, run in stages:
        try:
            result = run()
            names = ('H1', 'H3') if stage == 'H1/H3' else (stage,)
            for name in names:
                data[name] = result
        except Exception as exc:
            raise ScoringError(stage, exc) from exc
    return data


class ScoringError(RuntimeError):
    def __init__(self, stage, exc):
        # Provider messages stay in the worker log; the delivered error names only the scorer and type.
        super().__init__(f'{stage} {type(exc).__name__}')


def _previous(conn, row) -> dict | None:
    found = conn.execute("""SELECT state FROM scheduled_runs WHERE principal_key_id=? AND job=? AND status='acked'
                            ORDER BY slot DESC LIMIT 1""", (row['principal_key_id'], JOB)).fetchone()
    # No acknowledged baseline yet: the first run reports every cohort.
    return json.loads(found[0]) if found else None


def _database(conn) -> str:
    return next(row['file'] for row in conn.execute('PRAGMA database_list') if row['name'] == 'main')


Digest = Callable[[dict, dict | None, str], tuple[dict, str]]


def recover(conn) -> None:
    conn.execute("UPDATE scheduled_runs SET status='failed', error_code='unavailable', "
                 "error='服务重启，判断记分中断', finished_at=? WHERE job=? AND status='running'",
                 (db.now(), JOB))


def tick(conn, render_digest: Digest) -> bool:
    row = conn.execute("SELECT * FROM scheduled_runs WHERE job=? AND status='running' ORDER BY id LIMIT 1",
                       (JOB,)).fetchone()
    if row is None:
        return False
    execute(conn, row, render_digest)
    return True


def execute(conn, row, render_digest: Digest) -> None:
    state = text = error_code = error = None
    try:
        today = date.fromisoformat(db.now()[:10])
        data = compute(_database(conn), today)
        state, text = render_digest(data, _previous(conn, row), today.isoformat())
    except Exception as exc:
        error_code, error = 'service_failure', str(exc) if isinstance(exc, ScoringError) else type(exc).__name__
        log.exception('judgment scoring run %s failed', row['id'])
    with db.transaction(conn):
        # A rerun under a new attempt, or an expired slot, must not take this result.
        conn.execute("""UPDATE scheduled_runs SET status=?,finished_at=?,error_code=?,error=?,state=?,result=?,text=?
                        WHERE id=? AND status='running' AND attempts=?""",
                     ('failed' if error_code else 'ready', db.now(), error_code, error,
                      None if state is None else gate.canonical(state), None, text,
                      row['id'], row['attempts']))


def main() -> None:
    from a_share_research import hypotheses, validation

    parser, modes = validation.cli_parser()
    modes.add_argument('--hypotheses', action='store_true', help='V3：H1 避坑与 H3 读得快假设记分')
    args = validation.scoring_args(parser)
    if args.hypotheses:
        hypotheses.run(args.database, args.json, args.contract)
    else:
        validation.run(args)


if __name__ == '__main__':
    main()
