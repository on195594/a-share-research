"""Render scheduled advisor receipts for delivery by Hermes."""
from collections import Counter
from collections.abc import Sequence

from a_share_research import overview
from a_share_research.policy import models


REASONS = {"major_risk": "发现风险公告", "pending_review": "有新信息待核实", "review_failed": "自动复核未完成",
           "judgment_changed": "研究更新", "current_zone_changed": "估值位置变化",
           "checkpoint_deviated": "披露偏离预测区间", "add_trigger_missed": "加仓条件未达到"}
ZONES = {"测算支持区": "模型认为估值较有吸引力", "中性区": "模型认为估值居中",
         "测算透支区": "模型认为价格偏贵"}
ACTIONS = {"covered": "已有报告", "queued_review": "已安排研究复核", "deferred": "等待研究复核",
           "no_card": "暂无研究记录", "skipped": "跳过"}
def change_lines(item: dict) -> list[str]:
    if item["reason"] == "judgment_changed":
        if not (change := item.get("change")):
            return ["变化明细未提供，暂不能判断具体改变了什么；请核对原报告。"]
        before, after = change["before"], change["after"]
        lines = []
        if before.get("verdict") == after.get("verdict"):
            lines.append(f"研究结论未变：仍为“{after.get('verdict') or '未提供'}”。")
        else:
            lines.append(f"研究结论：{before.get('verdict') or '上次未提供'} → {after.get('verdict') or '本次未提供'}。")
        if before.get("zone") != after.get("zone"):
            old = ZONES.get(before.get("zone") or "", before.get("zone") or "上次未提供")
            new = ZONES.get(after.get("zone") or "", after.get("zone") or "本次未提供")
            lines.append(f"估值判断：{old} → {new}。")
            if before.get("zone") is None:
                lines.append("这是补充估值判断，不代表公司基本面突然变差。")
        # Changes saved before 2026-12-29 did not compare the stance.
        if "stance" in after and before.get("stance") != after["stance"]:
            lines.append(f"研究立场：{before.get('stance') or '上次未提供'} → {after['stance'] or '本次未提供'}。")
        return lines
    if item["reason"] == "current_zone_changed":
        old = ZONES.get(item.get("from_zone") or "", item.get("from_zone") or "未知")
        new = ZONES.get(item.get("to_zone") or "", item.get("to_zone") or "未知")
        return [f"估值位置：{old} → {new}。"]
    if item["reason"] == "pending_review":
        return ["发生了什么：发现新信息，之前的研究需要重新核对。"]
    return [f"发生了什么：{item.get('detail') or REASONS.get(item['reason'], item['reason'])}"]


def _who(item: dict, held_codes: set[str] | None) -> str:
    # Scan/card membership is not evidence of an account position.
    held = '持仓未核实' if held_codes is None else '持仓' if item['code'] in held_codes else '未持仓'
    return f"{item.get('name') or item['code']}（{item['code']}，{held}）"


def notice_line(item: dict, held_codes: set[str] | None) -> str:
    detail = ''.join(change_lines(item)).removeprefix('发生了什么：').removeprefix('估值位置：')
    return f"- {_who(item, held_codes)}{REASONS.get(item['reason'], item['reason'])}：{detail}"


def review_text(outcomes: Sequence[dict], held_codes: set[str] | None) -> list[str]:
    """Tonight's automatic reviews: every holding's result, other companies only when the judgment moved."""
    lines, unfinished = [], []

    def words(judgment):
        return '，'.join(filter(None, (judgment['verdict'], judgment['stance'])))

    for item in sorted(outcomes, key=lambda o: o['code'] not in (held_codes or ())):
        if item['status'] in ('queued', 'running'):
            unfinished.append(item['name'] or item['code'])
        elif item['status'] == 'failed':
            lines.append(notice_line(item | dict(reason='review_failed', detail=item['error'] or '未记录原因'), held_codes))
        elif 'judgment' in item:
            newer = item.get('newer')
            moved_since = newer is not None and any(newer[k] != item['judgment'][k] for k in item['judgment'])
            line = None
            if item['changed']:
                reason = (item['summary'] or '').split('。')[0].strip()
                line = notice_line(item | dict(reason='judgment_changed'), held_codes) + (f'依据：{reason}。' if reason else '')
            elif held_codes is None or item['code'] in held_codes or moved_since:
                line = f"- {_who(item, held_codes)}自动复核完成{'，结论未变' if 'change' in item else ''}：{words(item['judgment'])}"
            if line is not None:
                lines.append(line + (f"；此后的报告 #{newer['report_id']} 为：{words(newer)}" if newer else ''))
        if titles := item.get('unresolved'):
            lines.append(f"- {_who(item, held_codes)}复核后仍无法判断公告影响，继续待核实：{'；'.join(titles)}")
    if unfinished:
        lines.append(f"- 自动复核尚未完成：{'、'.join(unfinished)}；结论有变化会在下次消息说明")
    return lines


