# 组合风险、定仓与账户操作

## 一、风险预算与卖出试算

- **超预算**（`risk_budget_exceeded`，`code=null` 为组合级）：冻结新增风险，用快照的 `principal`、`unrealized_gain` 与 `denominator_components` 归因，已跌破第二档的单列“已破线”。合计缺失时引用 `known_stop_risk_lower_bound`。调哪只、调多少由所有者决定。
- **分母**：`denominator_requires_review=true` 时先复核，再考虑新增风险。
- **卖出试算**：用户给定股票、股数和含税费用后，基于完整监控评估调 `policy_portfolio_scenario`。缺参数一次问全，账实冲突先对账。写明快照时点，保留原有缺口与 L3 状态。
- **停牌或交易状态未确认**（`suspended` 为 `true` 或 `null`，或 `quote.status` 异常）：只可估值，不能买卖或筹资。缺报价不等于停牌，没有可信估值时先补行情，不推算可交易股数。

## 二、集中度与定仓

集中度只提示或补核查，不改复核状态：

- **风格**：B 银行 + D 公用占股票总市值 ≥60%，置顶提醒。
- **单股**：第一大仓或单股权重 ≥25%，逐项列出止损来源、L3 状态和估值退出距离，缺项记缺口。继续加仓时说明为何值得更集中，分批只供参考。
- **行业**：快照 `account.concentration` 非空时，提示同业同源风险。
- **外需**：组合复盘、换仓、加仓或定仓且快照 `valuation_status` 为 `exact` 时，用 `research_report` 核对分地区收入。境外占比约 ≥30% 的持仓合计约占股票市值一半时，置顶“外需与地缘关税敞口集中”，按“变量 → 传导路径 → 持仓 → 正/负/中性 → 操作影响”说明，缺数据标未核实。

定仓与买入：

- **股数**：`policy_position_size` 返回 `max_shares` 与三档累计 `tranches`。“现在分批”立场带 `add_trigger` 时，`tranches` 和检查点供安排节奏参考，不是上限；一次买足须说明理由。已持仓的加仓不传 `framework`。
- **基准仓 `515800`** 是准现金：买个股先用账内现金，不足部分按最少可卖整手卖出基准仓补足。
- **不可交易板块**（`untradable_boards`）：保留研究，不进机会提示、换仓候选和定仓。
- **治理红线**：官方公告或监管文书证实控股股东或关联方非经营性占款、违规担保时，停止新增，存量列红色复核，官方确认清偿解除后恢复。新闻线索标“待核实”。
- **缺框架**（`DataGap(field="framework")`）：核对持仓周期并向所有者确认框架，经 `account_cycle_analysis_initialize` 建立基线后再刷新监控。

## 三、组合复盘

- **换仓比较**：用快照 `research` 的 `opportunity_costs`、`holdings`、`candidates`，列估值区间、三情景年化、卡片状态（待复核标“区间暂停解读”）、收盘日、风险占用和 `assumption`。
- 说“纯内需”前，先核对最新财报的分地区收入、外币敞口或境外子公司。

## 四、对账、入账与状态写入

写入前的凭证核对与用户确认按各写入工具的说明。

- **三种成本分开用**：券商截图成本核对截图盈亏，交易现金流成本算真实回报，`reference_cost` 算止损与涨幅提醒（对账完成前只展示来源）。
- **资产观察**（`account_observe`）：先存原图，再填 `observed_at` 与截图明确标出的带时区 `portfolio_value_as_of`。
- **成交入账**（`account_submit`）：
  - 已发生的真实成交经确认后照实入账，再刷新风险状态。
  - 先对照 `account_state`、`account_positions`、`account_events`，`occurred_at` 带时区，可附决策 `report_id`。
  - 现金分红记 `dividend`，送转记 `adjustment`。除权时在 `batch.position_distributions` 按事件下标填一次每股除权现金，含送转时挂在 `adjustment` 上，程序据此调整 `reference_cost`。
  - 更正用作废加替代流水，以 `posted` 回执为准。
  - 新开仓由程序按行业登记框架：回执的 `frameworks` 报给用户，`framework_pending` 按“缺框架”处理。
  - `policy_monitor` 的 `dividends` 列出疑似漏记的分红，核对券商流水后补记；核对日期由程序推进。
- **周期分析**（`account_cycle_analysis_update`）：
  - 以 `account_cycle_analysis_current` 的 `data.version` 作 `expected_version`，附证据哈希与原因，哪些须用户确认按工具说明。
  - 框架与止损参数在建仓时冻结，后续修订沿用。
  - P3 延迟确认后开 `red / holding_deterioration` 预警，`reason_code` 为 `price_stop2_liquidity_defer`，`evidence` 写 JSON 对象，含首次 `defer_started_at`（精确到分钟、带时区）、`original_price`、`original_stop_loss_20` 与 `market_snapshot`，复评时保持首次时间。
