# 组合风险、定仓与账户数据操作

## 一、风险预算复核与静态卖出情景

- **风险预算复核（`risk_budget_exceeded`）**：直接复用本轮 `policy_monitor` 快照（`code=null` 为组合级，其余为单股级；合计缺失时引用 `known_stop_risk_lower_bound`）。可投资组合总资产 = 股票市值 + 策略可动用现金（含 `off_account_strategy_cash`，见 `denominator_components`；缺估值时点或范围时 `denominator_requires_review=true`，先复核再考虑新增风险）。
  - 直接按快照的止损风险与生效政策参数比较（已跌破第二档单列“已破线”）；触发后冻结新增风险，引用 `principal`/`unrealized_gain` 与 `denominator_components` 做客观归因，具体调仓标的与股数由所有者决定。
- **静态卖出情景（只读）**：用户给定股票、卖出股数与含税费用时，基于完整监控评估调用 `policy_portfolio_scenario`（缺参数一次补问，账实冲突先对账），输出交易前后仓位、止损风险、预算状态、现金增量与费用，注明快照时点并保留原有缺口与 L3 状态。

- **行情核查**：`policy_monitor` 快照使用 `quote.status` 标记停牌或未确认状态；`policy_holdings_check` 与资金快照中的可交易性/`suspended` 为 `true` 表示停牌、`null` 表示未确认。停牌或状态未确认时均只可估值、不能买卖或用于筹资。缺报价不代表停牌；无可信估值时先补行情，不据此推算可交易股数。

## 二、集中度、基准仓、定仓与红线

- **集中度检查**（仅提示或补全核查，保持原复核状态）：
  - **风格集中**：B 银行 + D 公用/水电占股票总市值 ≥60% 时置顶提醒。
  - **单股集中**：第一大仓或单股权重 ≥25% 时逐项输出止损来源、L3 状态与估值退出距离（缺项记缺口），后续加仓限首批。
  - **行业集中**（快照 `account.concentration`，见 [monitor_engine.py](../../../monitor_engine.py)）：同一 TuShare 行业 ≥2 只在仓，合计第二档止损风险超组合预算一半或市值占股票总市值 ≥45% 时提示同源共振风险（缺市值或止损线时由快照缺口列示）。
  - **外需与地缘关税**（Agent 核查）：组合复盘/换仓、加仓定仓且持仓报价均为 `exact` 时，调 `research_report` 核对持仓分地区收入；境外占比约 ≥30% 的持仓合计占股票市值约一半时，置顶“外需与地缘关税敞口集中”并按“变量 → 传导路径 → 持仓 → 正/负/中性 → 操作影响”说明汇率与关税影响（缺数据标未核实）。
  - **未确认框架**：快照报告 `DataGap(field="framework")` 时，核对持仓周期并向所有者确认框架，经 `account_cycle_analysis_initialize` 绑定基线后再刷新监控。
- **闲置资金基准仓（`515800`）**：按 [RULES](../../../RULES.md) 作准现金管理（不设止损、豁免框架与集中度统计，监控持仓列表省略）；买入个股先用账内现金，不足部分按最少可卖整手卖出基准仓补足。
- **风险预算定仓**：调用 `policy_position_size` 获取 `max_shares` 与 `tranches`（1/3、2/3、1 三档累计整手）。“现在分批”立场带 `add_trigger` 时，当前动作上限为首批 `tranches[0]`，待目标期披露达标并更新有效研究后再加后续批次。
- **板块权限与治理红线**：`untradable_boards`（`STAR`/`BSE`）保留研究，在机会提示、换仓候选与定仓中排除。官方公告或监管文书证实控股股东/关联方非经营性占款或违规担保时，停止新增该股并将存量列红色复核（新闻线索标“待核实”，官方确认清偿解除后恢复）。

## 三、组合复盘与行为检查

- **换仓比较表**：结合快照 `research.opportunity_costs`、`holdings` 与 `candidates` 汇总估值区间、三情景年化回报、卡片状态（待复核标“区间暂停解读”）、收盘日、风险占用及 `assumption` 说明。
- **行为与外需核验**：总账浮盈首次转正时提示沿用 L3 与估值纪律；判定“纯内需”前先核对最新财报分地区收入、外币敞口或境外子公司数据。

## 四、账户对账、入账与状态操作

- **三种成本口径**：区分券商截图成本（核对截图盈亏）、交易现金流经济成本（算真实回报）与 `reference_cost`（算止损与 Tier 目标价；对账完成前仅展示来源）。`除权新 reference_cost = (原 reference_cost - 每股现金分红) / (1 + 转增比例)`（入账时在 `batch.position_distributions` 按事件下标关联一次每股除权现金，含送转时挂 `adjustment`）。
- **资产观察（`account_observe`）**：核对清晰同账户截图的总资产与时序后，先调 `account_evidence` 存原图，再填 `observed_at` 与截图明确标出的带时区 `portfolio_value_as_of` 记录最新观察。
- **对账与成交入账（`account_submit`）**：按 [主 Skill](../../../../../skill/a-share/SKILL.md) 对照 `account_state`、`account_positions`、`account_events` 差异并核对分红（现金分红记 `dividend`、送转记 `adjustment`）。采集带时区 `occurred_at`（未单列费用按现金差额推算；股票卖出印花税自 `2023-08-28`（上海时间）起 0.5‰、此前 1‰，可选附决策 `report_id`），展示拟写入事件与期末快照（更正用原事件作废加替代流水），获用户明确确认后提交并复核 `posted` 回执。
- **开仓与政策基线**：按真实交割事实提交纯经济流水。框架和止损参数单独保存在持仓周期的分析历史中，后续论点、L3、预警与 Tier 修订继承已冻结的基线。分红核对成功且没有漏记时，推进该周期的核对日期。
- **周期分析更新（`account_cycle_analysis_update`）**：读取 `account_cycle_analysis_current` 填入 `expected_version`、证据哈希与原因，经用户确认后更新 `l3`、`thesis`（含 `l1`、`l2`、`rewrite_reason`、全量 `retire_l3_ids` 与完整 `new_l3`）、`alert`/`alert_open`（P3 流动性休克延迟确认后按工具 schema 提交含首次 `defer_started_at`、原第二档价格与市场快照的 `red / holding_deterioration` 预警，复评保持首次时间）或 `tier`。
