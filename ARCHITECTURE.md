# 系统架构

Web 承载网页与 `/mcp` 双入口，与快慢双 worker 共用单一 SQLite WAL 账本：Web 进程内完成鉴权、取证、政策评估与账户入账，研究任务经共享 `service` 受理；worker 采集材料、启动 `agent-runner` 子进程执行模型推理并原子发布成果。产品目标见 [DESIGN.md](DESIGN.md)，研究规范见 [docs/research.md](docs/research.md)，开发授权见 [AGENTS.md](AGENTS.md)。

## 投资决策的判断归属

以下约束用于设计和审查新增或修改的路径。下游可以组合已有结论，但不再独立解释同一条规则。当前实现与约束的差异及验收进度只记在[实施计划](docs/implementation-plan.md#交付状态)。

| 业务问题 | 判断归属 | 消费边界 |
|---|---|---|
| 账户发生了什么，监控现在还适用吗 | 账本提供流水、持仓与周期事实；政策层统一核对账户水位、政策身份和激活记录 | 按 ID 追溯历史与取当前提醒分开；页面、MCP 和资金快照不各挑一组版本字段 |
| 研究证据允许考虑什么 | `stance` 给单卡门槛，`ready_set` 判断开仓证据，`capital_material` 形成加仓资格 | 开仓与加仓不混用；排序、观察和披露检查点不代替资格 |
| 为什么改变或维持，能否执行 | 模型权衡风险、收益与反证；宿主统一试算，`adjudicate_plan` 裁决，`trading_costs` 结算 | 不把确定性的资格、费用和同口径比较交给提示词或页面重算 |
| 改变了多少敞口，贡献计给谁 | 资金建议领域根据可执行量和冻结的减仓参考判断 | 持仓方向看净变动，归因看整份建议，执行与费用保留原腿；不从理由文本猜方向 |
| 结果怎样 | 模拟比较采纳与维持；账本证明真实成交；离线脚本按冻结口径评价研究 | 不以模拟替代实盘，不把复盘结论回灌盲研 |

一份建议沿用 `capital_recommendations`：`snapshot` 记录当时可知的事实，`proposal` 记录选择与理由，`ruling` 记录宿主裁决。保留事后无法还原的依据和当时判定；可从冻结记录确定推导的量不再同步维护。新增业务读取不得依赖模型消息的排列或自然语言；必要的历史格式解析集中在读取边界，不能用当前数据补写过去。

## 资金决定回路

模型提出资金建议，宿主裁决可行性并模拟结果。真实交易由所有者执行，成交经凭证核实后另行记入账户账本。

1. **冻结输入**：宿主在收盘后按同一账本版本取得持仓与账内现金，冻结生效政策、板块权限和研究证据引用。当前监控适用性由 `policy/account_view.py` 统一核对账户水位（排除仅分红核查进度）、政策身份与激活编号；`capital_snapshot.freeze` 在采价后复核的同一读事务中只冻结当前适用回执（不回捞更早回执），无适用回执时冻结空引用且资金材料 `monitor=null`，止损预算仍按当前账本裁决。资金任务调用材料记录同一收盘日的中证 800 全收益近 5、20 交易日涨跌幅（复用净值行情与开户后交易日历；各窗口缺值或不足则为 null）。`market_breadth` 取当天有有效跌停价且非全天停牌的 A 股，按 `daily.close / pre_close - 1` 计涨平跌与中位数，`amount` 千元换算亿元及上涨股成交占比；缺行情不补零，不用旧日替代。两者只用于比较风险敞口与基准仓机会成本，不替代预期收益或修改裁决。模型投影将就绪候选按期望年化降序、观察候选按收盘与门槛比升序（独立配对取低，立场否决或门槛缺失靠后）；排序不授予交易资格。未选机会[只读复盘](docs/judgment-validation.md#收盘未选机会复盘)不读取最新研究。持仓按目标交易日有效收盘报价估值。仅缺报价时回查不复权日线；当日有日线但无交易状态只可估值，仅确认全天停牌才能沿用以往收盘价。已有报价无效或缺可信估值时快照失败。资金快照冻结 `suspended` 三态，开仓、加仓、减仓与基准仓筹资的限制见[行情网关](#行情网关与-tushare-provider)。持仓市值加账内现金构成账内资产；政策确认的账户外策略现金（`off_account_strategy_cash`）仅计入风险分母。
2. **提案与盲研**：`capital_decide` 根据脱敏快照、研究卡和政策约束，比较不动、仅卖留现、换仓及现金买入的扣费后风险与收益。不动也是完整方案。预计算中的持仓间可比换仓在模型材料中逐组保留数量、资金变化、总成本、扣费比较和特有的未知项，共同假设只列在 `comparisons.basis`；不裁剪新开仓、不可比方案或前案对照。模型可用 `evaluate_legs` 试算并查看完整拆项，再用 `submit_proposal` 提交交易腿和每只持仓的理由，不填方向。宿主按申请量和裁决可执行量分别汇总净股数，冻结提案方向 `proposed_action` 和可执行方向 `action`。旧建议按原文读取。仅持仓与就绪候选生成完整摘要；未就绪候选保留资格证据与可确认的行业框架，不加载研究缺口、不测算开仓，临近最新买入门槛的只给观察依据。预计算取收益排序前五，再从其余有机会理由的就绪候选中按原排序补至多三家，不重新定义达标条件。冻结候选证据时，只从模型材料取实际可见的代码及顺序；门槛、立场、确认状态和试算结论直接取自同轮宿主材料。资金决定只消费已发布的研究，不派发研究任务，见[研究与资金决定的边界](docs/research.md#研究与资金决定的边界)。
3. **裁决与筹资**：新开仓须在[同期盲研就绪名单](docs/judgment-validation.md#同期盲研与开仓就绪)内；持仓加仓（`515800` 除外）须当前盲研卡有效、立场为“等价格”或“现在分批”，且收盘价不高于该卡[有效买入门槛](a_share_research/stance.py)（材料 `holding_cards[*].add_ready`，快照冻结 `addable_codes`），否则只可维持或减仓，宿主备选也不生成该加仓。卡片以 `add_trigger_reference` 记录冻结检查点、披露核对与首批参考量；可执行个股买入腿随裁决冻结此证据。Web/MCP 将同报告后续核对变化另列，旧建议不反推当时状态。`add_ready` 仅表示达到价格门槛；检查点是参考，不自动改变硬裁决。材料的 `opening.framework` 由 `infer_framework` 按 TuShare 行业缓存确定，未确认时禁止新开仓。试算、主案和备选的模型交易腿只收 `side`、`code`、`shares`。宿主对照冻结持仓，为每笔新开仓买入绑定该框架，不能因前面已申请同标的就跳过；持仓加仓沿用账本框架。主案和备选按绑定后的交易腿冻结，模拟读取当时的框架。持仓的估值退出、Tier 和加仓规则另由 `valuation_framework` 确定，例如化学制药用 C 档止损、A 通用估值。宿主按板块权限、停牌、整手、滑点与税费经 [portfolio_scenario.py](a_share_research/policy/portfolio_scenario.py) `adjudicate_plan` 与 [trading_costs.py](a_share_research/core/trading_costs.py) 纯 `Decimal` 结算（`FillSettlement`、`settle`、`max_buy_shares`、`funding_sale_shares`）统一裁决主提案并供收益试算直接复用（事前用冻结收盘价、事后模拟用次日开盘价），另算至多四个备选供比较。交易所 ETF 免印花税和过户费。T+1 限制可卖股数；次日开盘先卖后买，净卖款可在同一开盘用于买入。需动用中证 800 ETF（`515800`）补足现金时，试算、主提案与备选均须显式列出所需的最少整手卖出量。
4. **风险预算**：`515800` 市值计入分母，止损风险为零。事前方案比较对动用的基准仓和现金均按 0% 收益估算；对释放基准仓且可比的非纯基准方案，另计算同期限、扣费后、相对维持的基准盈亏平衡年化 `benchmark_breakeven_annual_return`（`benchmark_mv < 0`、`horizon > 0` 且 `1 + expected_net_diff / (-benchmark_mv) > 0` 时可推导，否则为 `null` 不编数），仅作机会成本参考刻度，不引入指数预测或新硬门槛。宿主对单股止损预算已超限的持仓给出参考减仓股数。回撤达到 `drawdown_halt_amount` 即停买；新增个股买入还须满足单股及组合止损上限。档位与算法见[政策规则](a_share_research/policy/RULES.md)、[风险参数](a_share_research/policy/risk.py)和[交易腿裁决](a_share_research/policy/portfolio_scenario.py)。
5. **保存与再决定**：完整建议快照（含资金范围、政策身份与证据引用）、提案与裁决在同一事务内只追加保存。相同 `request_id` 直接比较三份规范 JSON、收盘日与账本版本，不一致则拒绝。任务表以 `scope`、`close_day`、`ledger_version`（首次为 `NULL`）结构化记录范围、收盘日与账本版本，建议表沿用 `account_scope` 并补充 `close_day`、`ledger_version`；展示、最新任务与记分均按资金范围与交易所收盘日 `close_day`（不是快照日）归组，同日只计最后一份决定，包括改为维持的情况。排队中、运行中和失败重试均复用原任务；既有建议完成后，若冻结的正式入账批次号之后有新增或冲销流水（旧快照按时间比较），同日再次请求才按新账本版本追加任务。新研究发布不修改原建议，也不触发同日重算。
6. **事后记分**：`worker-fast` 取同一资金范围、同一收盘日的最新建议，仅对决定改变资金去向且主提案有可执行交易腿的建议做双路径模拟。「采纳」在有效期内尝试执行这些交易，「维持原状」跳过建议交易。两条路径都执行止损，按相同时点处理外部出入金，以实际行情估值并计入交易滑点与税费。两者均用可用闲资买入基准 ETF；采纳路径为每项变动按已成交净卖款和待买金额的较大值预留现金，因此仅卖留现的净卖款保留为现金。

   [模拟](a_share_research/capital_simulation.py)推进两条路径，[记分任务](a_share_research/capital_scoring.py)保存检查点。到期、归因、资金去重与真实成交匹配的判据统一见[资金建议记分与成交匹配](docs/judgment-validation.md#资金建议记分与成交匹配)。

## 能力与状态归属

核心模块保持依赖无环、域边界隔离及网络/行情网关单点收口（设计约束），其中静态边界由[分层与边界测试](tests/test_layering.py)检查：
- `test_package_import_graph_has_no_cycles` 检查包内导入无环；`test_core_domain_isolation` 检查直接域隔离以及 `account/` 经任意传递导入不可达 `policy/monitor_engine.py` 与 `policy/service.py`（其余包括 `RESEARCH_CORE | RESEARCH_MODELS` 盲研核心不依赖 `account` 与 `policy`、`ready_set.py`/`candidates.py`/`event_discovery.py` 不依赖 `policy`、`capital_snapshot.py` 不依赖 `overview.py`、以及 `policy` 不反向依赖初筛/扫描/资金/总览/Web/Worker）。
- `test_network_and_market_gateway_boundaries` 与 `test_runner_uses_server_tool_names_and_preserves_types` 分别通过指定网络客户端导入检查、`TUSHARE_TOKEN`/`pro_api(` 字符串扫描及 TypeScript 正则检查，守卫网关边界、凭据读取位置及常见类型逃逸与硬编码工具名（网关单点收口仍以代码审查与集成测试共同约束）。
- `account/` 负责凭证、流水与周期修订（`account/ledger.py` 与 `account/cycle_store.py` 直接校验 `MAX_PAGE_LIMIT = 1000` 分页上限）；`policy/` 负责[规则](a_share_research/policy/RULES.md)、采集和回执。研究历史、卡片与盲研代码查询直接调用 `research_queries`。
- [研究流程](docs/research.md)由 `research.py` 主持，`agent-runner/` 在内存分配作者与独立复核角色；[初筛与记分](docs/judgment-validation.md)分离候选发现与事后评价。`tools/` 注册工具与权限，`service.py` 受理，`db.py` 管理事务。

## 进程、双入口与调度边界

面向 2 vCPU / 11 GiB 单机采用单镜像三进程架构，核心网页业务操作在 `/mcp` 暴露同源服务工具（回执带 Web `path`；候选库等网页聚合视图除外），仅浏览器登录/OAuth 授权管理、模型热切换页与政策登记激活留在本地或专属入口：

1. **三进程拓扑**：
   - **`web`（容器 `a-share-research-web`，8620，宿主映射 8620 与 cron 回环 8621）**：同端口提供 HTML、OAuth 2.1（官方 `mcp` SDK 授权路由与 Bearer 中间件，不开放动态注册与撤销端点）与 Streamable HTTP `/mcp`（校验 `PUBLIC_BASE_URL` Host/Origin，按工具读写属性开独立 `ro`/`rw` 连接，写入与采集经 `Gate` 共享 2 个并发槽位）。
   - **慢槽 `worker`（容器 `a-share-research-worker`，`--lane slow`）**：挂载宿主 `/home/lin/.pi`，串行执行单股深研、披露扫描、年度批次、空闲 `report_rc` 卖方预测补取、年度池盈利拐点发现及收盘后近门槛候选补盲研，隔离 PDF 重解析与快槽任务。PDF 缓存未命中时全机单并发提取。
   - **快槽 `worker-fast`（容器 `a-share-research-worker-fast`，`--lane fast`）**：挂载同一宿主 `pi` 目录，推进收盘资金决定与双路径模拟记分；后台轮询对相同输入的记分失败冷却 15 分钟，处理完资金决定任务会强制检查记分。追补期间新任务排队等候。
2. **鉴权与审计主体**：GitHub 所有者网页会话 8 小时有效（支持 30 天设备记忆，`login_token` 另可签发 ≤15 分钟 `readonly.` 验收会话）；外部 MCP 仅接受 `assistant` 角色凭据（OAuth 2.1 + PKCE S256 或独立 PAT，按 `key_id`/`grant_id` 审计、撤销与定时去重，令牌仅存哈希）。网页账户写入经进程内 `web-owner-proxy` 审计；政策激活经本机 CLI 记 `local:deploy`，网页参数微调按 CAS 登记激活记 `web:owner`。
3. **短事务凭证校验与周期监控**。凭证目录仅限服务 uid 写入，入账前在写锁外经 `precheck_all` 计算 SHA-256 并记录文件描述符身份，写事务内由 `verify_checked` 复核。买入按经济流水建周期、记股数与成本。普通股票缺开仓框架时，监控返回 `DataGap(field="framework")`，调用 `account_cycle_analysis_initialize` 为该周期登记基线，后续修订自动继承。监控直接重放账本周期与分红，行情采集在写事务外进行，采集等待上限为 25 秒。`policy_monitor` 与 `policy_holdings_check` 成功后各自写入评估回执。

## 行情网关与 TuShare Provider

[新浪报价](a_share_research/core/providers/sina_quotes.py)统一解读第 32 号字段：`00` 正常、`03` 停牌（可报昨收或零价），缺失或未知不能证明可交易。[行情网关](a_share_research/market.py)核验同日 `suspend_d`，全天停牌优先于正常报价，盘中短暂停牌不等于全天停牌。资金快照与市场宽度复用同一份停牌名单。仅 `suspended=false` 的有效报价可用于资金买卖；`true`（停牌）或 `null`（状态未确认）的持仓可卖量为零、不可买入，非持仓不提供开仓价。止损复核另查跌停封单、流动性；次日模拟按当日开盘的实际可交易性处理。

外部网络访问集中在 `core/providers/`，发布器另可访问本机健康探针。业务模块经 [market.py](a_share_research/market.py) 复用行情缓存和校验。TuShare Provider 以构造参数或 `TUSHARE_TOKEN` 取凭据，共享进程级每分钟 180 次限流，连接或超时错误重试一次。结果和错误码见 [market_data.py](a_share_research/core/market_data.py)，异常脱敏见 [tushare_common.py](a_share_research/core/providers/tushare_common.py)。`sources.py` 的财务与分红直接取 Provider，`research.py` 只导入异常类型。卖方预测窗口由 `sources` 将已知缓存忙、只读或旧预算表缺失转为 `ReportRCUnavailable`；估值只对这些缓存缺口降级，其他存储或计算异常不作资料缺失处理。`companies.py` 和 `oauth.py` 在实际调用时分别加载巨潮公告与 GitHub OAuth 客户端。启动 Web 并读取政策页时，行情库、Provider 包、监控引擎和 MCP 工具注册表均保持未加载。

- **行业、日线与日历**：行业映射默认缓存 30 天（容器内固定落 `DATA_DIR/.cache/a_stock_lib/tushare_industry_map.json`）；历史行情按接口参数缓存、当日及未来截止实时回源（申万成分等条件类接口按当日快照键缓存，详见 `market.py`）。Provider 的全天停牌记录仅取 `suspend_type=S` 且 `suspend_timing` 为空的行；开闭市与净值基准缺口以上交所 `trade_cal` 为准；`fetch_close_price` 回溯 10 个自然日内最近收盘（非目标日标 `NEAREST_AVAILABLE_PRICE`）；资金快照缺报价时另按上文持仓规则回溯。
- **财务、估值、分红与宏观**：三大报表（[`tushare_financials.py`](a_share_research/core/providers/tushare_financials.py)）`source_as_of` 优先取 `f_ann_date`，利润表按显式 `INCOME_FIELDS` 取数；`fina_mainbz`（`type='D'`）按已公告人民币去重原表预载；`stock_basic` 实控人性质作静态参考；分红生效日优先取 `imp_ann_date`。宏观序列（[`conditions.MACRO`](a_share_research/conditions.py)）按月末最后观测日采样 `us_tycr`（美债 2Y/10Y）与 `fx_daily`（`USDCNH.FXCM`，按 `tick_qty > 1` 过滤 FXCM 周五单笔重复残行，保留周六当周真实收盘行）。

## 研究与模型调用

- **冻结身份与父子管道 stdio MCP**：[`runner_process.py`](a_share_research/runner_process.py) 在 Python 父进程内承载内存级 MCP 服务端，通过匿名管道连接 `node agent-runner/main.ts` 子进程。父进程在内存冻结生效配置，默认将仓库 [`model_profile.json`](a_share_research/model_profile.json) 路径传给 runner，仅在 `DATA_DIR/models.json` 覆写改变有效配置字节时传临时文件。`research.execute` 在启动 runner 前保存材料记录与运行身份，含判断契约、角色配置、`profile_sha256` 与调用上限（校验 `research://run/context`）；`capital_decide.tick` 先将任务置为 `running`、冻结内存生效配置档并准备快照材料，校验 `(资金范围, 收盘日)` 未漂移后启动 runner（校验 `capital://task/context`），提案提交成功时在同一事务落库冻结建议快照。
- **服务端提示缓存与容错**：研究 `*_system.j2` 保持零动态变量，与工具声明组成静态 `SystemMessage` 并按 `{ system, tools }` 生成 `sessionId` 跨公司共享缓存；`stage_tools`、`compute_tools` 由 `research://run/context` 下发，提交工具的 JSON Schema 由 `core/json_schema.py` 从 Pydantic 模型导出。公司材料置于 `author.j2` / `review.j2` 用户消息首部。`agent-runner` 只开一个作者 `Agent` 会话：机械退稿与复核退稿都作为 `submit_draft` / `revise_draft` 的工具结果回到同一会话；独立复核每次另起全新 `review` 会话。预算只有总模型调用次数与总时长两条上限（`AbortSignal` 实现），接近上限时注入一次收口提醒；`calls` 按 `author` / `review` 只记元数据，完整轨迹写 `DATA_DIR/sessions/*.jsonl`，不进备份，研究启动时清理 30 天前的文件。

## 状态与定时运行边界

- **证据与只读巡检**：证据保留未舍入 `exact_values`，PDF 按哈希存页文缓存，静态构建产物按镜像 `GIT_COMMIT`（`code_commit`）溯源；账本、政策与资金建议保留冻结事实与回放。资金建议不另存内容哈希；定仓与组合试算按父监控回执 ID 关联，核对政策身份、激活号、来源、风险参数与请求。账本防重键、政策身份、凭证校验各有独立用途。`integrity.py` 在线只读核查 SQLite 完整性、外键、报告正文与覆盖期、批次、账本、政策、资金建议及引用的 `pdf/` 与 `account-evidence/` 原件，不校验研究材料快照、`sessions/` 或 `runs.replay_of`。
- **定时服务端账本（`scheduled_runs`）**：按 `(principal_key_id, job, slot)` 唯一记录评估结果、正文与 `acked` 确认状态，止损档位、建仓机会与年度初筛异常按已确认记录去重，宿主脚本保持无状态薄封装。

## 数据层与迁移治理

- [报告正文](a_share_research/report.py)的类型定义与读取升级属纯模型层。`db.save_report` 校验 `CurrentReport`（不再写入 `material_sha256` 与 `review_binding`，复核改为宿主内存草稿序号绑定）；读取正文统一用 `load_report_body` 兼容历史 `StoredReport`，`stored` 保留原字段，公开视图优先读 `reports.body`，缺键时回退 `runs.material`。精简视图直取白名单与页码，不聚合调用身份；完整与精简视图共用来源冲突检查，无页文的历史报告引文只链原文 PDF。
- **标识、布局与选样常量**：带股票代码的表以六位数字 `company_key` 关联公司（含 `code` 表按需设生成列，`account_journal` 与 `account_analysis_history` 等为普通 `TEXT` 列；查询前调 [`stock_codes.normalize_key`](a_share_research/core/stock_codes.py)）；核心表（`runs`、`reports`、`calls`）将大字段（`request`/`identity`/`material`/`body`）置表尾以避开溢出页扫描（`account_analysis_history` 除外）；核心活跃表 `runs`、`reports`、`api_keys`、`policy_activations`、`policy_evaluations`、`capital_recommendations` 的主键使用 `AUTOINCREMENT`。通用查询复用 `research_queries.RESEARCH_ORIGINAL`（排除反馈与历史 `replay_of` 重放）与 `research_queries.FORMAL_REPORT` / `BLIND_FORMAL_REPORT`；独立二检准入由 [`ready_set.py`](a_share_research/ready_set.py) 按版本标签下界（`>= 26`）与结构隔离条件统一判定，判断选样与记分判据见[判断验证规范](docs/judgment-validation.md#判断记分与稳定性)，离线选样与记分实现见 [`judgment_scoring_offline.py`](scripts/judgment_scoring_offline.py)（收盘未选机会选样位于 [`capital_scoring.py`](a_share_research/capital_scoring.py)）。
- **声明式基线与恢复校准**。`db.SCHEMA_VERSION = 36`。空库先执行冻结的 `BASELINE_SCHEMA_V32`，再按序执行 `POST_BASELINE_MIGRATIONS`（v33–v36；移除 `prices`、`subscriptions`、`prompt_blocks`、`calls` 历史提示列及 `runs_replay_of_*` 触发器，共 30 张业务表；跨 v35 升级提交后自动 `VACUUM`。v36 删除建议 `content_hash` 及派生回执内的父输入、结果哈希，并禁止替换监控回执）。跨版本回退须还原兼容备份并在目标旧镜像内执行 `migrate`、抬齐 `sqlite_sequence` 后切换（见 [README](README.md#故障恢复与跨版本回退)）；全库巡检由 [`integrity.py`](a_share_research/integrity.py) 承担。
