# 政策 v0 规则来源索引

本索引连接 `a-stock-agent-skills` 固定提交 `1f7c5203aad956fe0c83f0e19e272ea39a4ec2c8` 的规格与合仓实现，不另建规则源；开发约束以 [AGENTS.md](../../../AGENTS.md) 为准，模块边界见[系统架构](../../../ARCHITECTURE.md)。

`guide/` 仅保留持仓监控指南 `a-stock-monitor`（不等于重新授权旧工作流；已退役 CLI 仅记录历史来源）。本包 [research_client.py](research_client.py) 仅提供进程内读取；研究发起、纠错与账户/状态写入均走 MCP（[研究服务指南](guide/a-stock-monitor/references/research-service.md)）。历史规格的旧授权、路径与截止日不自动成为现行规则；改变 v0 投资语义须通过新政策版本与对照证据。

## 规则、规格与当前入口

| 规则主题 | 固定规格 | 当前实现或资料；适用边界 |
|---|---|---|
| 只读命令与行情时效 | [08-09 审查整改][audit] | [db.py](db.py) 的 `read_only_db_session`（SQLite `mode=ro`）、[market_quotes.py](market_quotes.py)、[risk_budget.py](risk_budget.py)；新部署按主仓入口。非交易日及交易日 09:30 开盘前，监控采集按最近已完成交易日 >=15:00 收盘价计价（行情状态 `prior_close`），供分母、集中度、定仓与静态情景试算，但快照保持 `review_required`，不触发 `clean_fast_gate`，也不出休市 `trade_candidate`；09:30 起严格要求当日行情。 |
| 周期情景与组合风险基准 | [08-09 投资框架修复][framework] | [组合风险指南](guide/a-stock-monitor/references/portfolio-risk.md)；旧矩阵唯一决策出口已被 11-04 进取决策修订。 |
| 持仓查询物理只读、缺库与未持仓区分 | [08-27 时延与只读][readonly] | [commands_holdings.py](commands_holdings.py)、[db.py](db.py)；旧宿主预算不限制主仓研究 AI 自主取证。 |
| L3 重要性、scope/action 与活动论点版本 | [08-27 L3 与论点版本][l3] | [commands_monitor.py](commands_monitor.py)、[L3 指南](guide/a-stock-monitor/references/daily-monitoring-and-l3.md)；写入经 `account_cycle_analysis_update`。 |
| PE/PS 窗口与按需加载 | [09-01 合同对齐][disclosure] | [Monitor 指南](guide/a-stock-monitor/SKILL.md)；5 年与 10 年窗口不可互代。 |
| P3 流动性休克 | [09-07 风控增强][gates] | [risk_gates.py](risk_gates.py) 的 `liquidity_shock_gate`、[commands_monitor.py](commands_monitor.py)、[L3 指南](guide/a-stock-monitor/references/daily-monitoring-and-l3.md)。 |
| monitor-v1 正交状态与快照审计 | [09-08 监控治理][monitor] | [commands_monitor.py](commands_monitor.py) 的 `build_monitor_snapshot`、[monitor_contract.py](monitor_contract.py) 的 `validate_monitor_snapshot`、[决策表](guide/a-stock-monitor/references/decision-table.json)。 |
| 框架路由与监控可用性 | [09-09 决策可用性][availability]；所有者 2026-12-05、2026-12-06 决定 | 词表与定档以 [framework_catalog.py](framework_catalog.py) 为准，最终动作结合 11-04 修订。按 TuShare `stock_basic` 全称行业名维护（避免短词误中近名行业），依 2022–2026 周线 26 周跌破第二档比例定档（证据目录 `industry-stop-hits-20261205/`；按 A 档 0.80 计，12-05 移入 C/F 的行业最低为 31.1%/34.3%，12-06 据此把 32.9% 的化学制药补入 C 档止损宽度，医药商业 27.6% 留 A）；借用 C/F 止损宽度的行业归入 `stop_only_keywords`，其估值卖出、Tier 分批与 C/D 规则仍按 A 框架（快照逐只给出 `valuation_framework`，避免成长股刚建仓即触发 C 档股息率卖出信号）。新开周期按开仓时路由绑定，已入账周期按绑定的 `profile_identity` 与已存框架重放，路由变化不改写历史参考成本与止损价。 |
| 行业与外需集中提示 | 所有者 2026-12-05、2026-12-06 决定 | 行业集中由程序计算（阈值以 [commands_monitor.py](commands_monitor.py) 的 `_concentration` 与[组合风险指南](guide/a-stock-monitor/references/portfolio-risk.md)第四节为准），外需与地缘关税改由监控 Agent 读持仓研究报告判断（不走地区正则规则表，规则见同指南）；两者均只提示不拦截。未设单行业止损风险硬上限：组合止损预算已限住亏损幅度，同行业同时触线风险与外需敞口均由提示覆盖。 |
| 风险闭环、单事务快照与政策参数 | [09-17 风险闭环与业绩][closure] | [monitor_contract.py](monitor_contract.py)、[commands_monitor.py](commands_monitor.py) 的 `_load_monitor_local_snapshot`、[risk_policy.py](risk_policy.py)。 |
| 策略现金分母、浮盈回吐与本金归因 | [10-22 分母与超限归因][denominator] | [risk_policy.py](risk_policy.py) 的 `resolve_risk_parameters`、[risk_budget.py](risk_budget.py) 的 `assess`、[commands_monitor.py](commands_monitor.py)；超限不自动生成卖出标的或股数。资金变动裁决（`portfolio_scenario.py`）的风险分母同样计入 `off_account_strategy_cash`，但不计入可买现金。 |
| 论点卡、待复核升级与分红敏感性换仓比较 | [11-01 研究卡片提醒][cards] | [monitor_research.py](monitor_research.py) 的 `summarize`、[monitor_contract.py](monitor_contract.py)、[research_client.py](research_client.py)；读取经进程内完成。 |
| 机会成本提示按候选合并与七日时效 | [11-02 换仓提示][digest] | [monitor_research.py](monitor_research.py) 的 `summarize` / `_fresh`、[估值复查指南](guide/a-stock-monitor/references/valuation-and-annual-review.md)。 |
| Research 立场主导与分批定仓 | [11-04 进取决策][proactive] | [position_size.py](position_size.py) 的 `size`、[monitor_research.py](monitor_research.py) 的 `_opportunity`；基准仓建议不表示程序自动买 ETF。 |
| 财报检查点作为首批参考 | [11-04 参考证据][reference] | [monitor_contract.py](monitor_contract.py) 的 `stance_add_trigger`、[monitor_research.py](monitor_research.py) 的 `_checkpoint_detail`；旧“等证据”保留兼容。 |
| 治理红线：占款或违规担保停买 | 所有者 2026-11-15 决定保留 | [组合风险指南](guide/a-stock-monitor/references/portfolio-risk.md)“治理红线”条（Agent 核对官方披露，无程序门）。 |
| 不可交易板块：保留研究、排除建议 | [11-04 板块权限][boards] | [boards.py](../../core/boards.py)、[risk_policy.py](risk_policy.py) 的 `untradable_boards`、[position_size.py](position_size.py)、[monitor_research.py](monitor_research.py)、[monitor_contract.py](monitor_contract.py)。 |
| 闲置资金基准仓 `515800` | [组合风险指南](guide/a-stock-monitor/references/portfolio-risk.md)“闲置资金基准仓”条 | 按准现金处理（无框架与止损线、止损风险计 0，市值计入风险分母）；筹资仅使用可卖整手，先用账面现金，再补最少份额。规则由 [portfolio_scenario.py](portfolio_scenario.py)、[capital_material.py](../../capital_material.py) 及模拟复用；ETF 二级市场税费见 [trading_costs.py](../../core/trading_costs.py)；监控、止损检查与日报的持仓投影不含该仓（[account_store.py](account_store.py) 的 `install`），其交易事件仍计入账本收益；扫描不纳入。 |
| 资金变动建议的宿主裁决 | [资金决定回路第 3、4 步](../../../ARCHITECTURE.md#资金决定回路) | [portfolio_scenario.py](portfolio_scenario.py) 的 `adjudicate`、[risk_policy.py](risk_policy.py) 提供 `drawdown_halt_amount` 与 `slippage_bps`；买入不另设试错本金上限（所有者 2026-12-01 决定）。 |

## 合仓保留与替换边界

- 账户/政策表结构由主仓迁移拥有，字段映射见 [account/mirror.py](../../account/mirror.py)；路径与权限由 [paths.py](paths.py) 和 [db.py](db.py) 处理。
- A–F 分类（[framework_catalog.py](framework_catalog.py)）在程序中决定止损比例与定仓，指南另按快照 `valuation_framework` 给估值卖出信号（[估值复查指南](guide/a-stock-monitor/references/valuation-and-annual-review.md)）与 C/D 分级加仓股息率档位（[步骤 3.5](guide/a-stock-monitor/references/step3.5-cd-accumulation.md)）；确定性评分器与旧首次研究/QA 流程（2026-11-15 退役）及 v0 写命令与 CLI（已全部退役）均已移除，只读输入由 `policy/capture.py` 经 `commands_monitor.py` / `commands_holdings.py` 进程内读取。P0–P2 门（2026-11-15 删除）由治理红线、D03 及研究判断覆盖。
- 阶段进度与对照结果只维护在[实施计划](../../../docs/implementation-plan.md)及仓库外证据目录。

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
