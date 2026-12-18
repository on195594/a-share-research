---
name: a-stock-monitor
description: A 股持仓监控、止损、L3 核查、估值分档、组合风险预算与账户对账指南。纯公开研究直接调用研究工具。
license: Proprietary
---

# A 股持仓监控指南

## 执行流程

### Level 1：获取与核验快照

- **持仓速查**：调用 `account_positions`、`account_state` 或 `account_portfolio_overview`，如实列出数据缺口。
- **静态卖出测算**：用户指定代码、卖出股数与费用时，基于本轮完整监控快照调用 `policy_portfolio_scenario`（见 `references/portfolio-risk.md`）；意图待明确时先确认属假设计算还是减仓复核。
- **常规监控**：先调 `policy_current` 获取 `activation.id` 作为 `expected_activation_id`，再调 `policy_monitor` 采集本轮常规结构化监控快照（历史总览仅作查阅）；涉及 P3 流动性休克核查（`complete_p3_review`）或单点止损/跌停复核时加调 `policy_holdings_check` 采集全市场跌停统计与可交易性。持仓报价、止损线、风险预算与动作状态统一以本轮快照为准；`review_prompts` 仅作复核线索，保持快照原有 `action_status` 与 `escalations`，仓位与卖出情景统一调用专用工具试算。

围绕快照结构化字段依次推进：
1. **核对账实一致**：持仓股数、清仓状态或账户范围与用户最新说明存在差异时，按 `references/portfolio-risk.md` 对账入账。非基准仓缺少框架时，先确认周期与框架，再经 `account_cycle_analysis_initialize` 建立周期政策基线。
2. **数据完整门（fail-closed）**：缺少必填行情或分母数据时，冻结交易与风险变更建议，明确标出受阻判断与最小补数动作。
3. **干净快速路径**：满足 `stop_reason=clean_fast_gate` 且账实一致时直接完成默认交付（若 `account.concentration` 非空，一并输出行业集中提示）。
4. **按需深入**：存在 `escalations`、`review_prompts`、数据缺口或调仓复核时，按触发原因加载对应 Level 2 指南。

### Level 2：参考资料路由

动作优先级以 `policy_monitor` 快照与 `references/decision-table.json` 为准：

| 场景 / 升级原因 | 参考资料 |
|---|---|
| `research_thesis_review`、日常异动、公告、止损（含 `policy_holdings_check` 与 P3 `complete_p3_review`）、活动预警、L3 或 Research 报告协作 | `references/daily-monitoring-and-l3.md` |
| `review_prompts`、估值/技术复查、C/D 试探加仓、A/E/F Tier 分批止盈补仓或 12 个月复查 | `references/valuation-and-annual-review.md` |
| `risk_budget_exceeded`、`account.concentration`、组合复盘/换仓、定仓、卖出情景、账户对账或状态写入 | `references/portfolio-risk.md` |

关键升级项语义：
- **`l3_watch`**：已核实观察态，暂停该股新增仓位。`next_review` 在 7 天内或已到期时于首屏列出；更远的与简报一致不列，仍按观察态冻结新增风险。
- **`research_thesis_review`**：将干净路径 `no_action` 升级为 `review_candidate`，同时保留独立止损形成的 `trade_candidate`，沿用快照止损、预算与 L3 状态核查公开证据。
- **`risk_budget_exceeded`**：`code=null` 为组合级复核，基于快照 `principal`/`unrealized_gain`、`denominator_components` 与 `data_gaps` 输出只读归因，调仓方案由所有者决定。

## 默认交付与写入确认

直接以简洁、正向中文输出首屏结论（背景细节按需展开）：
1. **本次结论**：`action_status`、`data_status`、`as_of`、覆盖率及分母/政策来源（缺关键数据时点名最小补数动作）。
2. **关键变化**：对比本会话或用户提供的上次结论；首次评估标“首次基线”。
3. **研究提醒**：逐条转述 `review_prompts` 要点（保留边界警示与 `open_questions`，仅作复核线索，无提醒写“无”）。
4. **首要风险与缺口**：区分持有逻辑、现价增量价值与风险占用；列明缺口内容、责任方、影响范围与复核日。
5. **待办与改判条件**：给出下一步动作与改变当前判断的可观察触发条件。
6. **待确认写入**：需更新账户流水（`account_submit`）或周期分析（`account_cycle_analysis_update`，填入 `account_cycle_analysis_current` 的 `data.version` 作为 `expected_version`）时，完整列出拟提交载荷等待用户确认（存在待确认写入时任务整体标为 `blocked`，保留快照 `action_status`；无写入写“无”）。已发生真实成交经用户确认后照实入账并刷新最新风险状态。
