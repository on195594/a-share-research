#!/usr/bin/env python3
"""Same-material stability of research stances and hurdle prices. Read-only, no model calls.

Natural observation (default): consecutive passed reports of one company on the same financial
period (no new periodic report in between), frozen author/reviewer, judgment contract and input mode are
treated as reruns on the same material; this prints each group's stance sequence, flips and
hurdle-price range. Nothing about them was controlled, so they describe production noise, not one
configuration.

Active experiment (--runs): exactly the listed runs form one repeated trial, whatever else the
database holds. Every listed run gets an outcome (priced, not_priced, no_stance, unpassed, failed,
unfinished, excluded, missing), so failures count against a configuration instead of vanishing.
Runs from different research roles, contracts or input modes can be listed together; each combination has its
own summary and compares one company per financial period. Controls are read back from each run's request
and report and reported per group, never assumed:

- market: the report's market date and close. Run every repeat on one trading day
  after the close, so the price and that day's data are identical.
- material: the start document (url and sha256), the gathered T.* financial rows and any
  X.forecast / X.express anchors. No new periodic report or estimate may land between repeats.
- evidence: digest of the workspace files research first handed the model (company.md with its
  background and holdings facts, tables, prior report, disclosures), recorded by the run itself. Later
  evidence the author fetched is not an initial condition. Runs from before this record show it as unknown;
  a recorded difference makes the group uncontrolled, and a two-arm comparison needs it recorded and equal
  for `input` to count as the same.
- question: the stored request (question, feedback, parent report, events) and the question
  research actually answered. Submit every repeat with the same request.
- holdings: the fields of holdings-aware research's frozen position snapshot that research sees (its
  acceptance time left out); blind runs record 无快照.
- prior: the report research carried as its agenda, or the explicit parent report. Research picks
  the latest formal report before the run, so repeats in one database chain onto each other; give
  each repeat its own copy of the same production backup (PATH:RUN_ID), where all of them see the
  same production prior.

The scenarios are chosen during evidence gathering, so replaying only the final writing call
reproduces them and measures nothing; replays are excluded.

  uv run python scripts/stability.py [--since 2026-11-01] [--code 601600] [--db PATH]
  uv run python scripts/stability.py --label new --runs 301 302 303 [--db PATH]
  uv run python scripts/stability.py --label old --runs c1/app.db:301 c2/app.db:301 --against d1/app.db:301 d2/app.db:301 --vary classifier.support
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import math
import re
from pathlib import Path
import sqlite3
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from a_share_research import facts
from a_share_research import report as report_body
from a_share_research import research_queries
from a_share_research.material import holdings_projection
from a_share_research.workspace import INITIAL_EVIDENCE
from a_share_research.core import stock_codes
from scripts.research_cohorts import ROLE_FIELDS, profile_audit, role_key

DATABASE = Path('/home/lin/a-share-research-data/app.db')
NATURAL_SINCE = '2026-11-01'
OUTCOMES = ('priced', 'not_priced', 'no_stance', 'unpassed', 'failed', 'unfinished', 'excluded', 'missing')
CONTROLS = ('market.date', 'market.close', 'material.document', 'material.financials',
            'question.request', 'question.answered', 'holdings.snapshot', 'prior.report')
CONDITIONS = (
    'code', 'instructions', 'methods', 'input', 'author', 'reviewer',
    'classifier.support', 'classifier.issues', 'tools', 'budget', 'run_seconds', 'model_call_seconds', 'pi_version',
)


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _price(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def spread(prices: list) -> dict:
    """Range relative to the median; the boundary band must exceed this to mean anything."""
    valid = [price for price in map(_price, prices) if price is not None]
    if not valid:
        return dict(n=0)
    middle = statistics.median(valid)
    return dict(n=len(valid), min=round(min(valid), 2), max=round(max(valid), 2),
                median=round(middle, 2), range_pct=round((max(valid) - min(valid)) / middle * 100, 1))


def company_key(code) -> str | None:
    try:
        return stock_codes.normalize_key(code)
    except ValueError:
        return None


def hurdle_of(body: report_body.Report):
    calc = body['stance_calc']
    if calc and calc.get('price') is not None:
        return calc['price']
    valuation = body['valuation_calc']
    v2 = valuation.get('v2') if valuation else None
    return v2['support_below'] if v2 else None


def observed(conn, since: str, code: str | None) -> dict:
    rows = conn.execute(
        "SELECT r.id, r.code, r.verdict, r.created_at, r.body, c.identity, u.identity AS run_identity, "
        f"{research_queries.INPUT_MODE} AS input_mode "
        "FROM reports r JOIN runs u ON u.id = r.run_id "
        "LEFT JOIN calls c ON c.id = (SELECT max(id) FROM calls WHERE run_id = r.run_id AND step IN ('author', 'explore')) "
        "WHERE r.passed = 1 AND u.replay_of IS NULL AND r.created_at >= ? AND (? IS NULL OR r.code LIKE ? || '%') "
        "ORDER BY substr(r.code, 1, 6), r.id", (since, code, company_key(code) or code)).fetchall()
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        body = report_body.load_report_body(row['body'], conn)
        if body['stance'] is None or body.get('replay_of') is not None:
            continue
        # 600900 and 600900.SH are one company; grouping on the raw code would split it.
        mode = row['input_mode']
        identity = body.get('judgment', {}) | (_object(row['run_identity']) or {})
        contract = body.get('judgment', {}).get('contract', identity.get('contract'))
        profile = identity.get('profile_sha256') or '未记录'
        calc = body['valuation_calc']
        groups.setdefault((company_key(row['code']) or row['code'], body.get('period'), role_key(identity, profile),
                           contract, mode), []).append(dict(
            report=row['id'], date=row['created_at'][:10], code_commit=identity.get('code_commit'), profile_sha256=profile,
            model=((_object(row['identity']) or {}).get('actual') or {}).get('model'),
            close=calc.get('close') if calc else None, verdict=row['verdict'], action=body['stance']['action'],
            hurdle=hurdle_of(body)))
    result = []
    partitions = {}
    for (company, period, roles, contract, mode), items in groups.items():
        if len(items) < 2:
            continue
        actions = [item['action'] for item in items]
        result.append(dict(code=company, period=period, **profile_audit(items), contract=contract, input_mode=mode,
                           reports=items,
                           flips=sum(a != b for a, b in zip(actions, actions[1:])),
                           hurdle=spread([item['hurdle'] for item in items])))
        partitions.setdefault((roles, contract, mode), []).append(result[-1])
    summaries = []
    for (_, contract, mode), groups in partitions.items():
        ranges = [g['hurdle']['range_pct'] for g in groups if g['hurdle'].get('n', 0) >= 2]
        audit = profile_audit(item for group in groups for item in group['reports'])
        summaries.append(dict(**audit, contract=contract, input_mode=mode,
                              companies=len({g['code'] for g in groups}), groups=len(groups),
                              with_flip=len({g['code'] for g in groups if g['flips']}),
                              median_range_pct=statistics.median(ranges) if ranges else None))
    summary = dict(companies=len({g['code'] for g in result}), groups=len(result))
    if len(summaries) <= 1:
        summary.update(with_flip=summaries[0]['with_flip'] if summaries else 0,
                       median_range_pct=summaries[0]['median_range_pct'] if summaries else None)
    return dict(since=since, groups=result, summary=summary) | ({'profiles': summaries} if len(summaries) > 1 else {})


# ---------- active experiment ----------

def parse_target(token: str, default: Path) -> tuple[Path, int]:
    """`RUN_ID` in --db, or `PATH:RUN_ID` for a repeat kept in its own database copy."""
    path, separator, number = token.rpartition(':')
    if separator and not path:
        raise ValueError(f'{token}：PATH:RUN_ID 缺少数据库路径')
    if not number.isdigit() or int(number) <= 0:
        raise ValueError(f'{token}：任务编号须为正整数，写成 RUN_ID 或 PATH:RUN_ID')
    return (Path(path) if separator else default), int(number)


def _object(text) -> dict | None:
    try:
        value = json.loads(text) if text else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _financials(table) -> str | None:
    """Digest of the gathered T.* rows and announced estimate anchors; provenance timestamps are left out."""
    rows = []
    for row in table or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get('id', ''))
        values = [row.get('id'), row.get('unit'), row.get('values'), row.get('exact_values')]
        if key.startswith('T.'):
            rows.append(values)
        elif key.startswith(('X.forecast.', 'X.express.')):
            # Their label and note carry the announcement date and basis research reads.
            rows.append(values + [row.get('label'), row.get('note')])
    return _digest(sorted(rows, key=lambda r: str(r[0]))) if rows else None


def _controls(request: dict | None, body: dict, calc: dict) -> dict:
    """Each control's value for one run; None when this run never recorded it (not a mismatch)."""
    doc = body.get('document') or {}
    if request and request.get('parent_report_id') is not None:
        prior = f"parent {request['parent_report_id']}"
    elif body:
        agenda = body.get('prior')
        prior = f"prior {agenda['report_id']}" if isinstance(agenda, dict) and agenda.get('report_id') else '无前序'
    else:
        prior = None
    answered = body.get('question')
    snapshot = request.get('holdings_snapshot') if request else None
    if request is None:
        holdings = None
    elif snapshot:
        holdings = _digest(json.loads(holdings_projection(snapshot)['facts']))
    else:
        holdings = None if request.get('holdings_context') else '无快照'
    if request is not None:
        request = {k: v for k, v in request.items() if k != 'holdings_snapshot'}
    return {
        'market.date': body.get('market_date'),
        'market.close': _price(calc.get('close')),
        'material.document': f"{doc.get('url')}#{doc.get('sha256')}" if doc.get('url') and doc.get('sha256') else None,
        'material.financials': _financials(body.get('table')),
        'question.request': json.dumps(request, ensure_ascii=False, sort_keys=True) if request is not None else None,
        'question.answered': answered,
        'holdings.snapshot': holdings,
        'prior.report': prior,
    }