def scan_text(found: list[dict], held_codes: set[str] | None, outcomes: Sequence[dict] = ()) -> str:
    """Notices from every scan not delivered yet, holdings first; a later scan replaces an earlier notice of the same kind.

    `outcomes` are the automatic reviews no delivered message has reported.
    """
    lines, notices = [], {}
    # A finished review speaks for the events it was given, not for one that arrived after it.
    reviewed = {item['code'] for item in outcomes if item['status'] == 'done' and not item.get('other_open')}
    for scan in found:
        summary = scan['summary']
        if scan['status'] == 'failed':
            lines.append(f"- 公告扫描 #{scan['id']} 失败：{scan.get('error')}")
        if failures := summary.get('failures'):
            lines.append('- 部分代码未扫描成功（不等于无事件）：' + '；'.join(
                f"{f['code'] or '账户范围'} {f.get('reason')}" for f in failures))
        if checks := summary.get('check_failures'):
            lines.append('- 披露核对未完成，下次扫描自动重试：' + '；'.join(f"{f['code']} {f.get('reason')}" for f in checks))
        if gaps := summary.get('coverage_gaps'):
            lines.append('- 距上次成功扫描超过 30 日，以下区间的公告未覆盖：' + '；'.join(
                f"{g['code']} {g['uncovered_from']} 至 {g['uncovered_to']}" for g in gaps))
        # A review's result is reported from its own record; scans saved until 2026-12-28 also list it here.
        notices |= {(item['code'], item['reason'], item.get('event_id')): item for item in scan['notify']
                    if 'run_id' not in item and not (item['reason'] == 'pending_review' and item['code'] in reviewed)}
    order = sorted(notices.values(), key=lambda n: (n['code'] not in (held_codes or ()), n['reason'] != 'major_risk'))
    lines.extend(notice_line(item, held_codes) for item in order)
    lines.extend(review_text(outcomes, held_codes))
    return '\n'.join(lines)


def decision_text(decision: dict, names: dict[str, str], error: str | None, outside: Sequence[str] = (),
                  unchanged_since: int | None = None) -> str:
    """The evening's ruling as the owner would place it; the page holds the reasons."""
    task = decision.get('task')
    if task is not None:
        error = f"资金决定失败：{task['error'] or '未记录原因'}" if task['status'] == 'failed' else '资金决定仍在生成，完成后见复盘页'
    elif error:
        error = f'资金决定未能发起：{error}'
    if 'id' not in decision:
        unchanged = None
        if unchanged_since:
            reason = decision.get('stale_reason')
            unchanged = (f'今晚未重新决定。原建议 #{unchanged_since} 已不适用，{reason}'
                         if reason else f'没有新事实，不重新决定（上次是 #{unchanged_since}）')
        return '决定：' + (error or unchanged or '没有资金决定')
    if reason := decision.get('stale_reason'):
        return '\n'.join(filter(None, (f"决定：#{decision['id']} 已不适用：{reason}", error and f'- {error}')))
    label = {'keep': '维持，不调仓', 'change': '调仓', 'rejected': '提出调仓，全部被政策拒绝'}[decision['status']]
    lines = [f"决定：{label}（#{decision['id']}）"]
    outstanding = False
    for leg in decision['legs']:
        approved = leg['executed_shares']
        filled = leg.get('filled_shares', 0)
        if approved and filled >= approved:
            continue
        if not approved:
            shares = f"{leg['requested_shares']} 股（已拒绝）"
        else:
            outstanding = True
            shares = overview.partial_fill_text(leg) if filled else f'{approved} 股'
            if leg.get('order'):
                shares += f"，{'原挂单价' if filled else '挂'} {leg['order']['limit_price']} 元"
        lines.append(f"- {'买入' if leg['side'] == 'buy' else '卖出'} {names.get(leg['code'], leg['code'])} {shares}")
    if decision['status'] == 'change' and not outstanding:
        lines.append('- 已全部按原案成交，无需再下单')
    if outside:
        lines.append(f"- 注意：{'、'.join(outside)}的研究，本次决定未纳入")
    if error:
        lines.append(f'- {error}')
    return '\n'.join(lines)


def ledger_line(trade_days: Sequence[str], day: str, *, decided: bool) -> str:
    """Which trades the evening knew of; one the owner forgot to post is invisible to every figure above it."""
    missed = '如有遗漏，补录后需重新发起决定' if decided else '如有遗漏，请补录'
    if today := trade_days.count(day):
        return f'账本：今天已入账 {today} 笔成交；{missed}'
    last = f'，最近一笔在 {trade_days[-1][5:]}' if trade_days else ''
    return f'账本：没有今天的成交{last}；{missed}'


def reminder_text(evaluation: dict, names: dict[str, str], error: str | None, behind: Sequence[str] = ()) -> str:
    if evaluation['status'] != 'ready':
        return f"持仓评估未完成，今晚没有风险提醒，不代表没有风险：{error or '未记录原因'}"
    reminders = evaluation['reminders']
    if reason := evaluation.get('stale_reason'):
        earlier = f'；失效前有 {len(reminders)} 项提醒，见复盘' if reminders else ''
        return f'持仓评估已失效，今晚没有当前有效的风险提醒，不代表没有风险：{reason}{earlier}'
    lines = [f'需处理 {len(reminders)} 项：' if reminders else '持仓没有需处理的提醒。']
    for item in reminders:
        who = item['name'] or names.get(item['code']) or item['code'] or '组合'
        streak = f"（{'至少' if item['at_least'] else ''}连续 {item['days']} 个交易日）" if item['days'] > 1 else ''
        lines.append(f"- {'🚨 ' if item['urgent'] else ''}{who}：{item['text']}{streak}")
    if behind:
        lines.append(f"- 注意：{'、'.join(behind)} 在评估之后有了新报告，以上提醒未纳入")
    return '\n'.join(lines)


