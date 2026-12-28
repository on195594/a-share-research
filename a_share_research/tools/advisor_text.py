"""Render scheduled advisor receipts for delivery by Hermes."""
from collections import Counter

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
        return lines
    if item["reason"] == "current_zone_changed":
        old = ZONES.get(item.get("from_zone") or "", item.get("from_zone") or "未知")
        new = ZONES.get(item.get("to_zone") or "", item.get("to_zone") or "未知")
        return [f"估值位置：{old} → {new}。"]
    if item["reason"] == "pending_review":
        return ["发生了什么：发现新信息，之前的研究需要重新核对。"]
    return [f"发生了什么：{item.get('detail') or REASONS.get(item['reason'], item['reason'])}"]


def notice_line(item: dict, held_codes: set[str] | None) -> str:
    # Scan/card membership is not evidence of an account position.
    held = '持仓未核实' if held_codes is None else '持仓' if item['code'] in held_codes else '未持仓'
    detail = ''.join(change_lines(item)).removeprefix('发生了什么：').removeprefix('估值位置：')
    return f"- {item.get('name') or item['code']}（{item['code']}，{held}）{REASONS.get(item['reason'], item['reason'])}：{detail}"


def scan_text(found: list[dict], held_codes: set[str] | None) -> str:
    """Notices from every scan not delivered yet, holdings first; a later scan replaces an earlier notice of the same kind."""
    lines, notices, queued = [], {}, 0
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
        notices |= {(item['code'], item['reason']): item for item in scan['notify']}
        queued += len(summary.get('queued_runs', []))
    order = sorted(notices.values(), key=lambda n: (n['code'] not in (held_codes or ()), n['reason'] != 'major_risk'))
    lines.extend(notice_line(item, held_codes) for item in order)
    if order and queued:
        lines.append(f'- 已自动提交 {queued} 家接续复核')
    return '\n'.join(lines)


def decision_text(decision: dict, names: dict[str, str], error: str | None) -> str:
    """The evening's ruling as the owner would place it; the page holds the reasons."""
    task = decision.get('task')
    if task is not None:
        error = f"资金决定失败：{task['error'] or '未记录原因'}" if task['status'] == 'failed' else '资金决定仍在生成，完成后见复盘页'
    elif error:
        error = f'资金决定未能发起：{error}'
    if 'id' not in decision:
        return '决定：' + (error or '没有资金决定')
    if reason := decision.get('stale_reason'):
        return '\n'.join(filter(None, (f"决定：#{decision['id']} 已不适用：{reason}", error and f'- {error}')))
    label = {'keep': '维持，不调仓', 'change': '调仓', 'rejected': '提出调仓，全部被政策拒绝'}[decision['status']]
    lines = [f"决定：{label}（#{decision['id']}）"]
    for leg in decision['legs']:
        price = f"，挂 {leg['order']['limit_price']} 元" if leg.get('order') and leg['executed_shares'] else ''
        shares = f"{leg['executed_shares']} 股" if leg['executed_shares'] else f"{leg['requested_shares']} 股（已拒绝）"
        lines.append(f"- {'买入' if leg['side'] == 'buy' else '卖出'} {names.get(leg['code'], leg['code'])} {shares}{price}")
    if error:
        lines.append(f'- {error}')
    return '\n'.join(lines)


def reminder_text(evaluation: dict, names: dict[str, str], error: str | None) -> str:
    if evaluation['status'] != 'ready':
        return f"持仓评估未完成，今晚没有风险提醒，不代表没有风险：{error or '未记录原因'}"
    reminders = evaluation['reminders']
    if reason := evaluation.get('stale_reason'):
        earlier = f'；失效前有 {len(reminders)} 项提醒，见复盘' if reminders else ''
        return f'持仓评估已失效，今晚没有当前有效的风险提醒，不代表没有风险：{reason}{earlier}'
    if not reminders:
        return '持仓没有需处理的提醒。'
    lines = [f'需处理 {len(reminders)} 项：']
    for item in reminders:
        who = item['name'] or names.get(item['code']) or item['code'] or '组合'
        streak = f"（{'至少' if item['at_least'] else ''}连续 {item['days']} 个交易日）" if item['days'] > 1 else ''
        lines.append(f"- {'🚨 ' if item['urgent'] else ''}{who}：{item['text']}{streak}")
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


def render_weekly(data: dict, opportunity_costs: list[dict] | None = None) -> str:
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
    lines.append(f"后续观察项 {data['checkpoint_count']} 条（含预测 {data['forecast_count']} 条）")
    if opportunity_costs:
        lines.append(f"换仓机会成本复核 {len(opportunity_costs)} 项：")
        for prompt in opportunity_costs:
            lines.append(f"- {prompt['detail']}")
    return "\n".join(lines)
