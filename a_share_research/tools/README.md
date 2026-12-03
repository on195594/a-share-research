# 工具入口

`/mcp` 按调用授权开放工具；用 `ashare tools` 或 MCP `tools/list` 获取实际可见名称、输入输出 schema、读写属性与错误分类。[接入与授权](../../README.md#web-与-mcp-接入) · [CLI 配置与退出码](../../ops/README.md#cli-与退出码)

已授权 OAuth 凭据与 PAT 可使用研究、年度初筛、资金决定、扫描、订阅、公司与组合总览、账户和政策工具（远程 MCP 拒绝 `owner` 凭据）。业务权限、参数与结果类型由[注册表](registry.py)定义，进程内可用 `registry.invoke(context, name, arguments)` 走同一校验。

## Web 服务与就绪检查

进程、端口映射与两槽 worker 边界见[系统架构](../../ARCHITECTURE.md#进程双入口与调度边界)。`web` 提供 `/mcp`（资源地址 `PUBLIC_BASE_URL` + `/mcp`，Host 或可选 Origin 不符返回 421）；`/health` 查进程存活，`/ready` 只读核对 schema 版本、WAL、所需表列及旧 `research` 凭据均已撤销，返回 `database_ready`、`schema_version` 与 `in_flight`（失败返回 503，空库和恢复副本须先执行 `python -m a_share_research.db migrate`）。

每次工具调用按需开独立 `ro`/`rw` 连接，写入和采集共用 2 个并发名额（满额返回 `busy`）；公网 502、超时或回执丢失按原身份和 `request_id` 查回。每次 MCP 调用向 `docker logs a-share-research-web` 写一行 `mcp_call` JSON，含 `key_id`、工具名、结果码、耗时、回执字节数和错误提示前 200 字（不含参数与令牌）。

## 研究、订阅与扫描

| 工具 | 用法 |
|---|---|
| `research_search`、`research_methods` | 前者用 `q` 搜公司或报告（可选 `code`、`section`、`history`、`page`；`whole_library=true` 不按查询中的公司名收窄）；后者用 `query` 搜已审核方法卡，返回适用条件、来源和目录哈希。 |
| `research_cards`、`research_card`、`research_report` | 读卡片列表、单公司卡片或按 `report_id` 取报告（默认精简视图，`compact=false` 展开证据；报告附其追问与纠错任务 `followups`）。 |
| `research_reports`、`research_method`、`research_company_lookup` | 按六位 `code` 分页列该公司研究报告（新报告在前，默认只列盲研究，`include_holdings=true` 加列知仓报告）；按卡片编号 `card` 读一张方法卡全文；按代码或简称片段在巨潮目录查公司，重名返回候选。 |
| `capital_decision_request` | 可空参发起收盘资金决定；按绑定资金范围和实际收盘日复用任务，完成后回执含建议编号。 |
| `capital_recommendation` | 只读查询绑定账户范围最新收盘建议（或传 `recommendation_id`），与 Web 首页共用建议、可执行股数、裁决、方案扣费净值对照（`comparison`）、作者比较过而未采纳的方案及宿主重算金额（`alternatives`）、各方案共有的测算未知项（`unknowns`，方案特有项留在各方案的 `unknowns`）、回撤停买提示（`policy_notice`）及有效期口径；改变建议的 `simulation` 含交易腿状态、成交明细、最近收盘资产差额与冻结检查点，较新未完成任务附状态与失败原因。 |
| `research_request`、`research_feedback` | 研究提交六位 `code`、`request_id`，可附 `question`、`parent_report_id`、`holdings_context`；反馈提交 `report_id`、`location`、`text` 和 `request_id`。 |
| `research_status` | 按 `run_id` 或原凭据 `request_id` 二选一查回研究或价格参考任务；价格任务始终返回价格投影，完成后附 `price`；研究任务 `compact=false` 展开诊断与预算；排队中的任务附 `queue_ahead` 与 `queue_blockers`。 |
| `research_price_request`、`research_price` | 对已有报告的公司以 `code`、`request_id` 发起价格参考（编号按凭据隔离，同号异公司报冲突）；按 `code` 读最新价格参考的价位、收盘日、有效期与 `expired`。 |
| `research_queue`、`research_retry` | 读首页任务队列（排队、运行中、近期未重试失败及未闭环纠错核查）；按 `run_id` 重试已失败的研究、核查或价格参考，与网页重试共用同一新任务。 |
| `research_batch_list`、`research_batch`、`research_batch_request` | 倒序列出全部批次的日期、状态、基准日与名单，年度组为 Q20 与 S10，历史批次保留冻结名单；按 `batch_id` 读单个批次与区间收益，`compact=false` 展开冻结记录；以 `request_id` 手动受理本年度批次（编号按凭据隔离，本年度已有未失败批次时报冲突）。 |
| `capital_scores` | 读开户以来各资金决定的模拟记分明细、按期限累计的宿主及 AI 合计与单条建议本金加权均值，以及账本未匹配成交、已过期与有效期内未匹配执行腿（`owner_activity`）；未传 `nav_view` 时不另算重型 `account_nav`，`execution_basis_gap` 仅在 Web 净值页结合实际净值序列生成。 |
| `research_batch_annual_request`、`research_batch_annual_status` | 以 `year`（`YYYY`）自动受理上海当年批次或查询指定年度的最新批次。手动与自动建批共用年度窗口；窗口内自动复用已有未失败批次。状态包含盲研提交缺口，`compact=false` 展开 Q20、S10 名单。见[年度受理规则](../../docs/judgment-validation.md#年度批次受理)。 |
| `research_subscriptions`、`research_subscriptions_replace` | 读订阅及来源；传 `codes` 完整替换外部订阅，空列表清空。 |
| `research_scan_request`、`research_scan_read`、`research_scan_weekly` | 按原凭据与 `request_id` 提交或查回扫描；按 `scan_id` 读结果或近七日汇总，`compact=false` 展开。 |

`holdings_context=true` 提交知仓研究（受理时冻结目标公司持仓快照，规则见[知仓研究](../../docs/research.md#知仓研究)；纠错沿用原报告模式；卡片与检索只读盲研究）。提交研究或反馈后立即返回任务编号与进度页（Web 站点拼回执 `path`），稍后按原身份与编号查询；同号改内容报冲突。

## 账户凭证与对账

带 `account_id` 的工具默认使用 `account_source` 唯一绑定账本，显式传入须与之匹配。`account_current` 读已核对在仓代码、来源及 `policy_gaps`（待补 v0 政策框架或未初始化周期分析的新周期），`account_positions` 读成本和持仓周期，现金流只从期初累计。

1. **上传原件**：网页 `/account/evidence` 收 Multipart 文件（记录 `web-owner-proxy` 的 `key_id`），MCP `account_evidence` 收 `content_base64`（可选 `filename`、`label`），均限 20 MiB、按 SHA-256 去重存证；`account_evidence_recent` 倒序返回每哈希最近一次上传（`limit` 1–100，默认 10）。
2. **对账与入账**：`account_state` 读版本、现金、股数与容差。有完整原件时用 `account_submit` 提交预期版本、事件、证据哈希和期末券商快照；更正先用 `account_events` 查原事件号再提作废与替代事件。已并入现金的活期产品自动申赎不另记；实际派发收益用无证券代码的 `cash_income`（增现金和净值、不计外部入金、不关联周期）。仅不完整截图用 `account_observe` 记资产观察。观察与快照仅在原件给出估值时点时填 `portfolio_value_as_of`（带时区）；观察须有总资产且 `observed_at` 不早于估值时点；快照估值时点不得早于期初或本次有效事件且不得在未来。
3. **核查回执**：`data.status == "posted"` 表示成功入账（同输入返回原回执）；`missing_material`、`conflict` 或 `service_failure` 保留原投影，按 `account_receipt` 查回执。写入口在事务外 `precheck_all` + 事务内 `verify_checked` 的短事务保护见[系统架构](../../ARCHITECTURE.md#进程双入口与调度边界)。

`account_nav` 按绑定账本逐日即时计算单位净值：每日收盘总资产为账本持仓 × TuShare 不复权收盘价 + 账本现金（交易日当天分红送转即使晚于 15:00 也计入当日收盘）；单日收益按修正 Dietz（15:00:00 及之前算当日、之后算下一交易日，按剩余交易时段 09:30–11:30、13:00–15:00 占比计入分母，同时刻流水按入账顺序重放），清零期间净值不变，基准为 H00906.CSI 全收益。返回逐日 `days` 及开户以来（首日零资产为首个正资产收盘以来）、近1月、今年以来 `periods`；传 `start`/`end`（`YYYY-MM-DD`）另加指定区间（早于开户截到开户日且同起点标准窗只列一次，终点早于开户或起点晚于终点报错）。某日缺收盘价按 `suspend_d` 区分全天停牌（沿用前收）或未发布（截至前日并记 `gaps`）。收益率为小数，超额为百分点。

`research_company_overview` 与 `account_portfolio_overview` 对应 Web 总览；`account_research_coverage` 区分成交明确采用的报告（`stated_report_id`）与成交时可查的最近正式报告（`available_report_id`）。

## 成本、周期与分析

已配置成本期初的账本在入账事务中重建成本与周期。新开仓可在 `batch.position_entries` 按事件下标（字符串键）提供 `policy_identity` 与 `framework`；省略时照常建成本周期，但 v0 监控返回 409 指明待补公司与周期，`account_current` 与总览在 `policy_gaps`/缺口提示。开仓元数据只能随买入首次提供：已入账买入重复补填返回 `conflict`，须以 `void_event_ids` 作废重提完整流水。分红可通过 `batch.position_dividends` 指定 `cycle_id`（多周期或无活动周期时须绑定）；每股现金除权数用 `batch.position_distributions` 指定。

- `account_cycle_analysis_initialize` 传 `cycle_id` 与 `initialize`（`expected_account_version`、`evidence_hashes`，期初旧周期另传 `legacy_revision_id`），从空论点、待查状态开始。
- `account_cycle_analysis_current` / `account_cycle_analysis_history` 读最新分析及分页历史；`account_cycle_analysis_update` 以 `expected_version`、证据、原因与 `changes` 追加论点、L3、预警或 Tier（论点重写须覆盖原活动条件并与条件状态更新分批提交）。

采集子进程经 `read_only_db_session()` 只读打开主库并生成连接内临时表（见[系统架构](../../ARCHITECTURE.md#进程双入口与调度边界)）。开发副本中，`account.position_store.initialize` 与 `policy.v0.account_store.initialize` 绑定期初，可用 `POLICY_V0_ACCOUNT_SHADOW=账户编号` 与 `POLICY_V0_ANALYSIS_SHADOW=1` 读取只读投影；`a_share_research.tools.lifecycle.read(conn, principal, holding_id)` 为本机历史诊断重放函数。

## 政策登记与切换

`policy_current` 读激活编号、身份、参数与 `installed`；`policy_guide` 省略 `path` 列指南，按路径读对应版本；`policy_evaluation` 按 `evaluation_id` 查留存输入、结果与身份。

所有者在 Web 投资政策页调整风险预算、高点回落金额、滑点、不可交易板块与账户外策略现金：以当前参数为底登记新身份并按当前指针 CAS 启用（激活主体 `web:owner`，同一表单重复提交幂等）。其余登记与切换经本机 CLI 或发布工具（`DATA_DIR` 指向已迁移实例，激活主体 `local:deploy`，无须令牌；`risk_policy` 参数文件须属当前用户且无组/其他权限）：

```sh
python -m a_share_research.policy.registry register --parameters /private/effective-parameters.json
python -m a_share_research.policy.registry current
python -m a_share_research.policy.registry activate policy:IDENTITY \
  --expected-id 0 --request-id unique-local-decision --reason '切换依据'
```

`activate` 首次用 `--expected-id 0`，此后用当前激活编号；同号同内容幂等复用，同号异内容或编号过时拒绝。

## 定时运行与确认

| 工具 | 输入与回执 |
|---|---|
| `schedule_run` | 传 `job`、`slot` 受理或查回（上海时间：止损 `stop_alert` 用 5 分钟整点 `YYYY-MM-DDTHH:MM`，日报 `daily_brief`、扫描 `advisor_scan` 与资金决定 `capital_decide` 用日期，周报 `advisor_weekly` 用 `YYYY-Www`，年度初筛发起 `annual_submit` 用日期，月度对比 `benchmark` 用 `YYYY-MM`，年度初筛状态 `annual_status` 用 `YYYY-MM-DDTHH`）。 |
| `schedule_ack` | 传 `run_id` 确认本 grant 的 `ready` 回执，可重复确认。 |

扫描返回 `running` 与 `scan_id` 时按原时段轮询；就绪 `text` 为推送正文（空串静默），扫描/周报政策评估失败时保留已取得披露或周报内容。采集失败返回 `failed`、`error_code` 与脱敏 `error`，重试原时段重评。资金决定 `ready` 含快槽 `result.task_id`，脚本静默确认。送达与重试预算见[宿主与 Hermes 手册](../../ops/README.md#定时运行确认与记分预算)。

## 服务端监控与测算

先用 `policy_current` 取 `expected_activation_id`，每次新观察用新 `request_id`。服务隔离采集（限时 25 秒，监控、日报与基准使用 Web `.env` 行情配置），采集后复核凭据、政策与账户来源再原子追加评估。阅读评估时须核对实际时点与缺口。

| 工具 | 输入或结果 |
|---|---|
| `policy_monitor` | 保存持仓、资产观察、研究卡片、行情与监控判断。 |
| `policy_holdings_check` | 保存逐仓检查、P3 流动性延期证据与复核期限，列逐项缺口。 |
| `policy_position_size` | 附 `monitor_evaluation_id` 与 `proposal`（代码、价格、框架、可选现金）试算仓位。 |
| `policy_portfolio_scenario` | 附 `monitor_evaluation_id` 与 `proposal`（`sales` 股数、`fees`、可选现金）返回静态卖出情景。 |

仓位与情景工具复核父监控回执与当前来源、沿用快照价格与分母；账户或政策变化后须重采监控。

### 交互式评估的政策切换与重试

采集按原凭据与 `request_id` 查回执（同号同内容复用，异内容 `conflict`）；只有确定原请求未写且生效指针已变才返回 `policy_activation_changed`。CLI 退出码见[宿主与 Hermes 手册](../../ops/README.md#cli-与退出码)。