def _execution(conn, run, extra, config, identity) -> tuple[dict, str | None]:
    """Bound evidence only. A database copy need not own the sessions next to it."""
    methods = extra.get('method_catalog')
    explore_model = None
    seen = {
        'code': [config['code_commit'] or config['application_sha256']],
        'methods': [_digest(methods) if methods is not None else None],
        'budget': [identity.get('effective_model_call_limit')],
        'run_seconds': [identity.get('run_seconds')],
        'model_call_seconds': [identity.get('model_call_seconds')],
        'instructions': [identity.get('instruction_sha256')],
        'tools': [identity.get('tools_sha256')],
    }
    if identity.get('pi_version'):
        seen['pi_version'] = [identity['pi_version']]
    def role_fields(actor):
        if actor and all(actor.get(k) for k in ROLE_FIELDS):
            return {k: actor[k] for k in ROLE_FIELDS}
        return None

    for role in ('author', 'reviewer'):
        seen[role] = [role_fields(config[role])]
    for step, raw in conn.execute('SELECT step, identity FROM calls WHERE run_id=? ORDER BY id', (run['id'],)):
        call = _object(raw) or {}
        if step == 'classify':
            if 'pi_version' in call or identity.get('pi_version'):
                seen.setdefault('pi_version', []).append(call.get('pi_version'))
            purpose = call.get('purpose')
            if purpose in ('support', 'issues'):
                # Old calls stored the model directly. A new failed call with actual=null is not an observation.
                actual = call.get('actual', call) or {}
                spec = {k: actual.get(k) for k in ('provider', 'model')}
                observed = seen.setdefault(f'classifier.{purpose}', [])
                observed.append(spec if all(spec.values()) else None)
                if requested := call.get('requested'):
                    observed.append(requested)
            else:
                # A legacy classifier call with no purpose cannot be assigned to either one.
                for purpose in ('support', 'issues'):
                    seen.setdefault(f'classifier.{purpose}', []).append(None)
        elif step in ('author', 'explore', 'review'):
            role = 'reviewer' if step == 'review' else 'author'
            if role == 'author':
                explore_model = (call.get('actual') or {}).get('model')
            params = call.get('request_parameters') or {}
            actual = (call.get('actual') or {}) | params
            seen[role].append(role_fields(actual))
            seen.setdefault('pi_version', []).append(call.get('pi_version'))
            # The cache key combines the system prompt AND tools. It proves drift, not which one changed.
            seen.setdefault(f'{role}.session', []).append(params.get('session_id'))
    return seen, explore_model


