# 持仓政策规则来源索引

本索引关联 `a-stock-agent-skills` 固定提交 `1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8` 的投资规格与当前合仓实现；开发规则见 [AGENTS.md](../../AGENTS.md)，模块边界见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

[监控指南](guide/a-stock-monitor/SKILL.md) 说明日常核查与操作。经济事件、持仓数量与成本由账本重放。除准现金仓 `515800` 外，股票周期经 `account_cycle_analysis_initialize` 建立 [CyclePolicyBaseline](../account/cycle_models.py)，固定政策身份、框架、止损系数与主仓加仓比例。主仓加仓比例取自生效参数 `main_entry_ratio`，省略时为 0.5。缺少基线时监控列出框架缺口，已入账的交割事实保持有效。后续分析修订继承基线，分红核对按周期记录水位。

## 规则、规格与实现映射

| 规则主题 | 固定规格 / 决策依据 | 当前实现与适用边界 |
|---|---|---|
| 只读采集与休市计价 | [08-09 审查整改][audit]；2026-12-06 决定 | [监控计算](monitor_engine.py)、[风险计算](risk.py)。交易日 09:30 起要求当日行情；非交易日及 09:30 前按上交所最近已完成交易日 `>=15:00` 收盘价计价（标 `prior_close`），用于风险分母、集中度、定仓与静态情景试算，同时快照保持 `review_required`（跳过 `clean_fast_gate` 与休市 `trade_candidate`）。 |
| 周期情景、风险分母与超限归因 | [08-09 框架修复][framework]；[09-17 风险闭环][closure]；[10-22 分母归因][denominator] | [risk.py](risk.py)、[models.py](models.py)、[组合风险与数据操作指南](guide/a-stock-monitor/references/portfolio-risk.md)。风险分母含股票市值、账内现金与 `off_account_strategy_cash`（账户外策略现金仅计入分母，可买现金以账内为准）；超限归因区分本金与浮盈回吐，调仓方案由所有者决定。 |
| 物理只读与缺库区分 | [08-27 时延与只读][readonly] | [monitor_engine.py](monitor_engine.py) 消费调用方采集的事实；研究 AI 自主取证独立于历史宿主预算。 |
| 监控状态、L3 与 P3 休克门 | [08-27 L3][l3]；[09-07 风控][gates]；[09-08 监控治理][monitor] | [monitor_engine.py](monitor_engine.py)、[risk.py](risk.py) `liquidity_shock_gate`、[决策表](guide/a-stock-monitor/references/decision-table.json)、[日常监控与 L3 指南](guide/a-stock-monitor/references/daily-monitoring-and-l3.md)；状态写入经 `account_cycle_analysis_update`。未解除的延迟预警不算首次触发；无法核实起始时间时不得放行或重新延迟。 |
| PE/PS 窗口与框架路由 | [09-01 合同对齐][disclosure]；[09-09 决策可用性][availability]；2026-12-05/06 决定 | 5 年与 10 年估值窗口严格区分（[Monitor 指南](guide/a-stock-monitor/SKILL.md)）。行业全称词表与止损比例见 [framework_catalog.py](framework_catalog.py)：按 2022–2026 周线 26 周跌破第二档比例将高波动行业（含 32.9% 的化学制药）归入 `stop_only_keywords` 借用 C/F 止损宽度，其估值退出、Tier 与 C/D 加仓仍按快照 `valuation_framework`（A 通用）执行（见[估值与分档复查指南](guide/a-stock-monitor/references/valuation-and-annual-review.md)）。新周期初始化政策基线时按框架路由绑定，存量周期按已存框架重放。 |
| 行业与外需集中、治理红线 | 2026-11-15、12-05/06 决定 | 行业集中由 [monitor_engine.py](monitor_engine.py) `_concentration` 计算提示；外需与关税敞口及大股东占款/违规担保治理红线由监控 Agent 核查研究报告与官方披露提示（见[组合风险指南](guide/a-stock-monitor/references/portfolio-risk.md)）。 |
| 论点卡、机会成本与立场定仓 | [11-01 卡片提醒][cards]；[11-02 换仓提示][digest]；[11-04 进取决策][proactive]；[11-04 参考证据][reference] | [research_cards.py](research_cards.py)、[position_size.py](position_size.py)；`stance_add_trigger` 作为首批后加仓参考检查点。 |
| 板块权限、基准仓 `515800` 与宿主裁决 | [11-04 板块权限][boards]；[资金决定回路](../../ARCHITECTURE.md#资金决定回路)；2026-12-01/05 决定 | `untradable_boards`（[boards.py](../core/boards.py)）保留研究并在交易建议中过滤。`515800` 按准现金处理（0 止损风险、市值计入分母、交易免印花税与过户费 [trading_costs.py](../core/trading_costs.py)，买股现金不足时按最少可卖整手补足，监控个股列表与扫描省略该仓）。资金建议由 [portfolio_scenario.py](portfolio_scenario.py) `adjudicate_plan` 统一裁决。停牌或交易状态未确认的报价只可估值，不得用于买卖（含基准仓筹资），见[行情事实](../../ARCHITECTURE.md#行情网关与-tushare-provider)。 |

[audit]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-08-09-audit-remediation-spec.md
[framework]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-08-09-investment-framework-repair-spec.md
[readonly]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-08-27-a-stock-research-latency-and-readonly-remediation-spec.md
[l3]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-08-27-l3-materiality-and-thesis-versioning-repair-spec.md
[disclosure]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-09-01-a-stock-skill-contract-reconciliation-and-slimming-spec.md
[gates]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-09-07-investment-framework-and-risk-control-enhancement-spec.md
[monitor]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-09-08-a-stock-monitoring-efficiency-and-safety-governance.md
[availability]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-09-09-research-decision-availability-and-qa-integrity-repair-spec.md
[closure]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-09-17-a-stock-risk-closure-and-performance-validation-spec-v1.1.md
[denominator]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-10-22-risk-denominator-and-breach-attribution-spec.md
[cards]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-11-01-research-card-review-prompts-spec.md
[digest]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-11-02-opportunity-cost-digest-spec.md
[proactive]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-11-04-proactive-decision-spec.md
[reference]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-11-04-reference-evidence-spec.md
[boards]: https://github.com/on195594/a-stock-agent-skills/blob/1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8/docs/specs/2026-11-04-untradable-boards-spec.md
