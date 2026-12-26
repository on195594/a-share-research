# 投资政策规则索引

[监控指南](guide/a-stock-monitor/SKILL.md)写需要 Agent 判断的规则，程序能算的以代码为准。这里只记每条规则的归属、出处，以及代码里看不出的取舍。

| 规则 | 归属 | 依据 |
|---|---|---|
| 休市计价、风险分母、超限归因 | [monitor_engine.py](monitor_engine.py)、[risk.py](risk.py) | `2026-08-09-audit-remediation`、`2026-08-09-investment-framework-repair`、`2026-09-17-a-stock-risk-closure-and-performance-validation`、`2026-10-22-risk-denominator-and-breach-attribution`；2026-12-06 决定 |
| L3、监控状态与 P3 休克门 | 同上，[动作优先级](guide/a-stock-monitor/SKILL.md#动作优先级)、[日常监控与 L3](guide/a-stock-monitor/references/daily-monitoring-and-l3.md) | `2026-08-27-l3-materiality-and-thesis-versioning-repair`、`2026-09-07-investment-framework-and-risk-control-enhancement`、`2026-09-08-a-stock-monitoring-efficiency-and-safety-governance` |
| 框架路由、止损宽度与估值退出 | [framework_catalog.py](framework_catalog.py)、[估值与复查](guide/a-stock-monitor/references/valuation-and-annual-review.md) | `2026-09-01-a-stock-skill-contract-reconciliation-and-slimming`、`2026-09-09-research-decision-availability-and-qa-integrity-repair`；2026-12-05/06 决定 |
| 行业与外需集中、治理红线 | 行业由 monitor_engine.py 计算，其余由 Agent 按[组合风险](guide/a-stock-monitor/references/portfolio-risk.md)核查 | 2026-11-15、12-05/06 决定 |
| 论点卡提醒、机会成本与定仓 | [research_cards.py](research_cards.py)、[position_size.py](position_size.py) | `2026-11-01-research-card-review-prompts`、`2026-11-02-opportunity-cost-digest`、`2026-11-04-proactive-decision`、`2026-11-04-reference-evidence` |
| 不可交易板块 | [boards.py](../core/boards.py) | `2026-11-04-untradable-boards` |
| 资金建议裁决 | [portfolio_scenario.py](portfolio_scenario.py) `adjudicate_plan` | [资金决定回路](../../ARCHITECTURE.md#资金决定回路) |

规格原文在 [a-stock-agent-skills 的固定提交](https://github.com/on195594/a-stock-agent-skills/tree/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs)，文件名为上表名称加 `-spec`（治理规格无此后缀，风险闭环规格为 `-spec-v1.1`）。

## 取舍

- **基线在建仓时冻结。** 每个持仓周期固定政策身份、框架、止损系数和主仓加仓比例，后续修订和政策切换都不改它。缺基线只列缺口，已入账的事实仍有效。
- **高波动行业只借止损宽度。** `stop_only_keywords` 按 2022–2026 周线回撤借用 C/F 的止损宽度，估值复查仍按 A 通用。
- **估值线和涨幅只触发复查。** 卖不卖、卖多少按今后回报与下行判断，不设固定比例，也不看成本。
- **`515800` 是准现金。** 市值计入分母，止损风险为 0，不设框架和集中度，监控个股列表省略。买股现金不足时按最少可卖整手卖出补足。
- **账户外策略现金只进分母**，可买现金以账内为准。
- **休市价只用于估值与试算。** 用上一交易日收盘价时，监控停在待复核，不形成交易候选。停牌或状态未确认的报价同样只可估值，见[行情网关](../../ARCHITECTURE.md#行情网关与-tushare-provider)。