def weekly_monitor_text(result: dict) -> str:
    snapshot = models.MonitorSnapshot.model_validate(result)
    if not snapshot.holdings:
        return ''
    attention = models.monitor_attention(snapshot)
    lines = []
    for group, label in [('urgent', '优先核对'), ('review', '待复核'), ('watch', '观察')]:
        for who, signal in attention[group]:
            lines.append(f"{label} · {who or '账户'}：{signal}")
    return '\n'.join(lines)


def discovery_line(activity: dict) -> str:
    if not activity['checks']:
        return '新公司发现：近 7 天没有检查记录，不代表没有合格公司'

    def named(codes):
        return f"{len(codes)} 家" + (f"（{'、'.join(codes[:10])}{' 等' if len(codes) > 10 else ''}）" if codes else '')

    line = (f"新公司发现：近 7 天检查 {activity['checks']} 次（最近 {activity['checked_at'][:16]}），"
            f"{activity['disclosed']} 家候选公司有新业绩披露，新增合格 {activity['eligible']} 家，其中研究完成 {activity['done']} 家、"
            f"进行中 {activity['running']} 家、失败 {named(activity['failed'])}；排队待研究共 {activity['waiting']} 家，"
            f"本周过期未研究 {named(activity['missed'])}")
    if activity['failures']:
        line += f"；{activity['failures']} 次取数不完整，可能漏检"
    return line


def render_weekly(data: dict, opportunity_costs: list[dict] | None = None, discovery: dict | None = None) -> str:
    states = {"有效": "可参考", "待复核": "有新信息待核实"}
    lines = [f"【研究周报】截至 {data['as_of'][:16]}",
             "研究状态：" + "、".join(f"{states.get(k, k)} {v}家" for k, v in sorted(data["status_distribution"].items())),
             "估值分布：" + "、".join(f"{ZONES.get(k, k)} {v}家" for k, v in sorted(data["zone_distribution"].items()))]
    if scope := data.get("scan_scope"):
        lines.append(f"披露扫描覆盖 {len(scope)} 家（周报未逐家列出）")
    if data["events"]:
        lines.append(f"本周发现披露 {len(data['events'])} 条：" + "；".join(
            f"{e['code']} {e['title']}（{ACTIONS.get(e['action'], e['action'])}）" for e in data["events"][:10]))
    if data["backlog"]:
        lines.append(f"待复核积压 {len(data['backlog'])} 条")
    last = data.get("last_scan")
    lines.append(f"最后成功扫描：{last['started_at'][:16] if last else '无记录'}")
    gaps = data.get("coverage_gaps", [])
    if gaps:
        lines.append("未覆盖区间（超过 30 日回看，不回补，不能视为连续覆盖）：" + "；".join(
            f"{g['code']} {g['uncovered_from']} 至 {g['uncovered_to']}" for g in gaps))
    open_events = data.get("open_events", [])
    if open_events:
        lines.append(f"待核对公告 {len(open_events)} 条（已纳入研究不等于风险排除）：")
        for e in open_events[:10]:
            review = e.get("review") or {}
            exit_hint = (f"重试任务 #{e['run_id']}" if review.get("state") == "research_failed"
                         else "在公司页发起接续研究或人工复核")
            lines.append(f"- {e['code']} {e['announced']} {e['title']}：{review.get('label', '待核对')}；{exit_hint}")
    if data["failures"] or data["review_failures"]:
        lines.append(f"扫描失败 {len(data['failures'])} 次，复核失败 {len(data['review_failures'])} 次")
        stages = Counter(f.get("stage", "scan") for f in data["failures"])
        if stages.get("disclosure_checks"):
            codes = "、".join(dict.fromkeys(f["code"] for f in data["failures"] if f.get("stage") == "disclosure_checks"))
            lines.append(f"其中披露核对失败 {stages['disclosure_checks']} 次（{codes}），下次扫描自动重试")
            lines.extend(f"机械检查：{f['code']} · 报告 #{f.get('report_id') or 'pending'} · 扫描 #{f['scan_id']}：{f['reason']}"
                         for f in data["failures"] if f.get("stage") == "disclosure_checks")
    if discovery is not None:
        lines.append(discovery_line(discovery))
    lines.append(f"后续观察项 {data['checkpoint_count']} 条（含预测 {data['forecast_count']} 条）")
    if opportunity_costs:
        lines.append(f"换仓机会成本复核 {len(opportunity_costs)} 项：")
        for prompt in opportunity_costs:
            lines.append(f"- {prompt['detail']}")
    return "\n".join(lines)
