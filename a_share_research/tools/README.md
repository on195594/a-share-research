# 工具入口

`/mcp` 按调用授权开放工具。用 `ashare tools` 或 MCP 的 `tools/list` 获取实际可见的名称、输入输出 schema、读写属性与错误分类。[接入与授权](../../README.md#web-与-mcp-接入) · [CLI 配置与退出码](../../ops/clients/README.md#cli-与本机-cron)

已授权的 OAuth 凭据和 PAT 均可使用研究、月批、资金决定、扫描、订阅、公司与组合总览、账户和政策工具。远程 MCP 拒绝 `owner` 凭据。调用的业务权限、参数与结果类型由[注册表](registry.py)定义，进程内可用 `registry.invoke(context, name, arguments)` 走同一套校验。

## Web 服务与就绪检查

`web` 在同一进程提供 `/mcp` 与网页，MCP 资源地址为 `PUBLIC_BASE_URL` 加 `/mcp`。公网 Host 和可选 Origin 须与资源地址相符，不匹配时 `/mcp` 返回 421。生产宿主的 `127.0.0.1:8620` 和兼容端口 `127.0.0.1:8621` 都映射到 Web 的 8620。本机开发设置 `PUBLIC_BASE_URL=http://127.0.0.1:8610`，从同一端口联调各入口。[运行命令](../../README.md#运行)

`/health` 检查进程存活，`/ready` 以只读方式核对 schema 版本、WAL、所需表列以及旧 `research` 凭据是否均已撤销，返回 `database_ready`、`schema_version` 和 `in_flight`。缺库或其他检查失败返回 503。空库和恢复副本须先运行 `python -m a_share_research.db migrate`。

每个工具请求按需独立打开只读或可写连接，写入和采集共用两个并发名额，名额用尽返回 `busy`。重启期间遇到公网 502、超时或回执丢失，按原身份和请求编号查回结果。同一数据目录中的慢槽 `worker` 和快槽 `worker-fast` 执行后台任务。[发布与恢复](../../README.md#发布与政策激活)

每次 MCP 工具调用向 `docker logs a-share-research-web` 写一行 `mcp_call` JSON，含凭据 `key_id`（对应 `api_keys` 表）、工具名、结果码、耗时、回执字节数和错误提示前 200 字，不含参数与令牌。

## 研究、订阅与扫描

| 工具 | 用法 |
|---|---|
| `research_search`、`research_methods` | 前者用 `q` 搜公司或报告，可选 `code`、`section`、`history`、`page`。后者用 `query` 搜已审核方法卡，返回适用条件、来源和目录哈希。 |
| `research_cards`、`research_card`、`research_report` | 读取卡片列表、单公司卡片或按 `report_id` 取报告。报告默认为精简视图，`compact=false` 展开证据。 |
| `capital_decision_request` | 可空参发起收盘资金决定。按绑定资金范围和实际收盘日复用任务，完成后回执含建议编号。 |
| `capital_recommendation` | 只读查询绑定账户范围的最新收盘建议，可传 `recommendation_id` 读取指定建议。与 Web 首页共用建议、可执行股数、裁决及有效期口径。改变建议的 `simulation` 提供交易腿状态、成交明细、最近收盘资产差额与已冻结的检查点。较新的未完成任务附状态与失败原因。 |
| `research_request`、`research_feedback` | 研究提交六位 `code`、`request_id`，可附 `question`、`parent_report_id`、`holdings_context`。反馈提交 `report_id`、`location`、`text` 和 `request_id`。 |
| `research_status` | 按 `run_id` 或原凭据的 `request_id` 二选一找回任务；`compact=false` 展开诊断与预算。 |
| `research_batch_monthly_request`、`research_batch_monthly_status` | 以 `month`（YYYY-MM）提交上海当月批次或查询指定月状态；查询可用 `compact=false` 展开 Q20、Q5、S10、SQ3 名单。 |
| `research_subscriptions`、`research_subscriptions_replace` | 读取订阅及来源；传 `codes` 完整替换外部订阅，空列表清空外部订阅。 |
| `research_scan_request`、`research_scan_read`、`research_scan_weekly` | 按原凭据与 `request_id` 提交或找回扫描；按 `scan_id` 读结果或取近七日汇总，可用 `compact=false` 展开。 |

`holdings_context=true` 提交知仓研究：受理时冻结目标公司持仓快照，规则见[知仓研究](../../docs/research.md#知仓研究)。纠错沿用原报告的输入模式。卡片和检索只读盲研究。

提交研究或反馈后，立即给用户任务编号与进度页（Web 站点加回执的 `path`）。任务由慢槽执行，用户再次询问时查询进度。响应丢失先以原身份和原编号找回；同号改内容会冲突。

## 账户凭证与对账

带 `account_id` 的工具默认使用 `account_source` 唯一绑定的账本；显式传入须与绑定一致。`account_current` 读取已核对的在仓代码、来源及 `policy_gaps`（待补 v0 政策框架或尚未初始化周期分析的新周期），`account_positions` 读取成本和持仓周期，现金流只从期初累计。

1. 上传原件。网页 `/account/evidence` 接收 Multipart 文件，分块核对长度和 SHA-256 并在 Web 进程内存证，使用 `web-owner-proxy` 的 `key_id` 记录来源。MCP 的 `account_evidence` 接受 `content_base64`，可带 `filename` 和 `label`。两入口的原件均限每份 20 MiB。服务按 SHA-256 保存内容，每次上传都记录来源。`account_evidence_recent` 倒序返回近期凭证，每个哈希取最近一次上传记录，`limit` 为 1–100，默认 10。
2. 用 `account_state` 读取版本、现金、股数和容差。有完整原件时用 `account_submit` 提交预期版本、事件、证据哈希和期末券商快照。更正时用 `account_events` 查原事件编号，提交作废与替代事件。已并入现金的活期产品自动申赎不另记；实际派发的收益用无证券代码的 `cash_income`，增加现金和净值，不计外部入金，也不关联持仓周期。仅有不完整截图时用 `account_observe` 保存资产观察。
3. 读取 `data.status`。只有 `posted` 表示成功入账；`missing_material`、`conflict` 或 `service_failure` 保留原交易投影。通过 `account_receipt` 按回执编号核查。成功批次的相同输入返回原回执。Web 表单写入也记录实际授权的 `key_id`。

入账、期初、资产观察和周期分析写入前，`precheck_all` 在事务外逐个校验去重后的凭证哈希，从读取原件的同一文件描述符记录设备、inode、大小、修改时间、状态变更时间和模式。预检错误保留到原有校验位置。写事务内 `verify_checked` 逐级安全打开凭证目录，禁止跟随符号链接，复核文件类型、属主、权限、大小及上述六项身份。身份一致时免读原件，身份变化且仍合规时重新计算 SHA-256。批次先鉴权、确认已开账并查找原成功回执，再核对材料。凭证缺失或损坏时保存 `missing_material` 回执，材料齐全才检查版本。

观察和快照只有在原件给出估值时点时才填 `portfolio_value_as_of`（完整、带时区的时间）。观察须有总资产，`observed_at` 不早于估值时点。快照的估值时点不得早于期初或本次有效事件，不得在未来。

`account_nav` 按绑定账本逐日计算单位净值，无需选择估值或声明资金流水。每个交易日收盘的总资产为账本持仓乘以 TuShare 不复权收盘价再加账本现金；分红与送转记在交易日当天的，即使晚于 15:00 也计入当日收盘。单日收益按修正 Dietz：转入转出计入上一收盘之后、本收盘及之前（15:00:00 及之前算当日，之后算下一交易日），并按发生时刻之后剩余的交易时段占比（09:30–11:30、13:00–15:00，开盘前为 1、收盘为 0）计入收益分母，同一时刻的流水按入账顺序重放。账户清零期间净值保持不变。基准为服务端采集的 H00906.CSI 全收益。返回逐日 `days`，以及开户以来（首日零资产时为“首个正资产收盘以来”）、近1月、今年以来的 `periods`；传 `start`/`end`（`YYYY-MM-DD`）另加“指定区间”，取各自当日或之前最近的收盘，起点早于开户时截到开户日（结果的 `start` 为实际起点，起点相同的标准窗口只列一次），终点早于开户或起点晚于终点时报错。持仓某日没有收盘价时，按 TuShare `suspend_d` 区分：全天停牌沿用前收盘，否则视为未发布，序列截至此前一个交易日并在 `gaps` 说明。收益率为小数，超额为百分点。

`research_company_overview` 与 `account_portfolio_overview` 对应 Web 的公司与组合总览，返回已有评估、当前持仓周期、研究与公告复核和相应的缺口。通过 `account_research_coverage` 可区分成交明确采用的报告（`stated_report_id`）与成交时可查的最近正式报告（`available_report_id`）。

## 成本、周期与分析

已配置成本期初的账本在入账事务中同时重建成本及周期。新开仓可在 `batch.position_entries` 中按本批事件下标（字符串键）提供 `policy_identity` 与对应参数版本的 `framework`；省略时照常建立成本周期，但 v0 监控（`policy_monitor` 及派生评估）返回 409 并指明待补的公司与周期，`account_current` 与总览照常返回持仓并在 `policy_gaps`/缺口中提示。开仓元数据只能随买入首次入账提供：已入账的买入重复提交时补填或修改 `position_entries` 返回 `conflict`，须以 `void_event_ids` 作废原买入并在同批重提完整流水。分红可通过 `batch.position_dividends` 指定 `cycle_id`，有多个周期或没有活动周期时须明确绑定。每股现金除权数用 `batch.position_distributions` 指定，与实际分红到账金额分别提供。

- `account_cycle_analysis_initialize` 接收 `cycle_id` 及 `initialize` 对象。对象内提供 `expected_account_version` 与 `evidence_hashes`，期初导入的旧周期还须提供当前的 `legacy_revision_id`。新周期从空论点、待查状态开始。
- `account_cycle_analysis_current`、`account_cycle_analysis_history` 按账户和周期读取最新分析及分页历史。`account_cycle_analysis_update` 以分析版本 `expected_version`、证据、原因和 `changes` 追加论点、L3、预警或 Tier 变更。论点重写须覆盖原活动条件，并与条件状态更新分批提交。已关闭或失效的周期保留历史。

采集子进程的 `read_only_db_session()` 以 `mode=ro` 打开主库，按需调用 `account_store.install()` 生成连接内的持仓与事件临时表，启用周期分析时再加载 `analysis_projection.py`。全程以只读连接执行，不持有主库写锁（实测耗时见[实施计划](../../docs/implementation-plan.md#固定里程碑)）。

开发副本中，`account.position_store.initialize` 与 `policy.v0.account_store.initialize` 分别在首笔金融事件前绑定成本期初与 v0 政策期初。用 `POLICY_V0_ACCOUNT_SHADOW=账户编号` 在只读连接内读取 v0 形状的持仓、事件投影，可联用 `POLICY_V0_ANALYSIS_SHADOW=1` 读取周期分析。`a_share_research.tools.lifecycle.read(conn, principal, holding_id)` 是本机历史诊断函数，按原始日期和事件编号重放，返回成本、盈亏差异或资料缺口。

## 政策登记与切换

`policy_current` 读取激活编号、身份、参数和 `installed` 状态。`policy_guide` 省略 `path` 可列出指南，再按返回路径读取该版本。`policy_evaluation` 按 `evaluation_id` 查询留存的输入、结果和身份。

登记与切换仅经本机 CLI 或发布工具。用 `DATA_DIR` 指向已迁移实例，本机数据库访问权限即为授权，激活主体记为 `local:deploy`，命令无须令牌。登记使用已解析的实际参数 `risk_policy`，输入文件须属当前用户且无组和其他用户权限。

```sh
python -m a_share_research.policy.registry register --parameters /private/effective-parameters.json
python -m a_share_research.policy.registry current
python -m a_share_research.policy.registry activate policy:IDENTITY \
  --expected-id 0 --request-id unique-local-decision --reason '切换依据'
```

`register` 保存身份。`activate` 首次用 `--expected-id 0`，此后使用当前激活编号。实装版本、参数有效期和账户范围须匹配；同一请求编号与内容复用原激活记录，同号改内容或预期编号过时会被拒绝。

## 定时运行与确认

定时任务使用以下两个工具。服务端按 grant 编号保存运行记录。

| 工具 | 输入与回执 |
|---|---|
| `schedule_run` | 传 `job`、`slot` 受理或查回本时段。上海时间格式为止损 `stop_alert` 用 5 分钟整点 `YYYY-MM-DDTHH:MM`，日报 `daily_brief`、扫描 `advisor_scan` 与资金决定 `capital_decide` 用日期，周报 `advisor_weekly` 用 ISO 周 `YYYY-Www`，月度对比 `benchmark` 与月批发起 `monthly_submit` 用月份 `YYYY-MM`，月批状态 `monthly_status` 用整点 `YYYY-MM-DDTHH`。 |
| `schedule_ack` | 传 `run_id` 确认本 grant 已输出的 `ready` 回执。成功返回 `acked`，同一编号可重复确认。 |

顾问扫描返回 `running` 与 `scan_id` 时，按原时段轮询。就绪行的 `text` 是最终推送正文，空串表示本时段静默。扫描或周报的政策评估失败时，`text` 保留已取得的披露或周报内容。采集失败返回 `failed`、`error_code` 与脱敏的 `error`，重试原时段会重新评估。服务用当时的生效激活编号保存政策评估和关联编号。过期与送达语义见 [Hermes 手册](../../ops/hermes/README.md)。

资金决定的 `ready` 表示服务已受理，`result.task_id` 指向快槽任务。脚本静默确认受理回执，快槽串行完成建议冻结。

## 服务端监控与测算

先用 `policy_current` 取得 `expected_activation_id`，每次新观察提供新的 `request_id`。服务从核实的来源采集并保存输入，采集后重新核对凭据、政策和账户来源，再原子追加评估。生产来源为明确绑定的账本。采集子进程限时 25 秒；监控、日报和基准使用 Web 进程从 `.env` 读取的行情配置。阅读评估时须同时查看实际时点和缺口。

| 工具 | 输入或结果 |
|---|---|
| `policy_monitor` | 保存持仓、资产观察、研究卡片、行情与监控判断。 |
| `policy_holdings_check` | 保存逐仓检查、P3 流动性延期证据与复核期限。读取逐项缺口判断资料是否齐全。 |
| `policy_position_size` | 附 `monitor_evaluation_id` 与 `proposal`（代码、价格、框架、可选现金），基于既有监控快照试算仓位。 |
| `policy_portfolio_scenario` | 附 `monitor_evaluation_id` 与 `proposal`，明确 `sales` 股数、`fees` 和可选现金，返回静态卖出情景。 |

仓位和情景工具核对父监控回执与当前来源，使用快照中的价格与分母。账户或政策变化后，应重新采集监控再测算。调用者提供的价格、股数及费用是测算条件。

### 交互式评估的政策切换与重试

采集先按原凭据和 `request_id` 查找回执。已有相同请求返回原结果；同号不同内容为 `conflict`。只有确定原请求未写入且原生效指针确已变化时，才返回 `policy_activation_changed`。一般身份、权限与账户来源冲突须按各自错误处理。

CLI 的退出码与恢复策略见[客户端手册](../../ops/clients/README.md#cli-与本机-cron)；定时任务由服务端处理政策切换后的重新受理。