def _observations(runs: list[dict], name: str) -> tuple[list, bool]:
    values = [v for run in runs for v in run.get('execution', {}).get(name, [None])]
    known = {json.dumps(v, sort_keys=True): v for v in values if v is not None}
    return list(known.values()), None in values or not values


def trial(conn, run_id: int) -> dict:
    """One listed run with its outcome, stance, hurdle, configuration and control values."""
    run = conn.execute('SELECT * FROM runs WHERE id = ?', (run_id,)).fetchone()
    if run is None:
        return dict(run=run_id, code=None, status=None, report=None, verdict=None, outcome='missing', reason='数据库中没有该任务')
    columns = set(run.keys())
    request = _object(run['request'] or '{}') if 'request' in columns else None
    identity = _object(run['identity']) if 'identity' in columns else None
    identity = identity or {}
    report = conn.execute('SELECT id, passed, verdict, body FROM reports WHERE run_id = ?', (run_id,)).fetchone()
    body = report_body.load_report_body(report['body'], conn) if report else {}
    calc = body['valuation_calc'] if report and body['valuation_calc'] else {}
    judgment = body.get('judgment', {})
    replay = run['replay_of'] if 'replay_of' in columns else identity.get('replay_of')
    kind = run['kind'] if 'kind' in columns else 'research'
    record = dict(run=run_id, code=company_key(run['code']), status=run['status'], period=body.get('period'),
                  report=report['id'] if report else None, verdict=None, outcome=None, action=None, hurdle=None,
                  config=dict(application_sha256=identity.get('application_sha256'), code_commit=identity.get('code_commit'),
                              profile_sha256=identity.get('profile_sha256') or judgment.get('profile_sha256') or '未记录',
                              **({'input_mode': 'holdings_context'} if (request or {}).get('holdings_context') else {}),
                              contract=identity.get('contract', judgment.get('contract')),
                              author=identity.get('author', judgment.get('author')),
                              reviewer=identity.get('reviewer', judgment.get('reviewer')),
                              explore_model=None),
                  controls=_controls(request, body, calc))
    material = facts.load_material(conn, run['material']) if 'material' in columns else {}
    extra = material.get('data', {}).get('extra', {})
    if INITIAL_EVIDENCE in extra:
        value = extra[INITIAL_EVIDENCE]
        record['controls'][INITIAL_EVIDENCE] = value if isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) else None
    record['execution'], record['config']['explore_model'] = _execution(conn, run, extra, record['config'], identity)
    action = body['stance']['action'] if report and body['stance'] else None
    if replay is not None or body.get('replay_of') is not None or kind not in ('research', 'diagnostic'):
        return record | dict(outcome='excluded', reason=f'重放或非全流程研究（kind={kind}, replay_of={replay}）')
    if run['status'] in ('queued', 'running'):
        return record | dict(outcome='unfinished')
    if run['status'] != 'done' or report is None:
        failure = identity.get('failure') or {}
        return record | dict(outcome='failed', reason=failure.get('category') or run['error']
                             or ('已完成但没有报告' if run['status'] == 'done' else f"状态 {run['status']}"))
    if not report['passed']:
        return record | dict(outcome='unpassed', reason=(body.get('failure') or {}).get('category'))
    verdict = report['verdict']
    if not action:
        return record | dict(outcome='no_stance', verdict=verdict)
    hurdle = _price(hurdle_of(body))
    if not calc or calc.get('not_priced') or 'error' in calc or hurdle is None:
        return record | dict(outcome='not_priced', action=action, verdict=verdict,
                             reason='not_priced' if calc.get('not_priced') else calc.get('error') or '无可用门槛价')
    return record | dict(outcome='priced', action=action, verdict=verdict, hurdle=hurdle)


