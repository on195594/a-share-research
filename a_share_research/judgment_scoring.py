"""Weekly judgment scoring for scheduled runs, executed by the slow worker.

Hermes schedule_run(job='judgment_scoring') only accepts or looks up the week's row; the slow lane
scores V0, V1, H1/H3 and A3 serially against app.db read-only, sharing DATA_DIR/tushare_cache.db.
"""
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


def changed(previous, current):
    return [name for name in current if previous is None or previous.get(name) != current[name]]


def pct(value, signed=False):
    return '—' if value is None else (f'{value:+.1%}' if signed else f'{value:.0%}')


def digest(data, previous, day):
    current = {name: signature(name, value) for name, value in data.items()}
    names = changed(previous, current)
    if not names:
        return ''
    lines = [f'【判断记分周报】{day}']
    if 'V0' in names:
        counts = current['V0']
        for source in sorted(counts):
            horizon = next(h for h in reversed(HORIZONS) if counts[source][h])
            groups = [g for g in data['V0']['summary']['verdict']
                      if g['source'] == source and g['horizon'] == horizon]
            parts = [f"{g['verdict']} n={g['n']} 均值{pct(g['mean'], True)} "
                     f"跑赢{pct(g['beat'])} 左尾≤−30% {pct(g['left_tail'])}" for g in groups]
            lines.append(f'V0 {source} {horizon}：' + '；'.join(parts))
        if not counts:
            lines.append('V0：暂无到期样本')
    if 'V1' in names:
        s = data['V1']['summary']
        hits = sum(g['n'] * g['hit'] for g in s['by_confidence'].values())
        hit = hits / s['scored'] if s['scored'] else None
        lines.append(f"V1：兑现 n={s['scored']} 命中{pct(hit)}；胜过朴素{pct(s['beat_baseline'])}（n={s['compared']}）")
    if 'H1' in names:
        g = next((g for g in data['H1']['summary']['h1'] if g['horizon'] == '6m'), None)
        k = current['H1']['6m']
        b = g['mean'] if g else None
        label = '未完成检验（仅描述已冻结批次）'
        if k == 12:
            label = '正式检验（第12批，仅一次）'
        elif k > 12:
            label = '扩样描述；正式检验仅第12批一次'
        value = '—' if b is None else f'{b * 100:+.2f}pp'
        lines.append(f'H1 6m：成熟批次 {k}/12，B={value}（逐批 BOTTOM−TOP 差的均值）；{label}；'
                     '冻结阈值 B < −6.09pp 通过，B ≥ 0 否定，其间证据不足')
        auxiliary = current['H1']
        lines.append(f"H1 辅助：3m {auxiliary['3m']} 批，12m {auxiliary['12m']} 批")
    if 'H3' in names:
        for g in data['H3']['summary']['h3']:
            lines.append(f"H3 {g['direction']}：一致率{pct(g['consistency'])}（有效 n={g['eligible']}，到期 {g['matured']}）")
    if 'A3' in names:
        parts = [rule + ' ' + '/'.join(f'{h}={counts[h]}' for h in HORIZONS)
                 for rule, counts in sorted(current['A3'].items())]
        lines.append('A3：可记分观测 ' + ('；'.join(parts) if parts else '暂无') + '（按规则分别计数，非独立样本）')
    lines.append('仅描述样本；正式判据见 judgment-validation.md')
    return '\n'.join(lines)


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
            # Validate each output's fields before any state can advance.
            digest({name: data[name] for name in names}, None, '校验')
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


def tick(conn) -> bool:
    row = conn.execute("SELECT * FROM scheduled_runs WHERE job=? AND status='running' ORDER BY id LIMIT 1",
                       (JOB,)).fetchone()
    if row is None:
        return False
    execute(conn, row)
    return True


def execute(conn, row) -> None:
    state = text = error_code = error = None
    try:
        today = date.fromisoformat(db.now()[:10])
        data = compute(_database(conn), today)
        current = {name: signature(name, value) for name, value in data.items()}
        text = digest(data, _previous(conn, row), today.isoformat())
        state, text = current, text + '\n' if text else ''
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
