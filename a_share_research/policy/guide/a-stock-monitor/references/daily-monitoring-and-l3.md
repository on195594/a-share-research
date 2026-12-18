# 日常监控、止损、L3 与 Research 协作

覆盖日常异动、止损复查、活动预警、L3 核查与 Research 报告协作；动作优先级以监控快照与 [决策表](decision-table.json) 为准。

## 一、日常异动与 Research 协作

- **异动归因**：季报或重大事项期检索最新公告与减持进展。单日跌幅 ≥3% 或跑输同日行业指数 ≥2pts 时，结合公告与同日板块表现归类为**已公告利空**、**行业同步**或**暂无公开原因**（给出次日开盘前复核节点，缺板块对比时注明次日补查）；归因用于辅助复盘，快照已触发的规则照常执行。
- **论点卡与报告时效**：直接复用 `policy_monitor` 快照中的 `research` 与 `review_prompts`。卡片标“待复核”（或触发 `research_thesis_review`）时，从 `pending_events` 列出待核事件并按 `report_id` 调 `research_report` 核对原报告证据，暂停引用该卡估值区间（独立止损 `trade_candidate` 照常保留）。先读 `compact=true` 摘要，核对原文页或财务表时切 `compact=false`：区分报告形成日边界（卡片 `research.valuation_boundary` / `research_card` 的 `valuation_calc.boundary`）与最新收盘滚动边界（`current.valuation.boundary`），以 `evidence.market_date`、`coverage.announcement_searches` 与财报期判断时效，续研摘要（`compact=true`）可核对 `continuation.baseline_status`、`previous_checkpoints` 与 `table_changes`，未通过报告读取 `diagnostics.problems`、`gaps` 与 `next_step`，完整保留 `open_questions`、报告 ID 及页码/期间出处。
- **发起研究**：遇新披露、关键缺口或实质错误时，调用 `research_request`（接续或质疑原报告时传 `parent_report_id` 并在问题中写明疑点），仅传入公开研究问题与证据并返回 `run_id` 及进度链接，待复核通过后引用新报告。`stance_add_trigger` 作为首批建仓后的加仓参考检查点（定仓见 [组合风险指南](portfolio-risk.md)）。

## 二、C 框架止损前置检查

适用于快照 `valuation_framework` 为 C（资源）的持仓（`framework` 仅决定止损宽度，借用 C 宽度的行业仍按 `valuation_framework` 适用 A 框架规则）。触发价格止损前逐项独立核查：

| 问题 | 可选状态 | 核查口径 |
|---|---|---|
| Q1 商品周期位置 | `底部区` / `非底部区` / `数据不足-待核实` | 核验商品周期证据；引用现货价时注明长协占比及 1–2 季财报传导时滞 |
| Q2 合并盈利状态 | `已转负` / `未转负` / `数据不足-待核实` | 以合并净利润为准，区分单一品种亏损与公司整体转负 |
| Q3 核心 L3 状态 | `已证伪` / `未证伪` / `数据不足-待核实` | 对照结构化 L3 条件，区分基本面证伪与纯股价波动 |

- **周期底部保护**：三项实证满足 `Q1=底部区`、`Q2=未转负`、`Q3=未证伪` 时，第二档止损（`stop_loss_20`）卖出上限为减仓 50%，保留半仓观察。
- **常规止损**：任一满足 `Q2=已转负`、`Q3=已证伪` 或执行前仍为 `数据不足-待核实` 时，按常规止损复查决定减仓或清仓。第一档（`stop_loss_15`）始终执行完整复查。

## 三、止损机制

### 1. 论文破灭型止损（最高优先级）

以下两类情形进入「已确认触发」：① 当前活动论文的结构化 L3 数值条件经口径与报告期核实达标（标 `triggered` 并输出预设动作）；② 确定性证据推翻核心业务、监管可持续性或管理层诚信（主观/事件条件经 `候选信号 → 待确认 → 已确认触发`，列明一手出处与反证并间隔至少 1 个交易日复核确认）。

