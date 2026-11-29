#!/usr/bin/env bash
# Temporary owner reminder; delivers fixed instructions without running an agent.
set -eu
cat <<'ASHARE_REMINDER'
A股提醒：12 月机械初筛月批核验
计划时间：2026-12-04T10:00:00+08:00

请把下面这段原样交给开发 Agent：

请在 /home/lin/a-share-research 完成 12 月月批核验。先读 AGENTS.md 和 docs/implementation-plan.md，核对当前提交、生产与证据，以最新记录为准；已完成的步骤不要重复执行。按现有授权完成工作并更新实施计划、提交推送，最后报告实际结果与剩余项。
核对 12 月 1 日 20:00 定时提交的时段回执与唯一批次编号、screen-v1.4 规则、基准日及 U、Q20、Q5、S10、SQ3 的冻结名单和行业上限。确认该批次没有研究任务、模型调用或人工确认，检查下一交易日开盘入场、现金席位、全收益基准与首次净值，并核对通知实际送达和去重。旧批次 1、2 继续按各自冻结口径跟踪。按现有恢复规则处理失败，避免重复提交；报告已验证的结果和仍待行情或到期的项目。

这是提醒，不表示上述操作已执行。若阶段已完成，请让 Agent 核对记录后跳过。
ASHARE_REMINDER
