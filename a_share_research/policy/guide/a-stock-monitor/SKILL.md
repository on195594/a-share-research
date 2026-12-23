---
name: a-stock-monitor
description: A 股持仓监控、止损、L3 核查、估值分档、组合风险预算与账户对账指南。纯公开研究直接调用研究工具。
license: Proprietary
---

# A 股持仓监控指南

## 流程

1. **取快照**：以 `policy_current` 的 `activation.id` 作 `expected_activation_id` 调 `policy_monitor`。复核止损、跌停或 `complete_p3_review` 时加调 `policy_holdings_check`。报价、止损线、风险预算和动作状态只用本轮快照，历史总览仅供查阅。
2. **核账实**：持仓股数、清仓状态或账户范围与用户最新说明不符，先按 `references/portfolio-risk.md` 对账。非基准仓缺框架时，先确认周期与框架，再经 `account_cycle_analysis_initialize` 建立基线。
3. **数据不全就停**：缺必填行情或分母时，冻结交易与风险变更建议，说明哪项判断受阻和最小补数动作。
4. **干净就结束**：`stop_reason=clean_fast_gate` 且账实一致，直接按下文交付，`account.concentration` 非空时一并提示。
5. **有升级才深入**：有 `escalations`、`review_prompts`、数据缺口或调仓复核时，按原因读对应资料。动作优先级以快照与 `references/decision-table.json` 为准。

只问持仓时，用 `account_positions`、`account_state` 或 `account_portfolio_overview`，如实列出缺口。用户想试算卖出时，先确认是假设计算还是减仓复核。

| 触发 | 资料 |
|---|---|
| `research_thesis_review`、异动、公告、止损与 P3、活动预警、L3、报告核对 | `references/daily-monitoring-and-l3.md` |
| `review_prompts`、`valuation_exit_review`、估值或技术复查、C/D 试探加仓、A/E/F 分批止盈与补仓、12 个月复查 | `references/valuation-and-annual-review.md` |
| `risk_budget_exceeded`、集中度、组合复盘、换仓、定仓、卖出试算、对账与状态写入 | `references/portfolio-risk.md` |

`l3_watch` 期间暂停该股新增仓位。`next_review` 在 7 天内或已到期才列入首屏，更远的不列，但仍冻结新增。

## 交付

用简洁、正向的中文写首屏，背景按需展开：

1. **结论**：`action_status`、`data_status`、`as_of`、覆盖率、分母与政策来源。
2. **变化**：对比上次结论，首次评估标“首次基线”。
3. **研究提醒**：逐条转述 `review_prompts`，没有写“无”。
4. **风险与缺口**：分开写持有逻辑、现价增量价值和风险占用，缺口注明责任方、影响和复核日。
5. **下一步**：待办，以及出现什么可观察的条件会改变判断。
6. **待确认写入**：列出完整载荷等用户确认，没有写“无”。有待确认写入时任务整体标 `blocked`，快照的 `action_status` 照旧。已发生的真实成交经确认后照实入账，再刷新风险状态。