def _control(values: list) -> dict:
    known = [v for v in values if v is not None]
    distinct = sorted(set(known), key=str)
    return dict(values=distinct, unknown=len(values) - len(known), same=len(distinct) == 1 and len(known) == len(values))


def experiment(targets: list[tuple[Path, int]], label: str | None = None) -> dict:
    """Exactly the listed runs as one repeated trial; nothing else in the databases is read as a sample."""
    identities = [(path.resolve(), run_id) for path, run_id in targets]
    if len(set(identities)) != len(identities):
        raise ValueError('同一任务重复列出会被重复计数；每个任务只列一次')
    records, connections = [], {}
    try:
        for path, run_id in targets:
            if path.resolve() not in connections:
                if not path.is_file():
                    raise ValueError(f'{path}：数据库不存在')
                connections[path.resolve()] = connect(path)
            records.append(dict(db=str(path)) | trial(connections[path.resolve()], run_id))
    finally:
        for conn in connections.values():
            conn.close()
    cohorts = {}
    for record in records:
        if record['code'] is not None:
            config = record['config']
            roles = role_key(config, config['profile_sha256'])
            cohorts.setdefault((roles, config.get('input_mode', 'blind'), config['contract']), []).append(record)
    profiles, groups = [], []
    for (_, mode, contract), items in cohorts.items():
        summary, companies = _profile_summary(items)
        key = dict(**profile_audit(summary['configs']), contract=contract, input_mode=mode)
        profiles.append(key | summary)
        groups.extend(key | company for company in companies)
    # Across different configurations only sample counts can be combined.
    summary = profiles[0].copy() if len(profiles) == 1 else dict(
        mixed_config=len(profiles) > 1, configs=[c for p in profiles for c in p['configs']])
    summary.update(label=label, requested=len(records), companies=len({g['code'] for g in groups}),
                   outcomes=dict(Counter(r['outcome'] for r in records)),
                   unassigned=[r['run'] for r in records if r['code'] is None])
    return dict(label=label, runs=records, companies=groups, profiles=profiles, summary=summary)


