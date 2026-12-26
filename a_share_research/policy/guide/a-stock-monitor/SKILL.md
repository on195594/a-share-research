---
name: a-stock-monitor
description: A 股持仓监控、止损、L3 核查、估值分档、组合风险预算与账户对账指南。纯公开研究直接调用研究工具。
license: Proprietary
---

# A 股持仓监控指南

报价、止损线、风险预算、估值分位和动作状态由程序计算，只用本轮快照。指南只写需要你判断的规则。成交一律由所有者决定。

## 流程

1. **取快照**：以 `policy_current` 的 `activation.id` 作 `expected_activation_id` 调 `policy_monitor`。复核止损、跌停或 `complete_p3_review` 时加调 `policy_holdings_check`。
2. **核账实**：持仓股数、清仓状态或账户范围与用户最新说明不符，先按 `references/portfolio-risk.md` 对账。
3. **数据不全就停**：缺必填行情或分母时，冻结交易与风险变更建议，说明哪项判断受阻和最小补数动作。
4. **干净就结束**：`stop_reason=clean_fast_gate` 且账实一致，直接交付。
5. **有升级才深入**：有 `escalations`、`review_prompts`、数据缺口或调仓复核时，按原因读对应资料。

| 触发 | 资料 |
|---|---|
| `research_thesis_review`、异动、公告、止损与 P3、预警、L3、读报告与发起研究 | `references/daily-monitoring-and-l3.md` |
| `review_prompts`、`valuation_exit_review`、`tier_review_due`、估值或技术复查、加仓、12 个月复查 | `references/valuation-and-annual-review.md` |
| `risk_budget_exceeded`、集中度、组合复盘、换仓、定仓、卖出试算、对账与状态写入 | `references/portfolio-risk.md` |

只问持仓时，用 `account_positions`、`account_state` 或 `account_portfolio_overview`，如实列出缺口。用户想试算卖出时，先确认是假设计算还是减仓复核。

## 动作优先级

多条同时成立时逐条列出，交易动作冲突时以靠前的为准；开预警和复查不取消后面的止损。形成交易建议的须有可执行股数，并等用户确认。

| 次序 | 条件 | 动作 |
|---|---|---|
| 1 | 结构化 L3 已触发 | 按该条预设的退出规则提出交易 |
| 2 | 监管或诚信问题已确认推翻论点 | 按论点预设的退出规则提出交易 |
| 3 | ROE 或扣非达到红色预警 | 开红色预警并复核框架 |
| 4 | ROE 达到黄色预警 | 开黄色预警 |
| 5 | 触及第二档止损且 `p3.action_eligible=true` | 目标减仓 50%；C 框架按其前置核查结果 |
| 6 | 触及第一档止损 | 重做研究并完整复查，不直接交易 |
| 7 | 越过估值复查线 | 复查今后回报与下行，判断持有、减仓或退出 |
| 8 | `tier_review_due` | 复查估值与仓位，浮盈本身不是卖出理由 |
| 9 | 两项以上技术信号 | 只复查 |
| 10 | 加仓资格与证据齐备 | 可提出加仓；分母须已知，单股与组合风险均在预算内，且未处于回撤熔断，该股没有 `watch` 或 `triggered` 的 L3 |

## 交付

用简洁、正向的中文写首屏，背景按需展开：

1. **结论**：`action_status`、`data_status`、`as_of`、覆盖率、分母与政策来源。
2. **变化**：对比上次结论，首次评估标“首次基线”。
3. **研究提醒**：逐条转述 `review_prompts`，没有写“无”。
4. **风险与缺口**：分开写持有逻辑、现价增量价值和风险占用，`account.concentration` 非空时一并提示。缺口注明责任方、影响和复核日。`l3_watch` 的 `next_review` 在 7 天内或已到期才列入。
5. **下一步**：待办，以及出现什么可观察的条件会改变判断。
6. **写入**：已自主提交的列出内容和证据；须确认的列出完整载荷，没有写“无”。有待确认写入时任务整体标 `blocked`，快照的 `action_status` 照旧。