输出 `triggered + reduce/exit` 前核验 L3 契约完整性：绑定活动论文、`scope`/`action` 合规（`non_core` 限 `review`；`governance + exit` 需集团级实证；`core_driver + exit` 说明核心利润/现金流占比与确认期数；`aggregate + exit` 基于集团或主引擎核心报表指标）、`materiality_basis` 与 `temporary_exit_rule` 齐备。契约待补全时先冻结交易建议并重做论文。

通用财务恶化（ROE 连续 2 季同比降 >5pts，或扣非净利连续 2 季同比转负）进入「红色预警 + 框架专属复核」：对 `valuation_framework` 为 C/D 的持仓，若仍盈利、处周期底部且 L3 未触发，维持红色预警并按月复核；若最近单季扣非转负、核心量价连续 2 期跌破 L3 线或分红自由现金流覆盖率连续 2 期 <1，按论文强证伪处理。

### 2. P3 流动性休克门（仅第二档 `stop_loss_20`）

`policy_holdings_check` 按交易所跌停价（TuShare `stk_limit`，收盘后用收盘价、盘中用 120 秒内新浪实时价）统计全市场有效跌停数严格 >500 家时，沿用原预警延迟一次，24 小时内暂缓给出卖出股数；待核实股票足以影响 >500 判定时记 `incomplete`。未解除的延迟预警缺少有效 `defer_started_at`（至少精确到分钟且不晚于评估时点）时，也记 `incomplete`，先核实原始证据，不按新触发放行或重启 24 小时。`policy_monitor` 在首次跌破或价格已回升时保持 `complete_p3_review` 为 `not_applicable`；到期后按 `policy_holdings_check` 复核原 `stop_loss_20` 与可交易性：停牌或买一封死跌停记 `untradeable`；可交易且股价回到原线上方解除减仓候选，仍在原线及以下则形成减仓候选。组合监控的 D04 以 `p3_gate.action_eligible` 为准；`clear` 也可能表示已回升、不执行。

### 3. 基本面与价格止损

- **基本面止损（按 `valuation_framework`）**：C 框架商品逻辑根本破坏考虑清仓，分红能力下修 >30% 且缺乏回升迹象触发复查；D 框架股息率较十年期国债溢价 <100bps 考虑减仓（系统未预载中国国债收益率时标明待核实当前十年期国债收益率后再判）；全框架 ROE 连续 2 季降 >3pts 记黄色预警，核心逻辑证伪记红色预警。
- **价格止损**：直接采用快照 `stop_loss_15` / `stop_loss_20` 价位，分步表达心理预警价（触发 L3 核查）与止损执行价。`stop_loss_15` 触发完整复查（D05 `rerun_research`）；`stop_loss_20` 触发且通过 P3 门禁时目标减仓 50%（按交易所规则取不超过持仓的最接近整手/零股），复查后决定是否清仓。宽止损框架（F/C）仓位占比接近或高于窄止损持仓时，提示“止损深度与仓位占比可能失衡”。

## 四、活动预警与步骤 2.5 L3 主动核查

- **活动预警**：按 `account_cycle_analysis_current` 的 `reason_code` 与 `active / pending / resolved` 管理。黄色预警含 ROE 降 >3pts、再融资摊薄、核心高管离职、机构持续减仓；红色预警含 ≥2 项 `holding_deterioration` 黄色预警并存、商誉减值、大股东减持（`entry_valuation` 与 `unverified` 单独列示）。核查后列出状态更新载荷待确认，证据待补时保持 `pending`。
- **步骤 2.5 L3 核查**：季报后或行业巨变时按 `evidence_cadence` 核查活动论文全部 L3（季报裁定 `quarterly`/`event`，`semiannual`/`annual` 保持检查点，`unspecified` 先确认分类）。财务数据取已复核财务表（`T.roe` 为累计口径，按同期累计对比；资产负债表以 `yoy_same_period_end` 为主）或程序计算。逐条标 `triggered`、`not_triggered`、`watch`（暂停该股新增仓位并列 `next_review`）或 `pending`（列缺项与复查日）；历史版本文本缺失时先从存档恢复或显式标为“新设监控条件（附待补项与临时出场规则）”再下结论。建议等待财报时同步给出至少 2 项关键 L3 的三态判断树（达标 / 跌破 / 中间复查）。
