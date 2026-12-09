# 系统架构

Web 承载网页与 `/mcp` 双入口，与快慢双 worker 共用单一 SQLite WAL 账本：Web 进程内完成鉴权、取证、政策评估与账户入账，研究与价格任务经共享 `service` 受理；worker 采集材料、启动 `agent-runner` 子进程执行模型推理并原子发布成果。产品目标见 [DESIGN.md](DESIGN.md)，研究规范见 [docs/research.md](docs/research.md)，开发授权见 [AGENTS.md](AGENTS.md)。

## 资金决定回路

模型提出资金建议，宿主裁决可行性并模拟结果。真实交易由所有者执行，成交经凭证核实后另行记入账户账本。

1. **冻结输入**：宿主在收盘后按同一账本版本取得持仓与账内现金，冻结生效政策、板块权限和研究证据引用。持仓按目标交易日的有效收盘报价估值。仅当报价缺失时，才回溯截至该日最近的不复权日线收盘价，并将该持仓按停牌处理，可卖股数为零、禁止买入。已有报价无效或回溯取不到价格时，快照失败。持仓市值加账内现金构成账内资产；政策确认的账户外策略现金（`off_account_strategy_cash`）仅计入风险分母。
2. **提案与盲研**：`capital_decide` 根据脱敏快照、研究卡和政策约束，比较不动、仅卖留现、换仓及现金买入的扣费后风险与收益。不动也是完整方案。模型可用 `evaluate_legs` 试算，再用 `submit_proposal` 提交对全部持仓的决定。模型可为至多两家本次持仓或候选选取卡片上的证据缺口或预设公开问题。宿主保存建议时把公司与问题排入慢槽盲研队列，账户状态留在资金决定侧。
3. **裁决与筹资**：新开仓须在[同期盲研就绪名单](docs/judgment-validation.md#同期盲研与开仓就绪)内。材料的 `opening.framework` 由 `infer_framework` 按 TuShare 行业缓存确定，用于计算开仓止损；缺少已确认框架时可补证，不能建议新开仓。持仓的估值退出、Tier 和加仓规则另由 `valuation_framework` 确定，例如化学制药用 C 档止损、A 通用估值。宿主按板块权限、停牌、整手、滑点与税费裁决主提案，另算至多四个备选供比较。交易所 ETF 免印花税和过户费。T+1 限制可卖股数；次日开盘先卖后买，净卖款可在同一开盘用于买入。需动用中证 800 ETF（`515800`）补足现金时，试算、主提案与备选均须显式列出所需的最少整手卖出量。
4. **风险预算**：`515800` 市值计入分母，止损风险为零。事前方案比较对动用的基准仓和现金均按 0% 收益估算。宿主对单股止损预算已超限的持仓给出参考减仓股数。回撤达到 `drawdown_halt_amount` 即停买；新增个股买入还须满足单股及组合止损上限。档位与算法见[政策规则](a_share_research/policy/v0/RULES.md)、[风险参数](a_share_research/policy/v0/risk_policy.py)和[交易腿裁决](a_share_research/policy/v0/portfolio_scenario.py)。
5. **保存与再决定**：完整建议快照（含资金范围、政策身份与证据引用）、提案与裁决在同一事务内保存。按 `request_id` 幂等保存，首次请求键为 `capital:<资金范围>:<收盘日>`，排队中、运行中和失败重试均复用原键。既有建议完成后，若其快照之后有新账户批次正式入账，同日再次请求才使用 `capital:<资金范围>#v<账本版本>:<收盘日>`。补证完成不修改原建议，也不触发同日重算；补证结果可由后续决定选入材料。
6. **事后记分**：`worker-fast` 取同一资金范围、同一收盘日的最新建议，仅对决定改变资金去向且主提案有可执行交易腿的建议做双路径模拟。「采纳」在有效期内尝试执行这些交易，「维持原状」跳过建议交易。两条路径都执行止损，按相同时点处理外部出入金，以实际行情估值并计入交易滑点与税费。两者均用可用闲资买入基准 ETF；采纳路径为每项变动按已成交净卖款和待买金额的较大值预留现金，因此仅卖留现的净卖款保留为现金。

   采纳路径首笔**建议交易模拟成交**后，满 3、6（主）、12 个月的首个交易日分别冻结两条路径的资产差额。不动、交易腿全被拒或始终未成交的建议均无这些检查点。新建议不生成个股等权池对照，只有已冻结比较名单的历史买入腿沿用原名单。见[建议账本](a_share_research/capital_recommendations.py)、[模拟](a_share_research/capital_simulation.py)与[记分](a_share_research/capital_scoring.py)。

## 能力与状态归属

包内依赖单向遵循 `policy → account → core`，研究模块共用 `core/` 取数与计算。

| 模块 | 职责与状态归属 |
|---|---|
| `core/`、`market.py`、`sources.py`、`conditions.py`、`companies.py`、`industry.py`、`price.py`、`consensus_backfill.py` | TuShare Provider、行情与宏观网关、公告与卖方预测采集、公司目录与行业分类、代码规范化（[`stock_codes.py`](a_share_research/stock_codes.py)）与确定性计算。 |
| `capital_*.py` | 冻结账户与行情快照、组装候选材料、通过 `capital_decide` 收集模型提案并由宿主裁决，维护建议账本与双路径模拟记分。 |
| `screening*.py`、`batches.py`、`event_discovery.py`、`ready_set.py`、`candidates.py`、`backtest.py`、`validation.py`、`judgment_scoring.py`、`hypotheses.py`、`forecasts.py`、`stance.py`、`agenda.py`、`zones.py` | 年度双组初筛、机械基线跟踪、慢槽事件驱动发现、同期双盲研就绪判定、候选库、历史回测与 V0–V5/A3 前瞻记分。 |
| `research.py`、`research_mcp.py`、`research_tools.py`、`runner_process.py`、`material.py`、`evidence.py`、`report.py`、`valuation.py`、`scans.py`、`disclosure_checks.py`、`prompts.py`、`drafts.py`、`checking.py`、`reviewing.py`、`contract.py`、`model_profile.py`、`eval_report.py` | 冻结研究身份、契约与模型配置、采集研究材料与证据、披露扫描与核对、承载父侧 stdio MCP 并启动 runner、渲染 `prompts/` 模板、原子合并补丁、机械核验引文算式与跨轮复核决议。 |
| `agent-runner/` | Node 24 TypeScript 子进程，加载宿主 `pi` `ModelRuntime` 按阶段分配 `author`、`reviewer` 的模型、工具与调用上限，对话保存在子进程内存。普通研究从 `explore` 提交初稿，重放从 `compose` 提交。两者均先机械核验，退稿可直接进 `repair`，通过后进 `review`；`review_rounds` 只计实际独立复核次数。资金决定单用 `capital_decide` 阶段。 |
| `account/`、`overview.py`、`reading.py` | 凭证存储、账本事件、资产观察、对账回执、即时修正 Dietz 净值（`core/account_nav.py`）、周期分析（在仓论点、`L3` 论点失效条件、预警与 `Tier` 盈利分批减仓阶梯）及公司/组合/报告检索视图。 |
| `policy/`、`gate.py` | 政策版本、激活记录与评估回执；`policy/v0/` 维护规则索引 [`RULES.md`](a_share_research/policy/v0/RULES.md) 与监控指南 `guide/`，政策身份（schema 3）绑定 `RULES.md`、`guide/`（含 `.json` 决策表）与参数；`gate.py` 提供严格规范 JSON 编码与哈希。 |
| `web.py`、`web_account.py`、`oauth.py`、`oauth_store.py`、`api_keys.py`、`login_token.py`、`charts.py`、`template_filters.py`、`worker.py`、`service.py`、`db.py`、`deploy.py`、`backup.py`、`integrity.py` | Web HTML/OAuth/PAT 鉴权与页面渲染、快慢双槽 worker 调度、共享 `service` 受理、SQLite 迁移、备份/完整性巡检与发布脚本。 |
| `tools/`、`skill/a-share/`、`skill_bundle.py`、`ops/` | 统一工具注册表、权限控制与 `scheduled_runs` 定时服务；构建分发外部 Skill、客户端配置包与 Hermes 调度脚本。 |

## 进程、双入口与调度边界

面向 2 vCPU / 11 GiB 单机采用单镜像三进程架构，核心网页业务操作在 `/mcp` 暴露同源服务工具（回执带 Web `path`；候选库等网页聚合视图除外），仅浏览器登录/OAuth 授权管理、模型热切换页与政策登记激活留在本地或专属入口：

1. **三进程拓扑**：
   - **`web`（容器 `a-share-research-web`，8620，宿主映射 8620 与 cron 回环 8621）**：同端口提供 HTML、OAuth 2.1 与 Streamable HTTP `/mcp`（校验 `PUBLIC_BASE_URL` Host/Origin，按工具读写属性开独立 `ro`/`rw` 连接，写入与采集经 `Gate` 共享 2 个并发槽位）。
   - **慢槽 `worker`（容器 `a-share-research-worker`，`--lane slow`）**：挂载宿主 `/home/lin/.pi`，串行执行单股深研、披露扫描、每周判断记分、年度批次、空闲 `report_rc` 卖方预测补取、年度池盈利拐点发现及收盘后近门槛候选补盲研，隔离 PDF 重解析与快槽任务。PDF 缓存未命中时全机单并发提取。
   - **快槽 `worker-fast`（容器 `a-share-research-worker-fast`，`--lane fast`）**：挂载同一宿主 `pi` 目录，推进收盘资金决定、双路径模拟记分与短期价格参考；后台轮询对相同输入的记分失败冷却 15 分钟，处理完资金决定任务会强制检查记分。追补期间新任务排队等候。
2. **鉴权与审计主体**：GitHub 所有者网页会话 8 小时有效（支持 30 天设备记忆，`login_token` 另可签发 ≤15 分钟 `readonly.` 验收会话）；外部 MCP 仅接受 `assistant` 角色凭据（OAuth 2.1 + PKCE S256 或独立 PAT，按 `key_id`/`grant_id` 审计、撤销与定时去重，令牌仅存哈希）。网页账户写入经进程内 `web-owner-proxy` 审计；政策激活经本机 CLI/发布工具记 `local:deploy`，网页参数微调按 CAS 登记激活记 `web:owner`。
3. **短事务凭证校验与只读政策投影**：凭证目录仅限服务 uid 写入，入账前在写锁外经 `precheck_all` 计算 SHA-256 并记录文件描述符身份，写事务内由 `verify_checked` 防符号链接复核身份。买入缺开仓框架仍照常建周期、记股数和成本，缺口列入 `policy_gaps`。v0 监控因此返回 409 时，按回执作废原买入流水，带 `policy_identity` 和 `framework` 重提同一成交；若同一成交时刻已有后续加仓，一并作废并按原顺序重提。MCP `policy_monitor`、`policy_holdings_check` 及定时 `stop_alert`、`daily_brief`、`benchmark` 在取数阶段各用独立只读连接和连接私有临时表，网络取数期间不持写锁。调用方最多等待 25 秒，两个 MCP 工具成功评估后均写入回执。

## 行情网关与 TuShare Provider

`a_share_research.core.providers` 统一返回 `MarketDataResult`（按构造参数、`TUSHARE_TOKEN` 取凭据，共享进程级 180 次/分钟限流器，连接/超时重试一次，错误码见 [`market_data.py`](a_share_research/core/market_data.py)，凭据脱敏见 [`tushare_common.py`](a_share_research/core/providers/tushare_common.py)）。新增业务取数经 [`market.py`](a_share_research/market.py) 复用网关缓存与校验。[分层测试](tests/test_layering.py) 限定网关外六个模块的 Provider 导入，白名单只减不增。[`sources.py`](a_share_research/sources.py) 的财务与分红直接取数，绕过网关响应缓存；`research.py` 只导入异常类型。

- **行业、日线与日历**：行业映射默认缓存 30 天（容器内固定落 `DATA_DIR/.cache/a_stock_lib/tushare_industry_map.json`）；历史行情按接口参数缓存、当日及未来截止实时回源（申万成分等条件类接口按当日快照键缓存，详见 `market.py`）。Provider 的全天停牌记录仅取 `suspend_type=S` 且 `suspend_timing` 为空的行；开闭市与净值基准缺口以上交所 `trade_cal` 为准；`fetch_close_price` 回溯 10 个自然日内最近收盘（非目标日标 `NEAREST_AVAILABLE_PRICE`）；资金快照缺报价时另按上文持仓规则回溯。
- **财务、估值、分红与宏观**：三大报表（[`tushare_financials.py`](a_share_research/core/providers/tushare_financials.py)）`source_as_of` 优先取 `f_ann_date`，利润表按显式 `INCOME_FIELDS` 取数；`fina_mainbz`（`type='D'`）按已公告人民币去重原表预载；`stock_basic` 实控人性质作静态参考；分红生效日优先取 `imp_ann_date`。宏观序列（[`conditions.MACRO`](a_share_research/conditions.py)）按月末最后观测日采样 `us_tycr`（美债 2Y/10Y）与 `fx_daily`（`USDCNH.FXCM`，按 `tick_qty > 1` 过滤 FXCM 周五单笔重复残行，保留周六当周真实收盘行）。

## 研究与模型调用

- **冻结身份与父子管道 stdio MCP**：[`runner_process.py`](a_share_research/runner_process.py) 在 Python 父进程内承载内存级 MCP 服务端，通过匿名管道连接 `node agent-runner/main.ts` 子进程。父进程在内存冻结生效配置，默认将仓库 [`model_profile.json`](a_share_research/model_profile.json) 路径传给 runner，仅在 `DATA_DIR/models.json` 覆写改变有效配置字节时传临时文件。`research.execute` 在启动 runner 前保存材料快照与运行身份，包括判断契约、两类角色配置、`profile_sha256` 和有效调用上限（校验 `research://run/context`）；`capital_decide.tick` 先将任务置为 `running`、冻结内存生效配置档并准备快照材料，校验 `(资金范围, 收盘日)` 未漂移后启动 runner（校验 `capital://task/context`），提案提交成功时在同一事务落库冻结建议快照。
- **服务端提示缓存与容错**：研究 `*_system.j2` 保持零动态变量，与工具声明组成静态 `SystemMessage` 并按 `{ system, tools }` 生成 `sessionId` 跨公司共享缓存；动态材料与 schema 放入用户消息。工具调用响应截断时各阶段享有一次回退重发机会；`--replay` 按原任务材料哈希从 `compose` 阶段重跑成文与复核。

## 状态与定时运行边界

- **证据、提示还原与巡检**：证据保留未舍入 `exact_values`，PDF 按哈希存储并绑定提取器版本缓存页文，静态构建产物（代码、提示词模板、方法卡与政策指南）统一按镜像 `GIT_COMMIT`（`code_commit`）溯源，调用记录经 `prompt_blocks` 共享块与增量链精确还原全文；`integrity.py` 在线只读核查全库 JSON、写幂等请求哈希、外键、提示还原链与 `pdf/`、`account-evidence/` 原件。
- **定时服务端账本（`scheduled_runs`）**：按 `(principal_key_id, job, slot)` 唯一记录评估结果、正文与 `acked` 确认状态，止损档位、建仓机会与年度初筛异常按已确认记录去重，宿主脚本保持无状态薄封装。

## 数据层与迁移治理

- **标识、布局与选样常量**：带股票代码的表以六位数字 `company_key` 关联公司（含 `code` 表按需设生成列，`account_journal` 与 `account_analysis_history` 等为普通 `TEXT` 列；查询前调 [`stock_codes.normalize_key`](a_share_research/stock_codes.py)）；重构核心表（`runs`、`reports`、`calls`）将大字段（`request`/`identity`/`material`/`body`/`response`/`prompt`）置表尾以避免元数据扫描读取溢出页（`prices` 与 `account_analysis_history` 除外）；核心活跃表 `runs`、`reports`、`api_keys`、`policy_activations`、`policy_evaluations`、`capital_recommendations`（及 `ACCOUNT_TABLES` 中部分历史账户表）主键使用 `AUTOINCREMENT`。通用查询复用 `db.RESEARCH_ORIGINAL`（排除反馈与 `replay_of` 重放）、`db.FORMAL_REPORT` / `db.BLIND_FORMAL_REPORT` 与独立盲研材料隔离谓词 `db.isolated_blind_material_sql()`，冻结判断的选样与记分判据见[判断验证规范](docs/judgment-validation.md#判断记分与稳定性)，选样实现见 [`validation.py`](a_share_research/validation.py)。
- **可重入迁移与恢复校准**：`db.migrate()` 只升不降，在事务内逐版升级并更新 `user_version`；schema 递增后旧镜像不能直接打开新库，跨版本回退须使用兼容备份在目标旧镜像内执行 `migrate` 切回 WAL，按现库 `sqlite_sequence` 抬齐全部活跃自增表高水位并核实账本报告引用后切换 `DATA_DIR`（完整操作规程单源见 [README 故障恢复与跨版本回退](README.md#故障恢复与跨版本回退)）。全库 `PRAGMA integrity_check`、外键及原件巡检由 [`integrity.py`](a_share_research/integrity.py) 承担，回退镜像兼容在发版前用生产副本预演验证。