def _grouped(records: list[dict], base, extra) -> dict:
    """Group by (base, extra); a run that never recorded `extra` joins the only recorded value of its base.

    Failed or unfinished runs lack audit fields, which does not establish a different configuration.
    """
    known: dict = {}
    for record in records:
        if extra(record) is not None:
            known.setdefault(base(record), set()).add(extra(record))
    groups: dict = {}
    for record in records:
        value = extra(record)
        if value is None and len(known.get(base(record), ())) == 1:
            value = next(iter(known[base(record)]))
        groups.setdefault((base(record), value), []).append(record)
    return groups


def _profile_summary(records: list[dict]) -> tuple[dict, list[dict]]:
    groups = []
    for (code, period), items in _grouped(records, lambda r: r['code'], lambda r: r['period']).items():
        judged = [item for item in items if item['action']]
        actions = [item['action'] for item in judged]
        counts = Counter(actions)
        verdicts = [item['verdict'] for item in judged if item.get('verdict') is not None]
        verdict_counts = Counter(verdicts)
        controls = {name: _control([item['controls'][name] for item in judged]) for name in CONTROLS}
        # Preserve legacy single-arm statistics. Never treat a partially recorded group as controlled.
        if any(INITIAL_EVIDENCE in item['controls'] for item in judged):
            controls[INITIAL_EVIDENCE] = _control([item['controls'].get(INITIAL_EVIDENCE) for item in judged])
        pairs = len(actions) * (len(actions) - 1) // 2
        agreeing = sum(n * (n - 1) // 2 for n in counts.values())
        groups.append(dict(
            code=code, period=period, runs=[item['run'] for item in items],
            outcomes={o: n for o in OUTCOMES if (n := sum(item['outcome'] == o for item in items))},
            actions=dict(counts), agreement=round(agreeing / pairs, 3) if pairs else None,
            flips=sum(a != b for a, b in zip(actions, actions[1:])),
            verdicts=dict(verdict_counts),
            verdict_flips=sum(a != b for a, b in zip(verdicts, verdicts[1:])),
            hurdle=spread([item['hurdle'] for item in items if item['outcome'] == 'priced']),
            controls=controls, controlled=all(c['same'] for c in controls.values())))
    configs = sorted({json.dumps(r['config'], ensure_ascii=False, sort_keys=True) for r in records})
    profiles = [json.loads(config) for config in configs]
    keys = ['author', 'reviewer', 'explore_model']
    # Missing audit fields on a failed run do not establish a different configuration.
    mixed = any(len({json.dumps(p[key], sort_keys=True) for p in profiles if p[key] is not None}) > 1 for key in keys)
    dimensions = set().union(*(r['execution'] for r in records))
    mixed_dimensions = sorted(key for key in dimensions if len(_observations(records, key)[0]) > 1)
    mixed = mixed or bool(mixed_dimensions)
    comparable = [g for g in groups if g['controlled'] and not mixed]
    ranges = [g['hurdle']['range_pct'] for g in comparable if g['hurdle'].get('n', 0) >= 2]
    agreements = [g['agreement'] for g in comparable if g['agreement'] is not None]
    split = Counter(g['code'] for g in groups)
    return dict(
        requested=len(records),
        outcomes={o: n for o in OUTCOMES if (n := sum(r['outcome'] == o for r in records))},
        companies=len(split),
        with_disagreement=sum(1 for a in agreements if a < 1),
        with_verdict_disagreement=sum(1 for g in comparable if len(g['verdicts']) > 1),
        median_agreement=statistics.median(agreements) if agreements else None,
        compared=len(ranges), median_range_pct=statistics.median(ranges) if ranges else None,
        uncontrolled={(g['code'] if split[g['code']] == 1 else f"{g['code']}@{g['period']}"):
                      [n for n, c in g['controls'].items() if not c['same']]
                      for g in groups if not g['controlled']},
        configs=profiles, mixed_config=mixed, mixed_conditions=mixed_dimensions), groups


def _arm(exp: dict, measured: dict) -> dict:
    runs = exp['runs']
    # A result without its controls is still counted, but not a controlled observation. Attribution also
    # needs every run's own record of the evidence it was first given; nothing is re-rendered or inferred.
    controls = None
    if exp['companies'] and all(r.get('action') and r['config'].get('contract') for r in runs):
        if all(g['controlled'] and g['period'] and INITIAL_EVIDENCE in g['controls'] for g in exp['companies']):
            controls = sorted(_digest([g['code'], g['period'], g['contract'], g['input_mode'],
                                       {key: c['values'] for key, c in g['controls'].items()}])
                              for g in exp['companies'])
    out = {}
    for name in CONDITIONS:
        if name == 'input':
            out[name] = dict(value=controls, source='recorded' if controls else 'unknown')
            continue
        values, missing = _observations(runs, name)
        if name in measured:
            if any(v != measured[name] for v in values):
                raise ValueError(f'{name} 实测值与数据库记录冲突')
            if missing:
                out[name] = dict(value=measured[name], source='measured')
                continue
        if len(values) > 1:
            out[name] = dict(value=values, source='mixed')
        elif missing:
            out[name] = dict(value=None, source='unknown')
        else:
            out[name] = dict(value=values[0], source='recorded')
    return out


def compare(baseline, candidate, *, vary: str, allow=(), fixed=None, baseline_label='baseline',
            candidate_label='candidate', baseline_measured=None, candidate_measured=None) -> dict:
    """Compare two independent arms. Never infer a missing condition from a neighbouring run."""
    allowed, fixed = set(allow), fixed or {}
    left, right = baseline_measured or {}, candidate_measured or {}
    if not baseline or not candidate or ({(p.resolve(), n) for p, n in baseline} & {(p.resolve(), n) for p, n in candidate}):
        raise ValueError('两组须各列出独立任务，不可重叠')
    if {vary, *allowed, *fixed, *left, *right} - set(CONDITIONS):
        raise ValueError('未知对照条件')
    if vary in allowed or fixed.keys() & (allowed | {vary}):
        raise ValueError('变量、允许变化和固定条件不能重叠')
    for supplied in (left, right):
        for k, value in supplied.items():
            if k in ('author', 'reviewer', 'input', 'budget'):
                raise ValueError(f'{k} 必须来自任务记录')
            if k in ('run_seconds', 'model_call_seconds'):
                if type(value) is not int or value <= 0:
                    raise ValueError(f'{k} 须为实测正整数')
            elif k.startswith('classifier.'):
                if not isinstance(value, dict) or set(value) != {'provider', 'model'} or not all(
                        isinstance(v, str) and v.strip() for v in value.values()):
                    raise ValueError(f'{k} 需要 provider 和 model')
            elif not isinstance(value, str) or not value.strip():
                raise ValueError(f'{k} 需提供非空实测值')
    base, cand = experiment(baseline, baseline_label), experiment(candidate, candidate_label)
    a, b = _arm(base, left), _arm(cand, right)
    conditions = {}
    differences, undeclared, missing, mismatches = [], [], [], []
    for name in CONDITIONS:
        declared = 'vary' if name == vary else 'allow' if name in allowed else 'fixed'
        sources = {a[name]['source'], b[name]['source']}
        if sources & {'unknown', 'mixed'}:
            status = 'mixed' if 'mixed' in sources else 'unknown'
            missing.append(name)
        elif a[name]['value'] != b[name]['value']:
            status = 'different'
            differences.append(name)
            if declared == 'fixed':
                undeclared.append(name)
        else:
            status = 'same'
        if name in fixed and (status != 'same' or fixed[name] != a[name]['value']):
            mismatches.append(name)
        conditions[name] = dict(status=status, declared=declared, baseline=a[name], candidate=b[name])

    for role in ('author', 'reviewer'):
        sessions, _ = _observations(base['runs'] + cand['runs'], role + '.session')
        if len(sessions) > 1 and not {'instructions', 'tools'}.intersection(differences):
            undeclared.append(role + '.session')
    mixed = any(x['summary']['mixed_config'] for x in (base, cand))
    comparable = not (mixed or undeclared or missing or mismatches)
    return dict(declared=dict(vary=vary, allow=sorted(allowed), fixed=fixed), baseline=base, candidate=cand,
                conditions=conditions, differences=differences, undeclared_differences=undeclared,
                missing_conditions=missing, fixed_mismatches=mismatches, variable_changed=vary in differences,
                same_config=comparable and not differences, comparable=comparable,
                attributable=comparable and differences == [vary])


def _parse_kv(items: list[str] | None, *, option: str) -> dict[str, object]:
    parsed: dict[str, object] = {}
    for token in items or ():
        key, sep, raw = token.partition('=')
        key, raw = key.strip(), raw.strip()
        if not sep or not key or not raw:
            raise ValueError(f'{option} 项 {token!r} 须写成 KEY=VALUE')
        if key in parsed:
            raise ValueError(f'{option} 重复声明条件 {key!r}')
        if raw.startswith(('{', '[')):
            try:
                value: object = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f'{option} 项 {key} JSON 无效：{exc}') from exc
        elif key in ('budget', 'run_seconds', 'model_call_seconds') and raw.isdigit():
            value = int(raw)
        else:
            value = raw
        parsed[key] = value
    return parsed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--db', type=Path, default=DATABASE)
    parser.add_argument('--since', help=f'自然观测起始日，默认 {NATURAL_SINCE}')
    parser.add_argument('--code')
    parser.add_argument('--runs', nargs='+', metavar='[PATH:]RUN_ID',
                        help='主动实验：按冻结研究角色统计列出的独立重复试验，PATH 省略时取 --db')
    parser.add_argument('--label', help='主动实验组名，如 old/new，原样写入输出')
    parser.add_argument('--against', nargs='+', metavar='[PATH:]RUN_ID',
                        help='主动实验对照：候选组独立重复试验列表，与 --runs 组成双臂单变量对照')
    parser.add_argument('--against-label', help='主动实验候选组名')
    parser.add_argument('--vary', choices=CONDITIONS, help='主动实验对照声明的唯一变量')
    parser.add_argument('--allow', nargs='+', choices=CONDITIONS, default=[],
                        help='允许并列比较的伴随变化；多项实际改变不作单变量归因')
    parser.add_argument('--fixed', nargs='+', metavar='KEY=VALUE',
                        help='主动实验对照显式核验的固定条件预期值')
    parser.add_argument('--measured', nargs='+', metavar='KEY=VALUE',
                        help='对照组（--runs）缺失数据库记录时的隔离实测条件')
    parser.add_argument('--against-measured', nargs='+', metavar='KEY=VALUE',
                        help='候选组（--against）缺失数据库记录时的隔离实测条件')
    args = parser.parse_args(argv)
    compare_flags = bool(args.against or args.against_label or args.vary or args.allow
                         or args.fixed or args.measured or args.against_measured)
    if not args.runs:
        if args.label or compare_flags:
            parser.error('主动实验参数须与 --runs 合用')
        with closing(connect(args.db)) as conn:
            result = observed(conn, args.since or NATURAL_SINCE, args.code)
    elif compare_flags:
        if args.since or args.code:
            parser.error('--runs 只统计列出的任务，不能与 --since/--code 合用')
        if not args.against or not args.vary:
            parser.error('主动实验单变量对照须同时提供 --runs、--against 与 --vary')
        try:
            result = compare(
                [parse_target(token, args.db) for token in args.runs],
                [parse_target(token, args.db) for token in args.against],
                vary=args.vary,
                allow=args.allow,
                fixed=_parse_kv(args.fixed, option='--fixed'),
                baseline_label=args.label or 'baseline',
                candidate_label=args.against_label or 'candidate',
                baseline_measured=_parse_kv(args.measured, option='--measured'),
                candidate_measured=_parse_kv(args.against_measured, option='--against-measured'),
            )
        except (ValueError, sqlite3.Error) as exc:
            parser.error(str(exc))
    else:
        if args.since or args.code:
            parser.error('--runs 只统计列出的任务，不能与 --since/--code 合用')
        try:
            result = experiment([parse_target(token, args.db) for token in args.runs], args.label)
        except (ValueError, sqlite3.Error) as exc:
            parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
