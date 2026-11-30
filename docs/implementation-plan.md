# 实施计划

## 工作包与状态

| 工作包 | 何时 | 下一步 |
|---|---|---|
| 候选发现与小市值组 | 2026-12-01 首个机械双组月批（`screen-v1.4`） | 按[首跑清单](#待真实事件的验收)核对。T8 起新月批只做机械初筛，H1、H2 只由批次 1、2 贡献，到期样本不足记为未完成检验；批次 2 六个月结果约 2027 年 5 月到期，按[实验方案](screening-experiment.md)复盘。 |
| 顾问通知与披露 | 2026-12 上线满一个月，2027-01 预计进入年报预告季 | 按真实通知量评估冷却和日预算，跟踪三季报接续研究积压。契约 12 已改为在采集边界提供 `X.forecast`/`X.express` 事实锚点（不回灌扫描判定）；首个真实预告或快报到达后核对机械判定、锚点匹配与报表窗口缺值。见[论点卡与扫描](research.md#论点卡披露扫描与买卖复核)。 |
| PDF 跨页单位 | 随新单股深研观察 | `f10ac77` 已支持退回全文单位声明；后续随新单股报告非阻塞观察超 5 页或未标“续表”的同表跨页，保留现行财务表行集。 |
| 架构减负与调度解耦 | 2026-12 至 2027-01 分五步（S1–S5）推进 | 11-30 立项：收敛为单镜像（合一 `web` + `fast`/`slow` 双 `worker`）与单一 `.env`，代码侧拍平内部角色、政策激活维持本机无令牌入口，解耦记分推进与快慢执行槽。见[执行方案](#架构减负与调度解耦)。 |
| 方法库与契约删减 | 2027-01-01 | 仓库 `method-cards/` 现留 6 卡（4 张精简、两张零命中卡待适用样本，现价隐含利润已由程序锚定，见[方法库与评估集](research.md#方法库与评估集)）。下一步结合 `{# 样本: … #}` 注释逐条消融模型可见规则，并对照模型配置档。 |
| 判断验证 | 报告后第 20、60、120 个交易日，2027-01 起预计有新披露 | 重跑 V0，基准可用后核对批次 2 排序前半与后半收益。11-02 卡片之后有新披露时跟踪 H3，2026 年报披露后首次为 V1 预测记分。11-28 同材料对照（证据 `prior-drift-20261128/`）确认组内抽样噪声小，漂移主要来自续研议程而非抽样；前序处理暂不改，自然重跑按是否带前序分开读，V1 到期后比较两类报告兑现率。见[判断验证](judgment-validation.md)。 |
| 资金决定复盘 | 2027-03-01（建议 #1 三个月点） | 服务“复盘改进”与“发现候选”，替代已停止的 H1、H2。读四项：账户收益页 AI 自主合计（宿主减仓单列，衡量 v0 政策）、AI 买入对比初筛池的个股−池、候选漏斗（每月补证请求 → 通过复核报告 → 资金转入候选的建议，查 `capital_recommendations` 与 `runs`）、账户净值相对中证800全收益与最大回撤及所有者采纳率。若三个月内没有一条资金转入候选的建议，默认改候选材料（如附因子分位或预排补证）后再观察三个月；机械池的 Q5−Q20、Q20−U 只描述，凑满 6 个到期批次前不改初筛规则。 |
| 立场与等待代价 | 首批等价格样本预计 2027-05 到期 | 比较边界与非边界样本，评估 ±5% 边界、参考检查点和外部条件的效果。A3 累计 60 条 120 日观测后，对照固定 25/50/25 情景权重下的门槛与分组，再决定是否保留模型概率。 |
| 议程与接续研究 | 2026 年报披露后首批新覆盖期样本 | 抽查“无法判断”占比和“已发生”中沿用旧问题的比例。议程真实关闭时核对后续研究是否停止继承，样本成熟后决定是否接入周任务。见[接续研究与归因](research.md#接续研究议程账本与归因)。 |

### 架构减负与调度解耦

2026-11-30 立项。属 A/B/D/F/G 类工程减负与可用性解耦，直接保障[产品目标](../PRODUCT.md#目标与成功标准)中收盘“形成判断”的准时可用与“复盘改进”双路径记分的连续推进；目标边界见[系统架构](../ARCHITECTURE.md#架构减负与调度解耦)。按[体验原则](../PRODUCT.md#体验原则)，本工作包零新增所有者待办或首屏概念，删去 Web 账户操作遇本机代理超时带来的额外回执排查负担，以及 `.env.web` / `.env.tools` / `web-owner-proxy` / `owner.json` 凭据维护。各阶段在完成代码的同一提交内同步改写对应的现行手册，不提前把未上线能力写入运行文档。

**2026-11-30 已获所有者当次明确授权**。S3 可新增 `worker-fast` 生产服务。S4 可修改宿主 Nginx `stock.conf`，仅限将 `location = /mcp` 的上游从 `a-share-research-tools:8621` 切至 `a-share-research-web:8620`、新增精确 `location = /account/evidence`（沿用 `location /` 的 `proxy_pass`、`Host`、`Early-Data` 与 `proxy.conf`，仅将 `client_max_body_size` 放宽至 `28m`），以及回退时恢复原路由与上传上限。按 [AGENTS.md 授权条文](../AGENTS.md#授权)执行，S3 发布前（新增生产服务前）同步在该授权条文记明本次授权。

| 阶段 | 交付与同步更新文档 | 验证、兼容与回退 |
|---|---|---|
| **S1 记分独立容错与资金快照复核** | 与“资金决定记分口径”协调排期。每轮调度用独立异常捕获推进 `capital_scoring.advance_all()`，与 `capital_decide.tick` 的“消费了决策任务”返回值解耦，防止后续队列饥饿。无待推进改变建议、已追平或仍处于冷却时走纯 SQL 快路径，零网络返回。16:35 前一律以昨日为 `through`，无需先查当日是否为交易日，避免访问未缓存的交易日历及 15:00–16:30 误写 `capital_simulations.error`。失败或未追平的模拟行在任何时段（包括 16:35 前）均执行退避冷却。纯 SQL 快路径同步比对有效出入金事件 ID 集合，覆盖补记与作废流水。集合变化、新决策完成或失败、跨日或越过 16:35 时即时穿透冷却。`capital_snapshot.freeze()` 将 `trading_days`、`fetch_monitor_price_quotes`、`capture.holding_quote`（含停牌股 `last_close`）及 `nav.pool_high_water` 所需历史行情拉取全部移出读事务。第二段短事务复核 `account_id`、`account_scope`、`account_books.version`、`activation_id` 与持仓代码集合，变化则重取、超限中止。保留 `freeze()` 填充 `evidence_refs.report_ids`，由 `capital_material.prepare()` 在组卡事务中按 `sorted(holdings)` 以实际读取的持仓卡 `report_id` 覆盖该字段（不做 `close_day` 表迁移）。同步更新 `ARCHITECTURE.md`。 | B 类验证。生产副本对同一冻结样本核对现金、股数、税费与差额逐项一致。验证零网络快路径、交易日与非交易日的 16:35 前均以昨日为上限、各时段失败或未追平时退避、补记和作废及其他触发条件即时穿透、后续队列可继续消费。验证运行期模型调用失败或无排队决策时旧建议照常推进（启动期模型预检解耦归 S3），组卡期间并发发布新报告时建议引用与模型输入卡片版本一致，以及快照复核发现变化时触发重取。 |
| **S2 内部权限代码侧拍平** | 保留浏览器 GitHub 会话、`/oauth/*`（PKCE S256）与宿主 Bearer PAT 及独立 `key_id`/`grant_id` 审计去重。上线前核实生产库零活跃 `research` key，启动期与 `/ready` 均断言该条件，缺库或缺表时不自动建库，缺库时 `/ready` 仍返回 503。`tools/server.py` 的 `/ready` 将原有条件校验的 16 张账户、政策与资金表及相关列改为无条件校验。数据库保留 `api_keys.role` 列、`CHECK` 约束与触发器（新建 PAT 默认填 `assistant`，保持旧镜像兼容）。代码侧移除内部三角色权限拦截与 `ASHARE_TOOLS_ACCOUNT_SHADOW_ENABLED` 开关。`account/ledger.py`、`web.py` 的 `_holdings_actions` 与 `tools/registry.py` 拍平 `assistant` 角色判断后，仍由 `tools/remote_mcp.py` 长期拒绝 `owner` 凭据，守住外部边界。以下两处 `owner` 隔离保留至 S4 退役 `owner.json` 与 `ASHARE_OWNER_TOKEN`：`oauth_store.py`/`web.py` 的 `/connections` 列表与撤销排除 `owner`，`policy/registry.py` 本地 `owner=True` 登记与激活仍校验 `owner` 角色。同步更新约 43 个测试文件及 `a_share_research/tools/README.md`、`ops/clients/README.md`、`ops/clients/prepare.py`、`skill/a-share/SKILL.md`（及宿主 5 份副本）、`docs/research.md`、`README.md`。 | B/F 类验证（免库迁移）。从 `compose.yaml` 移除该开关会改变配置哈希，发布须带 `--allow-config`。验证活跃 `research` key 断言、缺库 503、缺表与缺列检查及三处 `owner` 边界。验证已登记远程网页客户端及五大本地宿主、`ashare` CLI、Hermes 定时脚本原凭据零改动可用，已撤销旧 key 永久失效。**跨 S2 回退**：回退到 S2 前镜像（如 `daeed2a`）时，须以前向提交同时恢复 `compose.yaml` 的 `ASHARE_TOOLS_ACCOUNT_SHADOW_ENABLED`（确保 `.env` 为 `1`）及 `deploy.py` 的 `_tools_config()` `allowed` 条目，并带 `--allow-config` 发布，防止旧 `tools` 静默关闭账户能力。Claude.ai 网页端 OAuth 授权保留为所有者非阻塞观察。 |
| **S3 Worker 快慢双进程分槽** | 慢槽沿用 Compose 服务 `worker` 与容器 `a-share-research-worker`（`--lane slow`，保持 `ops/hermes/a-share-scoring.py` 与 `README.md` 所列入口连续可用），新增 `worker-fast` 服务与容器 `a-share-research-worker-fast`（`--lane fast`），重分配 CPU 配额并同步适配 `deploy.py` 管理双 worker 及首次由单 worker 到双 worker 的过渡。两槽均含模型与非模型任务：快槽 `capital_decide` 与 `capital_scoring`/`price`，慢槽 `research` 与 `scans`（16:37 披露扫描）/`batches`/`consensus_backfill`。两槽启动期 `preflight()` 失败均降级为 `model_ready=False`，跳过模型任务并保留 `queued`，继续推进非模型任务。降级期间定期复探，预检恢复后自动消费留队模型任务。普通 `runs` 改为 `UPDATE … WHERE status='queued' RETURNING` 原子领取（排除 `request_id IS NULL` 的 CLI 任务），`service.submit_price` 校验 `request_id` 非空，`recover()` 仅回收本槽任务。跨进程 PDF/CPU 重作业由 `sources.py:_pages()` 在缓存未命中分支用 `DATA_DIR/.pdf-extract.lock` 的 `fcntl.flock` 与锁内二次检查缓存限 1 槽。`reading.queue_ahead` 与 `run.html` 的 `refresh_key` 按 lane 拆分并计入同槽跨表阻塞态（`capital_decision_tasks`、`scans`、`batches`），保留 `data-key` 轮询。同步更新 `ARCHITECTURE.md`、`AGENTS.md`、`README.md`、`a_share_research/tools/README.md`、`ops/hermes/README.md`。 | B 类验证（配置变更带 `--allow-config`）。构造长深研在途时触发收盘资金决定与价格参考，验证快槽立即启动、首次切换与双进程各自重启互不抢任务、执行中重启无重复发布、CLI 自管任务不被回收。验证两槽模型预检失败时模型任务留队、非模型任务可完成，以及复探成功后无需重启即可恢复模型任务消费。回退至 S3 前镜像时，先停止并移除 `worker-fast`，再启动旧 `worker`，防止旧 `recover()` 与快槽争抢任务。开发实例手机尺寸核对同槽跨表队位与轮询刷新。 |
| **S4 合一 `web` 单镜像、本机无令牌政策激活与发布瘦身** | 将 `/mcp`（含 `remote_mcp` lifespan）并入 `web`，处理 `tests/test_layering.py` 的延迟导入与分层约束。将原 `.env.web`、`.env.tools` 合并到单一 `.env`。`compose.yaml` 保留 `127.0.0.1:8620:8620` 与 `127.0.0.1:8621:8620`，后者兼容宿主本机 `ashare` cron。`web.py` 的 `guard` 豁免 `/mcp` 同源检查，按公网地址规范校验 Host 并接受显式默认端口（如 `:443`）。仅 `/mcp` 的 Host 校验失败返回 421，其余路径维持 403。MCP 资源地址取 `PUBLIC_BASE_URL + "/mcp"`，移除 `ASHARE_PUBLIC_MCP_URL`，`tools/scheduling.py` 通知链接改读 `PUBLIC_BASE_URL`。保留每请求 `ro`/`rw` 连接与 `Gate` 2 个写入/采集并发名额，移除独立 `tools` 容器、`tools_client.py`、凭证 Base64 网页中转、`control.sock` 与 `.tools-paused`，重启瞬间公网 502 由客户端按原 `request_id` 重试。保留 `web-owner-proxy`（grant #13）的 `api_keys` 行作网页进程内审计主体，按 `key_id` 或名称定位，移除对明文 `ASHARE_TOOLS_TOKEN` 的依赖。S4 发布时以数据操作将该行 `token_hash` 置为 `NULL` 以废除外部 Bearer 令牌，保留 `revoked_at` 状态供进程内 `is_active()` 检查。该操作独立于 `MIGRATIONS`，保持 schema `user_version` 不变。网页路径直接调用进程内函数，绕过 `service.requester()`。`/connections` 过滤无 `token_hash` 的 PAT。应急时通过宿主 CLI `api_keys revoke` 关闭 Web 账户写入，由 S4 补齐同一审计主体的 CLI 重新启用操作以恢复写入，恢复时只清除 `revoked_at` 并保持 `token_hash=NULL`。政策登记与激活保持仅限本机 CLI/`deploy.py`，退役 `owner.json` 与 `ASHARE_OWNER_TOKEN`，激活主体记为 `local:deploy`。拆分校验 schema 版本的 `db.open()` 与显式 `db.migrate()`（更新测试夹具、CLI 与 `policy/v0/db.py`）。`agent-runner/runtime.ts` 兼容 `PI_RUNTIME` 指向固定版本根目录或 `@earendil-works/pi-coding-agent` 包目录，切换前核实旧版本目录留存。单镜像沿用 `a-share-research-web:<commit>` 以兼容里程碑核对。**首次发布顺序**。新版 `deploy.py` 先经旧 `tools` 控制接口排空，再仅用 `docker stop` 停止 `a-share-research-tools`，释放 8621 端口并保留容器。确认其余旧进程也已停写后备份，用新镜像显式执行 `python -m a_share_research.db migrate`（调用 `db.migrate()`），随后将 `web-owner-proxy` 的 `token_hash` 置为 `NULL`。等新 `web` 与两个 worker 就绪后，按上述授权改写宿主 `stock.conf`，将精确 `location = /mcp` 的上游切至 `a-share-research-web:8620`，新增精确 `location = /account/evidence`（沿用 `location /` 的 `proxy_pass`、`Host`、`Early-Data` 与 `proxy.conf`，仅将 `client_max_body_size` 放宽至 `28m`），运行 `nginx -t`，通过后 reload Nginx。发布门禁全部通过后才执行 `docker rm` 移除旧 `tools` 容器。同步更新 `README.md`、`ARCHITECTURE.md`、`AGENTS.md`、`a_share_research/tools/README.md`、`ops/clients/README.md`、`ops/hermes/README.md`、`tests/README.md`、`.env.example`、`.env.tools.example`。 | A/B/D/F/G 类验证（配置变更带 `--allow-config`，Pi 版本变更按 D 类验证）。本机开发实例真实浏览器（含手机尺寸）走通登录、首屏、报告阅读、凭证上传、入账与净值页。核对 `/mcp` schema、回执、Host 校验、兼容端口及非 `/mcp` 路径的 403。验证旧 Bearer 失效、CLI 撤销关闭网页账户写入、重新启用后写入恢复且旧 Bearer 仍失效。在生产副本预演迁移，核对旧镜像兼容、阶段失败恢复与回滚时复现固定 Pi 运行时。**首次发布恢复**。S4 版 `deploy.py` 须在 `compose up` 前先给旧 `web` 与 `worker` 打 `rollback-<code>` 标签；`compose up` 会替换 `web`、`worker`、`worker-fast` 容器，首次发布仅保留旧 `tools` 容器。任一步失败时，若尚未执行 `compose up`，直接 `docker start` 原容器即可；若已切换，由人工或回退流程依次执行：（1）若新进程已启动，先停止新 `web` 与两个 worker，释放 8621 并停止写入。（2）用 `rollback-<code>` 镜像、S3 版 `compose.yaml` 和旧环境文件（含合并前的 `.env` 副本）重建 `web`、`worker`、`worker-fast`，待旧库状态恢复后再启动。（3）若已改写宿主 `stock.conf`，恢复原文件（含路由和上传上限），`nginx -t` 通过后 reload。（4）若已将 `web-owner-proxy` 的 `token_hash` 置为 `NULL` 且库结构未升版，用保留的旧 `.env.web` 中的明文 `ASHARE_TOOLS_TOKEN` 计算 SHA-256，定向回写该行的 `token_hash`，无需恢复数据库备份。若 S4 已执行其他 `MIGRATIONS` 升版，须在启动旧进程前恢复发布前备份。恢复会丢失备份后的写入，须按[数据层与迁移治理](../ARCHITECTURE.md#数据层与迁移治理)由所有者确认。（5）启动重建的旧进程，对保留的旧 `tools` 容器执行 `docker start`，并调用 `resume` 解除排空、恢复受理。若失败时旧 `tools` 仍在运行，直接调用 `resume`。**跨边界回退**。旧环境文件（含合并前的 `.env`、`.env.web`、`.env.tools`）保留至 S4 稳定，代理 key 行随审计记录保留。回退至 S4 前镜像须用前向提交一并恢复 `deploy.py`、`compose.yaml`、旧环境文件与宿主 Nginx 路由（含原上传上限），并按上述规则恢复该行 `token_hash` 或发布前备份。旧 `tools` 容器已移除时，由恢复后的发布工具按原配置重建。演练首次发布失败恢复与跨边界回退，验证旧 `tools` 的 `/ready` 返回 200 且网页账户写入恢复可用。 |
| **S5 凭证事务外预检与旧政策投影评估退休** | `account/ledger.submit` 在 `BEGIN IMMEDIATE` 前经 `evidence._directory()` 与 `dir_fd` 打开不可变凭证读取内容并计算 SHA-256，从同一读取内容的 `fd` 执行 `os.fstat` 记录 `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns, st_mode)` 校验文件类型和权限（避免读内容与取元数据之间被替换）。写事务内在 `authorize`、404 与幂等检查之后、`expected_version` 检查之前，复用 `evidence._directory()`（逐级禁止符号链接，校验目录属主和 0700 权限），再以 `os.stat(sha, dir_fd=fd, follow_symlinks=False)` 与 `evidence._check_file()` 核对上述元数据与权限，全程禁止跟随符号链接。内容读取与哈希计算移出写锁，保留 `missing_material` 持久化回执。凭证预检评估同时覆盖 `ledger.initialize`、`ledger.observe`、`position_store.initialize`、`cycle_analysis.initialize`、`cycle_analysis.update` 与 `policy/v0/account_store.initialize`（`account_store.py:41`）的写锁耗时和校验顺序，据实决定这些入口是否一并外移。先在生产副本实测 `policy/v0/account_store.install()` 在只读采集子进程中的耗时（含 `daily_brief` 双会话开销），再决定是否将 `analysis_projection.py` 与 5 个采集器改为直读有类型的持仓/事件投影并一并退休 `install()`，保留 `project()` 与 `state_sha256`。同步更新 `ARCHITECTURE.md`、`a_share_research/tools/README.md`。 | B/F 类验证（加跑 `tests/test_policy_samples.py`）。用同一生产副本核对股数、成本、现金、风险预算、止损档位与裁决逐项一致，记录优化前后 SQLite 写锁持有时长。验证预检后文件替换、符号链接或权限变化时按原检查顺序拒绝，并验证 `missing_material` 回执持久化。 |

### 未排期缺口

银行、保险和券商目前不在研究范围。若有实际需求，先建立各自的财务口径和每类两家公司的评估子集，不把非金融企业的财务表直接套用。

### 固定里程碑

调整日期时在备注写明原因。已交付行的证据列填提交号，供[里程碑任务](../ops/hermes/README.md)核对生产镜像。

| 步骤 | 到期 | 状态 | 证据 | 备注 |
|---|---|---|---|---|
| 资金决定回路 T1–T8 | 2026-11-29 | 已交付 | `02530fe` | 收盘决定、行动页、双路径模拟与纯机械月批上线（补证边界收口 `7810524`、全池候选 `c30d80f`） |
| 12-01 月批验收 | 2026-12-04 | 已交付 | `99e15fe` | T8 切换为纯机械月批，首跑按[首跑清单](#待真实事件的验收)核对 |
| 资金决定记分口径 | 2026-12-18 | 进行中 | — | 服务“复盘改进”，11-29 由“政策 v1 准备”（原定 2027-01-01）改写：多政策模拟轨迹删去（资金池架构不做政策赛马，由双路径模拟比较），脚手架删减对照并入“方法库与契约删减”。11-29 已上线：未执行的同一改变只计首次、宿主减仓与 AI 自主分别合计、AI 买入对比来源批次池与前列等权（见[系统架构](../ARCHITECTURE.md#资金决定回路)）。余项：账户收益页与双路径模拟的净值同口径对账测试；多条建议的增值按冻结本金加权汇总；所有者另行交易的影响单列。须早于首个 3 个月冻结点 |
| 架构收敛 S1：记分独立容错与快照复核 | 2026-12-06 | 已交付 | `daeed2a` | 纯 SQL 快路径、16:35 分界与全时段退避，记分独立于决策消费。事务外拉行情、短事务复核、组卡覆盖持仓 `report_id`。见[架构减负与调度解耦](#架构减负与调度解耦)。 |
| 架构收敛 S2：内部权限代码侧拍平 | 2026-12-13 | 未开始 | — | 保留外部 OAuth、PAT 与库表 `role` 列，三处 `owner` 边界保留至 S4。`/ready` 无条件校验，移除配置开关时带 `--allow-config`。 |
| 架构收敛 S3：worker 快慢双进程分槽 | 2026-12-20 | 未开始 | — | 保留慢槽 `worker`，新增 `worker-fast` 并适配发布过渡。两槽预检失败时继续非模型任务并定期复探，按槽恢复、原子领取、PDF 限并发与跨表队位。 |
| 架构收敛 S4：web 合一单镜像与发布瘦身 | 2026-12-27 | 未开始 | — | 合并 tools 并按已授权方案切换宿主 Nginx，保留 cron 兼容端口与 Gate。退役本机政策令牌，保留进程内账户写入开关，备份后显式迁移并固定 `PI_RUNTIME`。 |
| 架构收敛 S5：凭证预检与旧政策投影评估 | 2027-01-10 | 未开始 | — | 凭证哈希事务外计算，事务内按序复核元数据并保留回执。生产副本实测后决定是否退休 `install()`。 |

## 当前部署

生产数据库为 **v29**（11-29 由 `02530fe` 发布，新增逐建议模拟表 `capital_simulations`；v27 资金建议账本、v28 资金决定任务由 `9d3a3b7` 发布；前驱 v26 为 `51b1c61`，新增 `scheduled_runs`）。判断契约 **17** 于 11-29 随 `b1f3573` 发布：明确金额简写“亿”按亿元核对，不沿用全文金额单位；`c30d80f` 为直接前驱（契约 16）。各契约的判断口径见 [`contract.py`](../a_share_research/contract.py)，逐次切换见发布证据目录下的 `release-state.json`。模型只经 `agent-runner/` 调用，配置在[模型配置档](../a_share_research/model_profile.json)：作者 `openai-codex / gpt-6.2-sol / medium`，复核 `openai-codex / gpt-6.1-sol / high`。12-01 起月批不调用模型。11-18 主模型切换前后的报告分开记分。

生效政策以生产服务的只读查询 [`policy_current`](../a_share_research/tools/README.md#政策登记与切换) 为准。用[本宿主的客户端配置](../ops/clients/README.md#cli-与本机-cron)运行 `ashare --config <client.json> call policy_current`，读取 `activation.id`（当前编号）和 `installed`（实装身份是否一致）。核对某次发布时的状态则看该次 `release-state.json`。

回退按[部署入口](../README.md#回退)重新发布目标提交的镜像。发布工具只保留当前与两级回退镜像（以宿主 `docker image ls` 为准，S2 前回退需按[架构减负与调度解耦](#架构减负与调度解耦) S2 行恢复 `compose.yaml` 与 `deploy.py` 的 `ASHARE_TOOLS_ACCOUNT_SHADOW_ENABLED` 配置并带 `--allow-config`）及最近三份发布前备份（`DATA_DIR/backup-pre-*.db`，现均为 v29）。退回同为 v29 的版本无需恢复备份，已写出的契约 17 报告保持原版本、可读可记分。早于 v29（`02530fe` 之前）的发布前备份已按保留策略轮替，跨 v29 问题只做前向修复；库中已存在知仓记录（`holdings_context=1`），任何版本均须保留知仓门禁（本地研究客户端只读盲研究、Web 代理条件与盲报告筛选条件）。需要关闭 Web 账户写入时，撤销 `web-owner-proxy` grant #13。`.env` 遗留的 `MODEL_*` 键新代码不读，所有者可删；无回退需要。

## 待真实事件的验收

**12 月机械月批首跑（非阻塞）**

1. 核对 MCP 定时提交回执、同月唯一批次与 `screen-v1.4` 规则；Q20、Q5、S10、SQ3 冻结后无研究任务与模型调用。
2. 核对下一交易日入场、未成交现金席位、基准与首次收益，以及 Telegram 送达与去重；验收后清理首跑核验提醒任务及脚本。
3. 初筛于 12-02 09:15 前冻结（月批 12-01 20:00 发起，worker 先处理资金决定与补证研究），否则入场顺延一天。
4. 11-30 收盘后的资金决定首次推进建议 #1 的模拟，核对 `/account/nav` 建议增值行（归因为宿主减仓）与 MCP `simulation`。
5. 12-01 收盘的资金决定仍读批次 2；12-02 收盘的资金决定 `evidence_refs.screening_batch_ids` 为新批次，候选含其 Q20 与 S10 全部可交易名单及组别名次。

其余观察由真实事件触发，未给定截止日的项目不阻塞发布。

- **账户与调度**：继续核对 12-01 月度对比的首次自然执行（查 `scheduled_runs` 的 `status` 与 `error_code`），以及 Claude.ai 网页端 OAuth 授权和 Web 与远程网页端同凭证对账及净值对照 H00906。实盘触发止损或账户快照提醒时核对正文送达，盘中发布时观察止损暂停宽限与恢复。核对五宿主模型实际调用账户读写工具的结果、新成交或收盘后 `/account/nav` 末日总资产与券商快照一致，以及记住设备退出撤销。
- **报告阅读与复核**：在真实手机及 Safari 上观察生产登录后的性能，以及能否在两分钟内找到核心判断、反证、定价缺口和改变判断的条件。以契约 12 上线后头 5 次支持范围内的生产原始单股研究任务为分母，核对复核通过率、失败分类、复核修正轮数与跨公司缓存命中；对产出报告的任务核查引文核验、否定词密度及 `open_questions` 有无漏过实质缺陷，并按风险事件逐条核对首批接续报告的公告引用、统计 `unable` 与 `open` 比例。
- **数据缺口**：上游额度恢复后核对卖方覆盖窗口，待行情可用时复核监控评估标明的行业涨跌幅缺口。逐值公告映射、历史估值水位、波动和行业背景是否值得扩展，取决于能否补足实际研究问题所缺的比较依据，不预设窗口与指标。
