# 系统架构

Web 承载网页与 `/mcp` 双入口，与快慢双 worker 共用单一 SQLite WAL 账本：Web 进程内完成鉴权、取证、只读政策采集与账户入账，研究与价格任务经共享 `service` 受理；worker 采集材料、启动 `agent-runner` 子进程执行模型推理并原子发布成果。产品目标见 [DESIGN.md](DESIGN.md)，研究规范见 [docs/research.md](docs/research.md)，开发授权见 [AGENTS.md](AGENTS.md)。

## 资金决定回路

1. **同刻快照与风险分母**：收盘行情、披露与成交凭证汇入账本后，宿主按同一时点冻结持仓（按次日开盘 T+1 口径算可卖股数，停牌股可卖为 0）、账内现金、板块权限与研究证据；持仓按收盘价重估，加上账内现金与政策确认的账户外策略现金（`off_account_strategy_cash`，仅入分母）构成风险预算分母。
2. **AI 自主判断与认知隔离**：`capital_decide` 读取脱敏账户快照，在政策与可执行边界内以提升扣费后风险调整收益为目标，统一比较“不动”“仅卖留现”“卖后再买”与现金买入方案（存量仓位或预算超限仅作参考，维持现状即为完整答案）。建议冻结后，宿主将随附的公开补证请求（至多 2 家本次持仓或候选，问题取卡片 `gaps` 或预设公开问题，见 [`capital_recommendations.py`](a_share_research/capital_recommendations.py)）排入盲深研队列，保持盲研究与账户状态严格隔离。
3. **宿主可行性裁决与基准仓筹资**：非持仓买入腿须属于[同期盲研就绪名单](docs/judgment-validation.md#同期盲研与开仓就绪)并沿用材料 `opening` 按 TuShare 行业缓存给定的开仓估值与止损框架（缺行业或未支持行业仅开放补证研究）。宿主统一校验现金、整手单位、T+1 回款（换仓先卖后买）、停牌、板块权限、交易税费（交易所 ETF 免印花税与过户费）及滑点，并对采纳方案与至多 4 个备选方案 `alternatives` 重算扣费净值对照。中证 800 ETF（`515800`）作为准现金基准仓（0 止损风险、市值入分母、与现金同按 0% 零息基准计）：现金买入不足时按最少可卖整手补足，最终提交须显式列出全部交易腿。
4. **止损预算与回撤门禁**：宿主按分母核算参考止损线损失预算（行业止损宽度档位与风险预算量纲单源见 [`policy/v0/RULES.md`](a_share_research/policy/v0/RULES.md)、[`risk_policy.py`](a_share_research/policy/v0/risk_policy.py) 与 [`portfolio_scenario.py`](a_share_research/policy/v0/portfolio_scenario.py)）：存量超限给出参考减仓股数；新增买入腿严格服从单股/组合止损上限与回撤停买线 `drawdown_halt_amount`。
5. **建议账本与双路径模拟**：宿主在同一事务内保存完整冻结快照（含资金范围、政策与证据引用供记分复放，送给模型的为脱敏投影）、提案与裁决（按服务端由 `(资金范围, 收盘日, 账本版本)` 合成的内部 `request_id` 幂等，同收盘日账本有新入账时追加新版本重算任务，模拟与记分取同日最新建议）。模型仅使用受严格解码约束的只读试算 `evaluate_legs` 与提交 `submit_proposal`（持仓键按快照闭合，宿主兜底校验）。`worker-fast` 按交易日推进“采纳建议”与“维持原状”双路径模拟，执行相同硬风控、滑点税费与外部出入金时点，在首笔成交满 3、6（主）、12 个月首个交易日冻结差额，并对买入个股同步对比同批次等权池收益（见 [`capital_scoring.py`](a_share_research/capital_scoring.py)）。

## 能力与状态归属

包内依赖单向遵循 `policy → account → core`，研究模块共用 `core/` 取数与计算。

| 模块 | 职责与状态归属 |
|---|---|
| `core/`、`market.py`、`sources.py`、`conditions.py`、`companies.py`、`industry.py`、`price.py`、`consensus_backfill.py` | TuShare Provider、行情与宏观网关、公告与卖方预测采集、公司目录与行业分类、代码规范化（[`stock_codes.py`](a_share_research/stock_codes.py)）与确定性计算。 |
| `capital_*.py` | 冻结账户与行情快照、组装候选材料、驱动 `capital_decide` 裁决、维护建议账本与双路径模拟记分。 |
| `screening*.py`、`batches.py`、`event_discovery.py`、`ready_set.py`、`candidates.py`、`backtest.py`、`validation.py`、`judgment_scoring.py`、`hypotheses.py`、`forecasts.py`、`stance.py`、`agenda.py`、`zones.py` | 年度双组初筛、机械基线跟踪、慢槽事件驱动发现、同期双盲研就绪判定、候选库、历史回测与 V0–V5/A3 前瞻记分。 |
| `research.py`、`research_mcp.py`、`research_tools.py`、`runner_process.py`、`material.py`、`evidence.py`、`report.py`、`valuation.py`、`scans.py`、`disclosure_checks.py`、`prompts.py`、`drafts.py`、`checking.py`、`reviewing.py`、`contract.py`、`model_profile.py`、`eval_report.py` | 冻结研究身份、契约与模型配置、采集研究材料与证据、披露扫描与核对、承载父侧 stdio MCP 并启动 runner、渲染 `prompts/` 模板、原子合并补丁、机械核验引文算式与跨轮复核决议。 |
| `agent-runner/` | Node 24 TypeScript 子进程，加载宿主 `pi` `ModelRuntime` 按两类角色（`author`、`reviewer`）调度五类阶段（研究 `explore → compose → review ↔ repair` 与 `capital_decide`）的模型、工具与调用上限，仅在子进程内存维护对话。 |
| `account/`、`overview.py`、`reading.py` | 凭证存储、账本事件、资产观察、对账回执、即时修正 Dietz 净值（`core/account_nav.py`）、周期分析（在仓论点、`L3` 论点失效条件、预警与 `Tier` 盈利分批减仓阶梯）及公司/组合/报告检索视图。 |
| `policy/`、`gate.py` | 政策版本、激活记录与评估回执；`policy/v0/` 维护规则索引 [`RULES.md`](a_share_research/policy/v0/RULES.md) 与监控指南 `guide/`，政策身份（schema 3）绑定 `RULES.md`、`guide/`（含 `.json` 决策表）与参数；`gate.py` 提供严格规范 JSON 编码与哈希。 |
| `web.py`、`web_account.py`、`oauth.py`、`oauth_store.py`、`api_keys.py`、`login_token.py`、`charts.py`、`template_filters.py`、`worker.py`、`service.py`、`db.py`、`deploy.py`、`backup.py`、`integrity.py` | Web HTML/OAuth/PAT 鉴权与页面渲染、快慢双槽 worker 调度、共享 `service` 受理、SQLite 迁移、备份/完整性巡检与发布脚本。 |
| `tools/`、`skill/a-share/`、`skill_bundle.py`、`ops/` | 统一工具注册表、权限控制与 `scheduled_runs` 定时服务；构建分发外部 Skill、客户端配置包与 Hermes 调度脚本。 |

## 进程、双入口与调度边界

面向 2 vCPU / 11 GiB 单机采用单镜像三进程架构，核心网页业务操作在 `/mcp` 暴露同源服务工具（回执带 Web `path`；候选库等网页聚合视图除外），仅浏览器登录/OAuth 授权管理、模型热切换页与政策登记激活留在本地或专属入口：

1. **三进程拓扑**：
   - **`web`（容器 `a-share-research-web`，8620，宿主映射 8620 与 cron 回环 8621）**：同端口提供 HTML、OAuth 2.1 与 Streamable HTTP `/mcp`（校验 `PUBLIC_BASE_URL` Host/Origin，按工具读写属性开独立 `ro`/`rw` 连接，写入与采集经 `Gate` 共享 2 个并发槽位）。
   - **慢槽 `worker`（容器 `a-share-research-worker`，`--lane slow`）**：挂载宿主 `/home/lin/.pi`，串行执行单股深研、披露扫描、每周判断记分、年度批次、空闲 `report_rc` 卖方预测补取、年度池盈利拐点发现及收盘后近门槛候选补盲研，隔离 PDF 重解析与快槽任务。PDF 缓存未命中时全机单并发提取。
   - **快槽 `worker-fast`（容器 `a-share-research-worker-fast`，`--lane fast`）**：挂载同一宿主 `pi` 目录，推进收盘资金决定、双路径模拟记分与短期价格参考；记分异常按退避冷却独立重试，保持主队列畅通。
2. **鉴权与审计主体**：GitHub 所有者网页会话 8 小时有效（支持 30 天设备记忆，`login_token` 另可签发 ≤15 分钟 `readonly.` 验收会话）；外部 MCP 仅接受 `assistant` 角色凭据（OAuth 2.1 + PKCE S256 或独立 PAT，按 `key_id`/`grant_id` 审计、撤销与定时去重，令牌仅存哈希）。网页账户写入经进程内 `web-owner-proxy` 审计；政策激活经本机 CLI/发布工具记 `local:deploy`，网页参数微调按 CAS 登记激活记 `web:owner`。
3. **短事务凭证校验与只读政策投影**：凭证目录仅限服务 uid 写入，入账前在写锁外经 `precheck_all` 计算 SHA-256 并记录文件描述符身份，写事务内由 `verify_checked` 防符号链接复核身份。账户经济入账独立于 v0 政策元数据（缺开仓框架照常建周期并在 `policy_gaps` 提示，监控评估返回 409 指明待作废重提项）。五类只读政策采集（MCP `policy_monitor`、`policy_holdings_check` 及定时 `stop_alert`、`daily_brief`、`benchmark`）各开独立 `mode=ro` 连接，用连接私有临时表投影持仓与分析并在无锁状态下取行情，总时限 25 秒。

## 行情网关与 TuShare Provider

`a_share_research.core.providers` 统一返回 `MarketDataResult`（按构造参数、`TUSHARE_TOKEN`、`env_path` 取凭据，共享进程级 180 次/分钟限流器，连接/超时重试一次，错误脱敏见 [`market_data.py`](a_share_research/core/market_data.py)）。除 `tests/test_layering.py` 中 `PROVIDER_IMPORTERS` 白名单内的 6 个过渡直连模块（如 [`sources.py`](a_share_research/sources.py) 财务与分红直连 Provider 不落响应缓存）外，行情与基础查询统一经 [`market.py`](a_share_research/market.py) 网关访问并复用响应缓存：

- **行业、日线与日历**：行业映射默认缓存 30 天（容器内固定落 `DATA_DIR/.cache/a_stock_lib/tushare_industry_map.json`）；历史行情按接口参数缓存、当日及未来截止实时回源（申万成分等条件类接口按当日快照键缓存，详见 `market.py`）。停牌仅认 `suspend_type=S` 且 `suspend_timing` 为空的全天停牌；开闭市与净值基准缺口以上交所 `trade_cal` 为准；`fetch_close_price` 回溯 10 个自然日内最近收盘（非当日标 `NEAREST_AVAILABLE_PRICE`）。
- **财务、估值、分红与宏观**：三大报表（[`tushare_financials.py`](a_share_research/core/providers/tushare_financials.py)）`source_as_of` 优先取 `f_ann_date`，利润表按显式 `INCOME_FIELDS` 取数；`fina_mainbz`（`type='D'`）按已公告人民币去重原表预载；`stock_basic` 实控人性质作静态参考；分红生效日优先取 `imp_ann_date`。宏观序列（[`conditions.MACRO`](a_share_research/conditions.py)）按月末最后观测日采样 `us_tycr`（美债 2Y/10Y）与 `fx_daily`（`USDCNH.FXCM`，按 `tick_qty > 1` 过滤 FXCM 周五单笔重复残行，保留周六当周真实收盘行）。

## 研究与模型调用

- **冻结身份与父子管道 stdio MCP**：[`runner_process.py`](a_share_research/runner_process.py) 在 Python 父进程内承载内存级 MCP 服务端，通过匿名管道连接 `node agent-runner/main.ts` 子进程并传入冻结后的临时配置档文件（子进程不二次读取磁盘 `models.json`）。`research.execute` 启动前落库冻结判断契约、生效配置档（[`model_profile.json`](a_share_research/model_profile.json) 叠加可选 `DATA_DIR/models.json`）及 `profile_sha256` 与材料快照（校验 `research://run/context`）；`capital_decide.tick` 先将任务置为 `running`、冻结内存生效配置档并准备快照材料，校验 `(资金范围, 收盘日)` 未漂移后启动 runner（校验 `capital://task/context`），提案提交成功时在同一事务落库冻结建议快照。
- **服务端提示缓存与容错**：研究 `*_system.j2` 保持零动态变量，与工具声明组成静态 `SystemMessage` 并按 `{ system, tools }` 生成 `sessionId` 跨公司共享缓存；动态材料与 schema 放入用户消息。工具调用响应截断时各阶段享有一次回退重发机会；`--replay` 按原任务材料哈希从 `compose` 阶段重跑成文与复核。

## 状态与定时运行边界

- **证据、提示还原与巡检**：证据保留未舍入 `exact_values`，PDF 按哈希存储并绑定提取器版本缓存页文，调用记录经共享块与增量可精确还原 `prompt_sha256`；`integrity.py` 在线只读核查全库 JSON、哈希、外键、提示链与 `pdf/`、`account-evidence/` 原件。
- **定时服务端账本（`scheduled_runs`）**：按 `(principal_key_id, job, slot)` 唯一记录评估结果、正文与 `acked` 确认状态，止损档位、建仓机会与年度初筛异常按已确认记录去重，宿主脚本保持无状态薄封装。

## 数据层与迁移治理

- **标识、布局与选样常量**：带股票代码的表以六位数字 `company_key` 关联公司（含 `code` 表按需设生成列，`account_journal` 与 `account_analysis_history` 等为普通 `TEXT` 列；查询前调 [`stock_codes.normalize_key`](a_share_research/stock_codes.py)）；重构核心表（`runs`、`reports`、`calls`）将大字段（`request`/`identity`/`material`/`body`/`response`/`prompt`）置表尾以避免元数据扫描读取溢出页（`prices` 与 `account_analysis_history` 除外）；核心活跃表 `runs`、`reports`、`api_keys`、`policy_activations`、`policy_evaluations`、`capital_recommendations`（及历史 `ACCOUNT_TABLES`）主键使用 `AUTOINCREMENT`。通用查询复用 `db.RESEARCH_ORIGINAL`（排除反馈与 `replay_of` 重放）与 `db.FORMAL_REPORT` / `db.BLIND_FORMAL_REPORT`，冻结记分保持 [`validation.py`](a_share_research/validation.py) 原选样语义。
- **可重入迁移与恢复校准**：`db.migrate()` 只升不降，在事务内逐版升级并更新 `user_version`；schema 递增后旧镜像不能直接打开新库，跨版本回退须使用兼容备份在目标旧镜像内执行 `migrate` 切回 WAL，按现库 `sqlite_sequence` 抬齐上述全部活跃自增表高水位并核实账本报告引用后切换 `DATA_DIR`（完整操作规程单源见 [README 故障恢复与跨版本回退](README.md#故障恢复与跨版本回退)）。全库 `PRAGMA integrity_check`、外键及原件巡检由 [`integrity.py`](a_share_research/integrity.py) 承担，回退镜像兼容在发版前用生产副本预演验证。
