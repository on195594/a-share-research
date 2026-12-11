# a-share-research 声明式基线瘦身与单向无环架构治理设计规格

* **Author:** `on195594`
* **Status:** Approved (Finalized 2026-12-10 — EGM Round 1 & Round 2 Closed)
* **Date:** 2026-12-10
* **Baseline Commit:** [`4861290a`](https://github.com/on195594/a-share-research/commit/4861290a095b02efaca66a3a7070f815679cafaf)

## Overview

本设计规格针对 [`on195594/a-share-research`](https://github.com/on195594/a-share-research/commit/4861290a095b02efaca66a3a7070f815679cafaf) 演进中累积的四类结构性耦合（自然语言字符串充当控制流主键、合仓 `TEMP` 旧浮点表动态投影开销、跨进程/跨语言契约双源手写、静态分层门禁覆盖盲区与模块环路），执行**「离线单调升维切库（`SCHEMA_VERSION = 32`）+ 运行期历史兼容分支与动态探针彻底归零 + 九级细分四层无环强类型治理」**。

系统通过一次性离线转换脚本 `./scripts/cutover_v32.py` 将现役 v31 `app.db` 迁移至 33 张表的声明式基线库（物理移除 16 张遗留/过渡/零引用表，保留活跃表全量记录、事前冻结 SHA-256 证据链、自增序列高水位与前瞻记分队列，旧英文监控回执封存至只读冷归档备份）。切换后，生产代码彻底删除 `db.py` 中 578 行历史迁移链、`policy/v0/` 合仓过渡桥与散落各模块的运行期历史 Schema 探针（`a_share_research/` 与 `agent-runner/` 非测试生产代码净删减 `≥ 4,200` 行），保持 `account/` 纯经济账本边界，并以覆盖全包 100% 存活模块的零环路（0-SCC）静态 AST 门禁与契约表面摘要门禁锁死架构边界，阻断后续 AI 编码会话发生熵增退化。

### 领域专有术语与权威规范索引

各业务子系统的完整金融与统计定义见仓库基线提交下的 [`DESIGN.md`](https://github.com/on195594/a-share-research/blob/4861290a095b02efaca66a3a7070f815679cafaf/DESIGN.md)、[`ARCHITECTURE.md`](https://github.com/on195594/a-share-research/blob/4861290a095b02efaca66a3a7070f815679cafaf/ARCHITECTURE.md) 与 [`AGENTS.md`](https://github.com/on195594/a-share-research/blob/4861290a095b02efaca66a3a7070f815679cafaf/AGENTS.md)（其初始导入提交为 `a350030c`），本文涉及的专有工程代号定义如下：

| 术语 / 代号 | 本文语境下的工程定义 |
|---|---|
| `V0 / V1 / V4 / V5` | `validation.py` 前瞻验证指标：`V0` 为盲研结论收益区分度，`V1` 为关键盈利预测误差，`V4`（`score_stances`）为建仓立场与触发价兑现度，`V5`（`score_agenda`）为待核查议程命中度（`V2` 估值区间由 `A3` 承接，`V3` 未独立设项）。 |
| `H1 / H3` 与 `A3` | `hypotheses.py` 假说检验（`H1` 为历史批次模型强制排序 `TOP` vs `BOTTOM` 超额差，`H3` 为同公司续研增值检验）；`zones.py` 的 `A3` 为三情景估值定价带跨期校准统计。 |
| `Q20 / Q5 / L5 / S10 / SQ3 / SL3` | `batches.py` 初筛批次编组：大盘机械候选池 `Q20`、历史大盘机械前五 `Q5`、历史模型选定五席 `L5`；小盘机械候选池 `S10`、历史小盘机械前三 `SQ3`、历史小盘模型选定三席 `SL3`。 |
| `515800` | 中证800ETF，系统中作为闲置资金的准现金基准仓位（计入组合市值分母与修正 Dietz 净值，无个股估值框架与个股双档止损线）。 |
| `account_scope` 与单绑定账本 | `account_books.account_scope` 标识账本范围（`'real'` 实盘账户或 `'paper'` 演练账户）；全库通过部分唯一索引强制最多一个 `is_bound = 1` 的活跃绑定账本供监控与资金回路读取。 |
| `双卡开仓门禁` | `ready_set.py` 规则：候选股须具备两张认知隔离的正式盲研报告（首卡与独立盲研二检卡）且无未核销的 `severity >= 2` 重大扫描公告，方可进入新开仓就绪集。 |
| `Signal A` | `event_discovery.py` 基于全市场重大披露事件自动触发的候选股发现盲研队列。 |
| `周期 L3 / Tier` 与 `position_distributions` | 股票持仓周期分析（`CycleAnalysisState`）中的个股论点证伪监测条件（`L3`）与分档止盈退出状态（`Tier`）；`position_distributions` 为从 `account_journal` 重放提取的该周期已入账现金分红与送转股事件列表（非独立数据库表）。 |
| `双路径模拟检查点` | `capital_simulations` 对已冻结收盘资金建议同时跟踪“采纳建议组合”与“维持原状基准组合”在 3/6/12 个月窗口的单位净值对照点。 |
| `calls.prompt_base` 提示还原链 | `calls` 表为节省重复前缀存储采用的三层增量差分链（`prompt_blocks` 静态块 + `prompt_base` 父调用引用 + 本轮增量消息），由 `integrity.py` 逐条重放校验 SHA-256。 |
| `ModelProfile` / `ActiveProfile` | `model_profile.py` 定义的模型角色路由与运行预算配置；`ActiveProfile` 为合并 `DATA_DIR/models.json` 热覆写后的生效快照，其 `.limits` 包含 `model_calls`、`run_seconds`、`acquisition_seconds`、`acquisition_rounds`、`explore_tool_calls`、`repair_extra_tool_calls`、`fetch_calls`、`no_progress_rounds`、`review_rounds`、`full_rewrites_per_invalid_patch`、`capital_decision_attempts`、`capital_research_requests`。 |
| `evidence_delta` | `research_mcp.py` 取证工具返回给 `agent-runner/research.ts` 的结构化回执位（`0 | 1`），标识本轮调用是否获取了此前未见的新证据；连续 `no_progress_rounds` 轮为 `0` 时提前终止取证阶段。 |
| `JUDGMENT_CONTRACT` 与 `D1` | `contract.py` 固化的盲研提示词与输出结构契约版本号（基线 `4861290a` 时现役为 `26`，本治理方案已递增至 `27`）；`AGENTS.md` `D1` 规则要求仅当模型可见输入材料或输出 Schema 实质变更时递增契约号，并在发布后完成评估集回归。 |
| `pi` 与 `Hermes` | `pi` 为 `agent-runner` 调用的底层多模型流式工具采样客户端库（严格采样模式要求 JSON Schema 零 `$ref` 且可选属性不带冗余 `null` 联合）；`Hermes` 为宿主机定时调用 MCP 工具并投递通知的外部调度代理。 |

## Problem Statement

在基线提交 [`4861290a`](https://github.com/on195594/a-share-research/commit/4861290a095b02efaca66a3a7070f815679cafaf) 下，`a_share_research/` 包含 **127 个 `.py` 文件共 35,627 行**（不含 7 个 `__init__.py` 为 120 个文件共 35,583 行），`agent-runner/` 包含 **6 个非测试 `.ts` 文件共 873 行**。核心金融计算与盲研认知隔离谓词本身工作稳定，但存在四类架构耦合与退化温床：

1. **为兼容历史记录而以自然语言字符串驱动控制流，且散落运行期历史探针**：
   * `research.py:378` 通过比对默认提问全文相等决定是否启用 `checking.py:182` 的同覆盖期估值锚点漂移校验；`validation.py:110` 通过精确匹配 **90 字符**中文常量 `BATCH_QUESTION` 划分 V0 记分队列；
   * `scans.py:118` 通过检查报告正文不含子串 `"无法判断"` 判定扫描公告结案，当正文出现正常历史对比陈述时即触发假阳性阻断，拦截双卡开仓门禁；
   * `policy/v0/` 将风控状态拼接为英文句子写入 `policy_evaluations`，再由 `template_filters.py:54-183` 用 **130 行**正则与键值切分反向解析并按中文渲染文本去重；`stance.py:23` 与 `policy/v0/monitor_research.py:92` 甚至残留了将已退役 `"等证据"` 当作可执行或加仓触发器的反向旧分支；
   * `batches.py:58-73` 按 5 个历史版本字符串对 8 个分散旧列做条件拼装；`db.py`、`service.py`、`validation.py`、`scans.py`、`policy/registry.py` 等 8 个模块仍保留每次查询执行 `PRAGMA table_info` 或兼容 `shadow` 模式、`v7` 旧扫描摘要、`'research'` 旧密钥角色的运行期探针。
2. **合仓过渡桥造成双轨投影开销与账本/策略耦合**：
   * 2026-11-12 引入 `account/` 不可变 `Decimal` 事件账本后，`policy/v0/` 仍查询旧 `REAL` 浮点表。每次只读监控均由 `policy/v0/account_store.py` 与 `account/analysis_projection.py` 正则改写 DDL 创建 6 张 `TEMP` 表、借助 `account_projection_ids` 伪造旧整数主键并将 `Decimal` 降级为 `float` 写入临时表；
   * 策略分类元数据 `framework` 被混入不可变会计批次 `account_batches.request.position_entries`，新开仓股票一旦漏填框架即在监控阶段返回 `409 PolicyProjectionGap`，迫使所有者使用 `void_event_ids` 作废重提真实成交流水；
   * 主库残留 6 张零引用死表、6 张浮点镜像表与 4 张合仓桥接表，`db.py:158-735` 保留了 **578 行** `_migrate_v1..v31` 迁移代码且反向导入活跃业务模块，进程内仍保留 `dict(exit_code, stdout, stderr)` 伪 CLI 包装及重复的旧浮点 PME 月报 `policy/benchmark.py`。
3. **跨进程与跨模板边界契约双源维护**：
   * `agent-runner/research.ts` 硬编码了 12 个业务取证工具名数组（`repairEvidence`、`authorEvidence`、`computes`）；
   * `prompts/capital_decide_system.j2` 硬编码了 `至多 2 家`、`4 轮`、`200 字`、`至多 4 个`、`3pp` 等限额，且 `capital_recommendations.py:110` 在导入期静态绑定默认 `PROFILE`，与 `DATA_DIR/models.json` 运行期配置覆盖脱节；
   * `research_mcp.py:43-140` 用 **98 行**手写字典维护提交工具 JSON Schema，与 Pydantic 核验模型双源并存。
4. **静态分层门禁存在盲区、有状态业务层内部成环且推式认知边界无类型锁**：
   * `a_share_research/*.py` 64 个非 `__init__` 顶层模块中有 **51 个**未纳入 [`tests/test_layering.py`](https://github.com/on195594/a-share-research/blob/4861290a095b02efaca66a3a7070f815679cafaf/tests/test_layering.py) 的导入方向断言，`test_pure_module_imports` 跳过了函数体延迟导入，且包内存在 `[capital_snapshot, overview, reading, ready_set, scans, service]`、`[hypotheses, validation]`、`overview <-> template_filters`、`tools/registry <-> tools/scheduling` 等多组强连通循环导入；
   * `db.create_run()` 与 `service.submit()` 以无类型 `dict` 构造 `runs.request`，缺乏编译/校验期阻断向盲研请求推入持仓快照或自由文本锚点的类型硬锁；`JUDGMENT_CONTRACT` 缺乏绑定提示词与工具 Schema 表面变更的自动摘要门禁；
   * `policy/v0/market_quotes.py`、`companies.py`、`sources.py`、`event_discovery.py` 与 `web.py:387-393` 散落直连外部 HTTP；`web.py` 膨胀至 **1,400 行**（含 26 处裸 SQL）。

## Goals

* **G1（真实账本、在仓风控与前瞻记分零偏差延续）**：离线切库前后，真实账户现金、持仓股数、参考成本、两档止损价（含切账前期初持仓与准现金 `515800`）及开户以来 34 位精度 `Decimal` 逐日修正 Dietz 单位净值序列按各自原生类型 **逐项精确相等（`==`）**；存量正式盲研报告的 `V0`、`V1`、`V4`、`V5`、`H3`、`A3` 成熟样本数与得分、跟踪中批次（1–3）各组收益与 `H1` 得分、已冻结资金建议模拟检查点 **精确一致**（`scans.open_events()` 除显式核验解锁的历史 `"无法判断"` 假阳性外完全一致），全部事前冻结记录的 SHA-256 哈希链与自增主键单调水位零倒退。
* **G2（运行期历史兼容彻底清零与确定性代码减法）**：生产运行期代码彻底清零旧表投影桥、`mirror`/`shadow` 分支、`_migrate_v1..v31`（578 行）、`report` v1 死适配器、反向 `"等证据"` 策略分支及全部运行期 `PRAGMA table_info` 历史探针；物理删除 **16 张**遗留/过渡/死 SQLite 表（现役 49 张收敛至 33 张声明式基线表，设定单调纪元版本 `SCHEMA_VERSION = 32`）；扁平化并内聚 `policy/` 模块；`a_share_research/` 与 `agent-runner/` 非测试生产代码净删减 **≥ 4,200 行**。
* **G3（纯经济账本解耦与推拉双向强类型控制流）**：保持 `account/` 100% 纯经济账本职责（实时写接口维持严格 `extra="forbid"`），将股票周期开仓策略基线与分红核对水位收敛至 `CycleAnalysisState.policy_baseline`；用严格判别联合 `RunRequest` 单源派生 `runs.intent` 关系列并在类型层物理封死盲研请求的持仓/自由文本注入通道；新报告文档核销（`sources[].disposition`）、资金补证引用（`ResearchAskTarget` 整数索引）、批次跟踪编组（`batches.groups`）及监控告警（`Escalation` / `DataGap` 单源渲染判别联合）全面采用强类型结构。
* **G4（跨边界高内聚单源契约与提示词前缀缓存不变量）**：`research_mcp.py` 与 `capital_decide.py` 共用 `core/json_schema.py` 从严格 Pydantic 模型单源生成 `pi` 兼容工具 Schema；在既有 `research://run/context` 中直接下发阶段工具能力表 `stage_tools` 与 `compute_tools`（彻底清空 `agent-runner/research.ts` 全部 12 个硬编码业务工具名，同时不新造多余跨进程文案资源）；研究阶段 `*_system.j2` 保持跨公司零单任务动态参数并由单元测试断言 `(system_prompt, tools)` 跨公司字节恒等。
* **G5（全包零环路 DAG、Default-Deny 分层门禁与防退化校验锁）**：建立覆盖 `a_share_research/**/*.py` **100% 存活模块（113 个）**的严格偏序无环依赖拓扑（`Tier 0 → Tier 1 → {Tier 2A, Tier 2B} → Tier 2C-1 → Tier 2C-2 → Tier 2C-3 → Tier 2D → Tier 3`，全包 Tarjan 强连通环数 `== 0`）；完整保留并收紧既有 [`tests/test_layering.py`](https://github.com/on195594/a-share-research/blob/4861290a095b02efaca66a3a7070f815679cafaf/tests/test_layering.py) 全部防线（含 Web 启动零加载 `pandas`/`numpy`/`tushare`/`akshare`/`core.providers`/`policy.monitor_engine`/`tools.registry`）；新增 `JUDGMENT_CONTRACT` 表面 SHA-256 摘要门禁与 `BASELINE_SCHEMA_V32` 冻结同构门禁。

## Non-Goals

* **NG1**：不引入 SQLAlchemy 等 ORM 或通用 Repository 仓储包装类，有状态子系统继续基于 `db.py` 连接直接执行参数化 SQLite 查询。
* **NG2**：不构建多策略动态插件注册或运行时多版本策略并存框架。
* **NG3**：不将财务科目口径定义（`material.METRICS`）、取证工具业务边界描述、核验纠错提示或 `agent-runner` 循环内建的协议级阻断短句抽离为外部 YAML / 远程文案字典。
* **NG4**：不拆分前后端分离 SPA，不改动三情景估值公式、立场门槛公式、修正 Dietz 净值公式及 `V0/V1/V4/V5/H1/H3/A3` 统计判据本身，不在 `pyproject.toml` / `Dockerfile` 中引入新的第三方运行时或构建依赖。

## Resolved Decisions

* **[2026-12-10] 离线升维切库、历史不可变证据链保护与反过渡工程裁决**：
  1. **存储与证据链**：采用离线单调切库（`SCHEMA_VERSION = 32`）。`./scripts/cutover_v32.py` 物理移除 16 张废弃/过渡表并将旧英文 `policy_evaluations` 封存至冷备库，同时以 `max(source_seq, source_max_id, target_max_id)` 保持 `sqlite_sequence` 单调递增（杜绝新评估 ID 与历史引用撞车）；原样全量迁移 `policy_versions`、`policy_activations` 及全部活跃业务表记录且**零字节改动已冻结 JSON 载荷**，通过关系列 `runs.intent`、物化 `CycleAnalysisState.policy_baseline`、回填旧 `scans.summary` 及转换 `batches.groups`/`h1_meta` 实现运行期 0 历史探针。
  2. **反过度工程化收敛**：不新造 `research://runner-config` / `capital://runner-config` 资源与远程文案模板（直接在既有 `research://run/context` 增补 10 行 `stage_tools` / `compute_tools` 元数据）；单用户 Web 鉴权不拆出 `session_store.py` 与 `web_oauth.py`（会话 SQL 并入既有 `oauth_store.py`，路由统一收口至单一 `web_auth.py`）；不新建两行字符串的 `prior_question.j2` / `feedback_question.j2`；将 `risk_policy`、`risk_budget`、`risk_gates` 内聚为单一 `policy/risk.py`。

## Critical User Journeys (CUJs)

### CUJ 1: 跨容器双阶段离线切库与 Parity Gate 零偏差核验

* **Given**: 停机维护窗口内的 v31 生产容器环境、数据库副本 `app.db` 与行情缓存目录 `DATA_DIR`。
* **When**: ① 在切换镜像前的 **v31 现役运行环境**中挂载执行 `uv run python scripts/cutover_v32.py --export-baseline baseline_v31.json --source app.db --data-dir DATA_DIR`（直接调用 v31 真实净值、监控止损与记分引擎冻结基准快照）；② 在 **v32 新镜像环境**中执行 `uv run python scripts/cutover_v32.py --source app.db --target app_v32.db --data-dir DATA_DIR --verify-baseline baseline_v31.json` 及 `uv run python -m a_share_research.integrity`。
* **Then**: `app_v32.db` 精确包含 33 张基线表且 `PRAGMA user_version == 32`；`sqlite_sequence` 中 `policy_evaluations` 起始水位严格高于旧库历史最大 ID；`PRAGMA foreign_key_check` 与 `integrity.check()` 零错误通过；切库前后现金、每只持仓股数、参考成本、两档止损价、34 位 `Decimal` 逐日修正 Dietz 单位净值序列、`V0/V1/V4/V5/H1/H3/A3` 记分结果与 `capital_simulations` 检查点逐项 `==` 精确相等。

### CUJ 2: 纯经济交割单无阻断入账与旁路周期政策监控

* **Given**: 所有者在券商买入一只新股票（或准现金 `515800`）后通过 Web 或 MCP `account_submit` 提交真实交割单对账，随后触发 `policy_monitor`。
* **When**: `account/ledger.py` 以严格 `extra="forbid"` 校验经济金额、股数与期末快照平账并原子落库（不依赖行业缓存，不因策略框架缺失拒收真实成交）；若该新开仓非 `515800` 股票尚未建立 `CyclePolicyBaseline`，所有者或助手调用 `account_cycle_analysis_initialize` 绑定框架与开仓止损参数而无需 `void_event_ids` 作废任何成交事件，后续每次 `account_cycle_analysis_update` 自动前向继承该 `policy_baseline`。
* **Then**: 监控全程不创建任何 `TEMP` 表、不访问 `account_projection_ids`、不发生 `Decimal -> float` 降级；已初始化周期直接由 `policy/monitor_engine.py` 纯函数叠加经济流水与分红送转事件重算参考成本与止损线，未初始化新周期输出结构化 `DataGap(field="framework")`，Web 与 `tools/advisor_text.py` 直接调用 `policy/models.py` 单源 `render_zh()` 渲染并按带 `code` 的 `dedup_key` 精确去重。

### CUJ 3: 强类型 `RunRequest` / `runs.intent` 与文档级 `disposition` 消除正文子串误判

* **Given**: 某候选股存在 `severity >= 2` 的扫描公告，新盲研任务以严格 `EventReviewRun` 入队，模型在 Contract 27 已读公告 `sources` 条目中标记 `disposition: "included"`（或对无关紧要公告标记 `"immaterial"`），并在正文中正常撰写*“前次季报因缺少分部明细无法判断，本期公告已披露明细确认风险解除”*。
* **When**: 模型通过 `core/json_schema.py` 单源导出的静态 `submit_draft` 工具提交报告，`checking.py` 按 `runs.intent` 校验估值锚点与事件文档 `disposition`，`report.event_evidence()` 与 `ready_set.py` 判定公告核销状态。
* **Then**: `"included"` 与 `"immaterial"` 均准确判定为已结案（其中 `"immaterial"` 不强制要求正文引文），`"unable"` 判定为未结案，存量 Contract ≤26 报告（`disposition is None`）走无子串否决的引文与账期覆盖推导；正文中的“无法判断”历史对比句不再触发误判阻断，且盲研变体在 `RunRequest` 类型与 SQLite `CHECK` 双重约束下物理无法混入持仓快照。

### CUJ 4: 既有 `research://run/context` 单源工具表驱动 `agent-runner` 与前缀缓存恒定

* **Given**: 所有者在 `DATA_DIR/models.json` 中调整 `capital_decision_attempts`，或在 `research_tools.py` 新增一个取证工具并登记其阶段归属。
* **When**: Worker 启动任务，研究阶段 `*_system.j2` 以零单任务动态参数渲染并通过既有 `research://run/context` 下发 `stage_tools`（含 `repair` 阶段 `fallback_submit: "submit_draft"`）与 `compute_tools`；资金决定阶段向 `capital_decide_system.j2` 注入静态 `ModelProfile.limits`。
* **Then**: 同阶段跨公司研究任务的 `system_prompt`、`tools` 与 `sessionId` 字节 100% 恒定；`agent-runner/research.ts` 在零硬编码业务工具名下准确执行阶段工具过滤、`compute_tools` 免扣 `fetch_calls` 额度以及 `submit_patch -> submit_draft` 校验失败降级回退。

### CUJ 5: 零环路 AST 分层门禁与契约表面摘要门禁阻断 AI 编码退化

* **Given**: 后续 AI 会话尝试新建未在 `TIER_MAP` 登记的 `.py` 文件、在 `Tier 0` 内调用 `os.getenv` 或 `Path.read_text`、在 `Tier 2` 同层制造循环导入、在 `web*.py` 内使启动期加载 `core.providers` 或调用 `.execute(`，或修改 `prompts/explore_system.j2` / `DraftInput` 字段却未递增 `JUDGMENT_CONTRACT`。
* **When**: 执行 `uv run pytest tests/test_layering.py tests/test_judgment_contract.py tests/test_db.py`。
* **Then**: 测试立即定位违规文件/行号或失配的契约表面 SHA-256 摘要并失败退出，将架构腐蚀拦截在提交前。

## Technical Plan (Architecture)

### 1. 四层九级无环领域隔离拓扑（Zero-SCC 4-Tier DAG）

保留单镜像三容器（`web`、`worker`、`worker-fast`）+ SQLite WAL + Node 24 原生 TypeScript `agent-runner` 的物理部署结构。包内 **113 个存活 `.py` 模块**（基线 127 个减去删除 33 个、加上新建 19 个）按状态副作用与领域边界划分为严格偏序层级（**高层仅可导入低层，每层内部由 Tarjan 算法强制 0 强连通环**）：

```mermaid
flowchart TD
    subgraph T3["Tier 3: Entrypoints, Presenters, MCP/CLI Tools & Ops (13 modules, non-ops 0 SQL)"]
        T3Web["web.py / web_auth.py / web_account.py (0 SQL, 0 pandas, 0 core.providers at import)"]
        T3Tools["template_filters.py / tools/__init__.py / tools/advisor_text.py / tools/scheduling.py / tools/registry.py / tools/remote_mcp.py"]
        T3Ops["worker.py (0 SQL) / integrity.py / backup.py / deploy.py"]
    end

    subgraph T2["Tier 2: Stateful Domain Subsystems (39 modules, Strictly Acyclic Sub-Tiers)"]
        T2D["Tier 2D Application Facade (1): service.py (no Tier 0..2C module may import service.py)"]
        T2C3["Tier 2C-3 Views, Candidates & Capital Loop (8): reading / capital_recommendations / overview / candidates / capital_snapshot / capital_material / capital_scoring / capital_decide"]
        T2C2["Tier 2C-2 Scans, Discovery, Screening & Scoring (10): scans / ready_set / event_discovery / screening / backtest / validation / hypotheses / zones / judgment_scoring / capital_quotes"]
        T2C1["Tier 2C-1 Policy Stateful Services (4): policy/registry / policy/account_view / policy/presentation / policy/service"]
        T2A["Tier 2A Account Ledger (6): account/evidence / position_store / cycle_store / ledger / audit / nav"]
        T2B["Tier 2B Blind Research Core (11): prompts / material / checking / reviewing / drafts / eval_report / model_profile / runner_process / research_tools / research_mcp / research"]
    end

    subgraph T1["Tier 1: Storage, Auth Stores, Predicates, Factor DF & External Gateways (27 modules)"]
        T1DB["db.py (0 intra-pkg imports) / research_queries.py / skill_bundle.py / screening_factors.py / api_keys.py / oauth_store.py / oauth.py / login_token.py"]
        T1GW["core/providers/* (http_common + TuShare + Sina + Cninfo + GitHub OAuth) / companies.py / market.py / sources.py / conditions.py / industry.py / evidence.py / disclosure_checks.py / price.py / consensus_backfill.py"]
    end

    subgraph T0["Tier 0: Pure Scalar Core & Domain Calculators (33 modules: 0 SQL, 0 I/O, 0 Env, 0 pandas)"]
        T0Core["__init__ / core/{__init__,boards,stock_codes,trading_costs,account_nav,json_schema,market_data} / gate / contract / tools/control"]
        T0Research["report / forecasts / valuation / stance / agenda / batches / charts"]
        T0Acct["account/{__init__,reconciliation,positions,cycle_models} (never imports policy/*)"]
        T0Pol["policy/{__init__,identity,domain,framework_catalog,models,risk,position_size,portfolio_scenario,research_cards,monitor_engine} / capital_simulation"]
    end

    T3 --> T2D
    T2D --> T2C3
    T2C3 --> T2C2
    T2C2 --> T2C1
    T2C2 --> T2B
    T2C1 --> T2A
    T2A --> T1
    T2B --> T1
    T1 --> T0
```

全包 **113 个存活 Python 模块**（`33 + 27 + 6 + 11 + 4 + 10 + 8 + 1 + 13 = 113`）在 `tests/test_layering.py` 中采用 **精确路径枚举（Default-Deny，任何未登记新文件直接报错）**，其分层归属与横向隔离硬约束如下：

| 层级 | 穷举归属模块（相对 `a_share_research/`） | 允许导入范围与子域横向隔离硬约束 |
|---|---|---|
| **Tier 0 `Pure Core & Calculators`**（33 个） | `__init__.py`、`core/{__init__,boards,stock_codes,trading_costs,account_nav,json_schema,market_data}.py`、`gate.py`、`contract.py`、`report.py`、`forecasts.py`、`valuation.py`、`stance.py`、`agenda.py`、`batches.py`、`charts.py`、`tools/control.py`、`account/{__init__,reconciliation,positions,cycle_models}.py`、`policy/{__init__,identity,domain,framework_catalog,models,risk,position_size,portfolio_scenario,research_cards,monitor_engine}.py`、`capital_simulation.py` | 仅允许导入 Python 纯计算标准库白名单、`pydantic`、`jinja2`（无文件加载器）与 `Tier 0`（内部 0 环）；**子域横向隔离**：`core/*` 禁导顶层与 `account`/`policy`；`account/*` 禁导 `policy/*` 与研究模型；研究纯模型（`report..charts`）禁导 `account/*` 与 `policy/*`；**0 处** SQL、磁盘 I/O、网络、`os.environ`/`os.getenv`、`pandas`/`numpy`。 |
| **Tier 1 `Storage, Auth, Factor DF & Gateways`**（27 个） | `db.py`、`research_queries.py`、`skill_bundle.py`、`screening_factors.py`、`core/providers/{__init__,http_common,tushare_common,tushare_financials,tushare_fundamentals,tushare_quotes,tushare_valuation,sina_quotes,cninfo_disclosures,github_oauth}.py`、`companies.py`、`market.py`、`sources.py`、`conditions.py`、`industry.py`、`evidence.py`、`disclosure_checks.py`、`price.py`、`consensus_backfill.py`、`api_keys.py`、`oauth_store.py`、`oauth.py`、`login_token.py` | 仅允许导入 `Tier 0` 与 `Tier 1`（内部 0 环）；`db.py` **0 处**包内导入；`core/*` 禁导顶层业务模块；`core/providers/__init__.py` 保持空白，且 `companies.py` 与 `oauth.py` 仅在运行期网络函数内延迟导入具体 Provider，确保 Web 导入期 `a_share_research.core.providers` 不进入 `sys.modules`。 |
| **Tier 2A `Account Ledger`**（6 个） | `account/{evidence,position_store,cycle_store,ledger,audit,nav}.py` | 仅允许导入 `Tier 0`（不含 `policy/*`）、`Tier 1` 与 `Tier 2A`（内部 0 环）；物理绝缘于 `policy/*`、`Tier 2B`、`Tier 2C*`、`Tier 2D`、`Tier 3`。 |
| **Tier 2B `Blind Research Core`**（11 个） | `prompts.py`、`material.py`、`checking.py`、`reviewing.py`、`drafts.py`、`eval_report.py`、`model_profile.py`、`runner_process.py`、`research_tools.py`、`research_mcp.py`、`research.py` | 仅允许导入 `Tier 0`（不含 `account/*` 与 `policy/*`）、`Tier 1` 与 `Tier 2B`（内部 0 环）；物理绝缘于持仓账本、策略与上层编排。 |
| **Tier 2C-1 `Policy Stateful`**（4 个） | `policy/{registry,account_view,presentation,service}.py` | 仅允许导入 `Tier 0`、`Tier 1`、`Tier 2A` 与 `Tier 2C-1`（内部 0 环）；严禁导入 `screening`、`scans`、`Tier 2B`、`Tier 2C-2..2D`、`Tier 3`。 |
| **Tier 2C-2 `Scans, Screening & Scoring`**（10 个） | `scans.py`、`ready_set.py`、`event_discovery.py`、`screening.py`、`backtest.py`、`validation.py`、`hypotheses.py`、`zones.py`、`judgment_scoring.py`、`capital_quotes.py` | 允许导入 `Tier 0..2C-2`（内部 0 环）；保持既有禁令：`ready_set.py` 与 `event_discovery.py` 严禁导入 `a_share_research.policy`；严禁导入 `Tier 2C-3`、`service.py`（`Tier 2D`）或 `Tier 3`。 |
| **Tier 2C-3 `Views, Candidates & Capital`**（8 个） | `reading.py`、`capital_recommendations.py`、`overview.py`、`candidates.py`、`capital_snapshot.py`、`capital_material.py`、`capital_scoring.py`、`capital_decide.py` | 允许导入 `Tier 0..2C-3`（内部 0 环）；保持既有禁令：`candidates.py` 严禁导入 `a_share_research.policy`；严禁导入 `service.py`（`Tier 2D`）或 `Tier 3`。 |
| **Tier 2D `Application Facade`**（1 个） | `service.py` | 汇聚 `Tier 0..2C-3` 对外提供应用门面；`Tier 0..2C-3` 中任何模块均严禁反向导入 `service.py`。 |
| **Tier 3 `Presenters, Tools, Web/Worker & Ops`**（13 个） | `template_filters.py`、`tools/{__init__,advisor_text,scheduling,registry,remote_mcp}.py`、`web.py`、`web_auth.py`、`web_account.py`、`worker.py`、`integrity.py`、`backup.py`、`deploy.py` | 全层内部 0 环（`tools/scheduling.py` 禁导 `tools/registry.py`）；除运维校验脚本 `integrity.py`/`backup.py`/`deploy.py` 外，全部 `Tier 3` 模块（`web*.py`、`worker.py`、`template_filters.py`、`tools/*.py`）严禁出现 `.execute(` / `.executemany(` / `.executescript(`；子进程 `import a_share_research.web` 零加载 `pandas`/`numpy`/`tushare`/`akshare`/`core.providers`/`policy.monitor_engine`/`tools.registry`。 |

### 2. 声明式基线存储模型 `SCHEMA_VERSION = 32`（49 张表收敛至 33 张表）

删除 `db.py:158-735` 共 **578 行** `_migrate_v1..v31` 与 `MIGRATIONS` 元组，采用**冻结纪元水位地板模式（Frozen Schema Epoch Floor）**：设定 `SCHEMA_VERSION = 32`、冻结 DDL 常量 `BASELINE_SCHEMA_V32`（在 `tests/test_db.py` 中锁定 SHA-256 哈希；未来演进 v33+ 仅允许在 `POST_BASELINE_MIGRATIONS` 追加增量迁移函数并验证 `0 -> 32 -> 33+` 与直建同构，严禁原地篡改 v32 基线 DDL）。`db.migrate()` 对空库（`user_version == 0`）建 33 表并置 `PRAGMA user_version = 32`；对 `0 < user_version < 32` 直接报错指引执行离线 `scripts/cutover_v32.py`；对 `user_version > 32` 拒绝降级启动。

#### 2.1 物理移除的 16 张遗留 / 合仓过渡表

| 移除类别 | 表名清单 | 替代与数据归宿 |
|---|---|---|
| **零引用合仓死表（6 张）** | `analysis_results`、`market_indicator_snapshots`、`qualitative_only_securities`、`quote_snapshots`、`retro_notes`、`stock_fundamentals` | 现役代码零读写引用，保留于切库前只读冷备库。 |
| **旧浮点持仓镜像表（6 张）** | `holdings`、`holding_alerts`、`holding_events`、`holding_l3_conditions`、`holding_thesis_versions`、`holding_tier_state`（含 15 条 `ACCOUNT_INDEXES`） | 经济流水由 `account_journal` / `account_position_books` 承载；周期论点、L3、预警、Tier 与开仓政策基线统一由 `account_analysis_history` 的 `CycleAnalysisState` 承载。 |
| **合仓桥接与双模式指针表（4 张）** | `account_projection_ids`、`policy_v0_account_openings`、`policy_v0_profiles`、`account_source` | 废除 `TEMP` 表整数 ID 伪造与 `mirror`/`shadow` 模式；期初证据哈希并入 `account_position_books.evidence_hashes`，期初开仓政策参数并入 `CycleAnalysisState.policy_baseline`，`account_scope` 与单绑定标记并入 `account_books`。 |

#### 2.2 保留的 33 张基线表与 5 处结构收敛

原样保留 **28 张表**：鉴权 7 张（`sessions`、`remembered_devices`、`device_sessions`、`api_keys`、`oauth_clients`、`oauth_codes`、`oauth_tokens`）、研究与扫描缓存 10 张（`calls`、`prompt_blocks`、`reports`、`prices`、`scans`、`scan_requests`、`scan_events`、`disclosure_checks`、`subscriptions`、`scheduled_runs`）、策略与资金回路 6 张（`policy_versions`、`policy_activations`、`policy_evaluations`、`capital_decision_tasks`、`capital_recommendations`、`capital_simulations`）、账户流水 5 张（`account_batches`、`account_journal`、`account_voids`、`account_observations`、`account_evidence_uploads`）。其中 `policy_versions` 与 `policy_activations` 保留全量历史行以维护 `capital_recommendations` 外键与激活前驱审计链；`policy_evaluations` 升级为存储强类型 `MonitorSnapshot` / 衍生评估 JSON（切库空表起步但 `sqlite_sequence` 继承旧库高水位）。其余 **5 张表**收敛如下：

1. **`runs`**：保留既有全部列与存量 JSON 字节不变，新增关系列与认知隔离硬约束：
   * `intent TEXT NOT NULL CHECK (intent IN ('user_question', 'continuation', 'event_review', 'batch_screen', 'discovery_screen', 'blind_second_check', 'capital_followup', 'feedback', 'price', 'diagnostic'))`
   * `CHECK (intent NOT IN ('blind_second_check', 'batch_screen', 'discovery_screen') OR json_extract(request, '$.holdings_context') IS NULL)`
2. **`account_books`**：新增 `account_scope TEXT NOT NULL DEFAULT 'real' CHECK (account_scope IN ('real', 'paper'))` 与 `is_bound INTEGER NOT NULL DEFAULT 0 CHECK (is_bound IN (0, 1))`，建立单行部分唯一索引 `CREATE UNIQUE INDEX account_books_single_bound ON account_books((1)) WHERE is_bound = 1`，并将 `account_scope` 纳入 `account_opening_immutable` 触发器保护列。
3. **`account_position_books`**：保持纯经济成本期初与重放投影职责（`evidence_hashes` 吸收原 `policy_v0_account_openings.evidence_hashes` 去重并集），`PositionSeed` 与 `Cycle` 同时剥离 `legacy_holding_id` 与 `policy_identity`，实时写模型 `PositionEntry` 维持严格 `extra="forbid"`（仅在重放历史冻结批次的 `position_store.py:78` 显式投影 `name` 字段）。
4. **`account_analysis_history`**：移除整数列 `holding_id`，以 `(account_id, cycle_id, version)` 为唯一主键；`snapshot` 列存储 `Tier 0` `account/cycle_models.py` 定义的严格 Pydantic 模型 `CycleAnalysisState`（内聚 `policy_baseline: CyclePolicyBaseline | None`、`theses: list[Thesis]`、`active_thesis_version`、`l3_conditions`、`alerts`、`tier`）。
5. **`batches`**：移除 `q20`、`q5`、`selection`、`l5`、`s10`、`sq3`、`sl3`、`small_selection` 共 8 个版本分散列，收敛为 `groups TEXT NOT NULL`（序列化 `dict[str, TrackedGroup]`）与 `h1_meta TEXT`（存量含模型排序批次保留完整 `{order, judgment, frozen_by}` 供 `H1` 记分，新批次为 `NULL`）。

### 3. 四类架构耦合的根因治理与防退化设计

#### 3.1 推拉双向强类型研究契约与零历史 JSON 篡改

* **严格判别联合 `RunRequest` 与 `runs.intent` 单源派生（封死推式认知污染）**：
  在 `Tier 0` `report.py`（或 `contract.py`）定义 10 个变体的严格判别联合 `RunRequest = Annotated[UserQuestionRun | ContinuationRun | EventReviewRun | BatchScreenRun | DiscoveryScreenRun | BlindSecondCheckRun | CapitalFollowupRun | FeedbackRun | PriceRun | DiagnosticRun, Field(discriminator="intent")]`（全部 `extra="forbid"`）：
  - `BlindSecondCheckRun`、`BatchScreenRun`、`DiscoveryScreenRun`、`EventReviewRun` 在类型层面**物理不存在** `holdings_context`、`holdings_snapshot`、`parent_report_id`、`feedback` 与自由文本 `question` 字段（`EventReviewRun` 仅接收强类型 `events: list[PublicDisclosureEvent]`）；
  - `db.create_run()` 与 `research_queries.enqueue_blind_run()` 仅接收已校验的 `RunRequest` 实例，在写库边界单源提取 `run_request.intent` 写入 `runs.intent` 列（新写入 `runs.request` JSON 不重复冗余存储易失步的并行字段，存量历史行保持原 `request` 字节零修改）；
  - `checking._prior_valuation_drift` 仅判断 `run.intent == "continuation"`；`report.html` 仅判断 `run.intent == "user_question"`。`validation.source(intent: RunIntent, holdings_aware: bool, *, batch_question: bool = False) -> str | None` 对 `feedback`、`price`、`diagnostic` 返回 `None`，其余知仓研究归入 `holdings_context`。盲研中，仅带非空冻结批次问题的历史 `batch_screen` 深挖归入 `batch`，其余归入 `active`。现行 `screening-batch` 补位（`BatchScreenRun()`，问题为空）按 `active` 记分；若由此首次成卡，`candidates.py` 将发现渠道记为“年度池”。
* **无状态公告核销与 Contract 27 `SourceDoc.disposition`**：
  `JUDGMENT_CONTRACT` 从 `26` 递增至 `27` 并加入 `INDEPENDENT_SECOND_CHECK_CONTRACTS`。`Draft.sources`（类型为 `list[SourceDoc]`，每项以 `id: str` 如 `"D1"` 标识并携带 `url`）新增可选字段 `disposition: Literal["included", "immaterial", "unable"] | None = None`：
  - **核验门禁（`checking.py`）**：当 `material.extra["events"]` 非空时，每个输入事件公告 `url` 必须在 `draft.sources` 中存在匹配条目且 `disposition is not None`；当 `disposition == "included"` 时正文必须至少有一处引用该 `source.id`，当 `disposition in ("immaterial", "unable")` 时不强制要求正文引文。
  - **结案判定（下沉至 `Tier 0` `report.event_evidence(body, event)`）**：彻底移除 `'无法判断' not in text` 子串扫描；若匹配 `url` 的 `source.disposition` 非空：`"included"` 或 `"immaterial"` 均返回已结案（`state="cited"` / `state="immaterial"`，均属于 `RESOLVED` 集合），`"unable"` 返回未结案（`state="unresolved"`）；若 `disposition is None`（全部存量 Contract ≤26 报告及盲研先于扫描入池的报告），走无子串否决的 `url` 引文匹配与后续定期报告 `(issuer, period)` 自动 `superseded` 推导。
* **历史 `"等证据"` 只读记分隔离与策略活代码清理**：`stance.py` 写入侧 `ACTIONS = ("现在分批", "等价格", "回避")` 禁写 `"等证据"`，读取侧 `StoredStanceAction` 保留只读 `"等证据"` 供 `validation.py`（`V0/V4`）与 `disclosure_checks.py` 记分；同时**彻底删除** `stance.stance_add_trigger()` 与原 `monitor_research.py:92-95` 中将 `"等证据"` 视作加仓触发器或可执行买点的两处反向遗留分支。
* **新写 `CurrentReport` 与历史读 `Report` 分离及 `ResearchAskTarget` 索引化**：`report.py` 中 `CurrentReport` 不再继承已退役的 `relative` 与 `producer` 字段，从 `COMPACT_FIELDS` / `CARD_FIELDS` 中移除 `'relative'` 与 `'producer'` 并删除 `SCHEMA_VERSION == 1` 死适配器 `_ADAPTER`；`capital_recommendations.ResearchAsk` 严格仅允许 `target: Annotated[CardGapRef | PresetQuestionRef, Field(discriminator="kind")]`（绝不混入 `question: str` 分支以免污染导出给 LLM 的工具 Schema；存量冻结提案通过 `json.loads` 字典只读展示，`content_hash` 零改动）。

#### 3.2 纯经济账本旁路周期基线与内聚化 `policy/` 纯函数引擎

* **周期政策基线的跨版本前向继承与分红水位持久化**：
  `Tier 0` `account/cycle_models.py` 定义纯值模型（`Tier 2A` `account/cycle_store.py` 负责 SQLite 读写，`Tier 0` `policy/monitor_engine.py` 直接消费纯值模型，零跨层逆向依赖）：
  1. **开仓初始化（`policy/service.initialize_cycle_baseline` -> `account/cycle_store.initialize`）**：由 `Tier 2C-1` `policy/service.py` 读取当前激活 v4 `policy_versions` 参数，构造 `CyclePolicyBaseline` 调用 `cycle_store` 落库。若该股票周期尚无任何分析记录则写入 `version=0`；若初始化前已先录入过论点或 L3（存在 `version >= 0` 且 `policy_baseline is None`），则以 CAS 追加 `latest.version + 1` 写入 `policy_baseline`（幂等且不覆盖既有论点/L3）。
  2. **常规修订自动继承（`cycle_store.update`）**：后续每次更新论点、L3、预警或 Tier 追加 `version + 1` 快照时，`cycle_store.update` 强制原样前向携带 `latest.snapshot.policy_baseline`，确保任意时刻读取最新一行 `ORDER BY version DESC LIMIT 1` 均完整包含该周期的冻结开仓基线。
  3. **分红核对水位推进（`policy/service.evaluate_daily_brief`）**：纯函数 `monitor_engine.check_unrecorded_dividends` 比对 `record_date > dividend_checked_through` 输出核对结果后，仅当确认无漏记除权分红且最新核对日推进时，由有状态 `policy/service.py` 调用 `cycle_store.advance_dividend_watermark(conn, account_id, cycle_id, checked_through)` 追加版本更新 `policy_baseline.dividend_checked_through`。
* **`policy/` 内聚扁平化与单源告警渲染**：
  清空 `policy/v0/` 全部 18 个 `.py` 文件与顶层 9 个旧 CLI 包装模块；将原分散的 `risk_policy`、`risk_budget`、`risk_gates` 合并为内聚的 `policy/risk.py`，将原 `monitor_research.py` 中去除了 SQL 与反向 `"等证据"` 分支的纯卡片机会/风险提示匹配逻辑收口至 `Tier 0` `policy/research_cards.py`。`policy/models.py` 定义唯一 **11 个 `Escalation` 判别联合子类**（合并一/二档止损为单一 `PriceStopEscalation`，精确覆盖全部 14 个现役 `reason_code`）与 `DataGap`，并在每个模型上直接实现单源中文渲染方法 `render_zh() -> str` 与带持仓代码前缀的 `dedup_key`（其中 `TierReviewEscalation(gap_action=...)` 与 `DataGap(field="tier", action_code=...)` 共享 `(self.code, "gap", "tier", action)` 去重键以保持同持仓单行折叠），`template_filters.py` 与 `tools/advisor_text.py` 直接调用 `item.render_zh()`。

#### 3.3 跨边界单源 Schema、既有 `research://run/context` 工具表与提示缓存锁

* **`core/json_schema.py` 单源导出与契约表面摘要门禁**：统一实现 `inline_json_schema_defs()`、`omit_null()`、`strict_tool_schema()` 与 `validation_message()`，供 `research_mcp.py` 与 `capital_decide.py` 单源生成工具 Schema。新增 `tests/test_judgment_contract.py` **Contract Surface Digest Gate**：对研究四阶段 `prompts/*_system.j2` + `protocol.j2` + `output_schema.j2` + `patch_schema.j2` + `events.j2`（规范化空白）、MCP 导出的 `submit_draft`/`submit_patch`/`review_decide` JSON Schema、`gate.py` 阈值常量及 `method-cards/*.md` 计算联合 SHA-256 并绑定至 `JUDGMENT_CONTRACT = 27`，任何影响模型输入/输出契约表面的改动若未同步递增契约号将直接在 CI 失败。
* **既有 `research://run/context` 内聚下发阶段工具表（零新造 MCP 资源）**：不在 Python 与 TypeScript 之间新增 `runner-config` 资源或远程中文文案模板。仅在 `research_mcp.py` 既有 `research://run/context` JSON 载荷中新增两个字段：
  ```typescript
  stage_tools: Record<"explore" | "compose" | "review" | "repair", {
    evidence: string[];
    submit: string;
    fallback_submit?: string; // repair 阶段固定为 "submit_draft"
  }>;
  compute_tools: string[];    // ["calculate", "valuation"]，调用免扣 fetch_calls 额度
  ```
  `agent-runner/research.ts` 直接删除硬编码的 `repairEvidence`、`authorEvidence`、`computes` 与提交工具名分支（读取 `start.stage_tools[step]` 与 `new Set(start.compute_tools)`），在保留本地高内聚循环控制短句与 `submit_patch -> submit_draft` 隐藏降级回退语义的同时，实现新增研究取证工具零 TypeScript 改动。`capital.ts` 维持 124 行双协议工具内聚循环不变。

#### 3.4 统一外部 HTTP 出口、单文件 `web_auth.py` 与 `tests/test_layering.py` 2.0

* **零 `pandas` 污染的外部网关收口**：清空 `core/providers/__init__.py`（消除包初始化连带导入 `tushare_common.py` -> `pandas` 的副作用），将纯标准库超时重试与错误脱敏提取至 `core/providers/http_common.py`，供 `sina_quotes.py`、`cninfo_disclosures.py`、`github_oauth.py` 与 `tushare_common.py` 共用；`companies.py` 仅在 `refresh()` 内延迟导入 `cninfo_disclosures`，`oauth.py` 仅在令牌交换函数内延迟导入 `github_oauth`，确保 `import a_share_research.web` 时 `sys.modules` 中 **0 个** `a_share_research.core.providers*` 模块。
* **高内聚单用户 Web 鉴权**：不拆出碎片化的 `session_store.py` 与 `web_oauth.py`；将原 `web.py` 中对 `sessions`、`remembered_devices`、`device_sessions` 的参数化 SQL 直接并入既有 `Tier 1` `oauth_store.py`，并将 GitHub 登录回调、设备记住与 MCP OAuth 2.1 路由统一抽入单一 `Tier 3` `web_auth.py`（共享 `pending_query`/`after_login` 跳转辅助），使 `web.py`、`web_auth.py`、`web_account.py` 全部达成 **0 处 SQL 调用**。
* **`tests/test_layering.py` 2.0 八项静态防退化门禁**：
  1. **100% Default-Deny `TIER_MAP` 与九级偏序导入检查**：全树 `ast.walk`（含函数/类内延迟导入）+ 强制 `node.level == 0` 绝对导入；任何未在 `TIER_MAP` 登记的新 `.py` 文件直接失败；
  2. **全包零循环依赖门禁（0-SCC Gate）**：对包内全部 113 个模块构建完整导入有向图，运行 Tarjan 强连通分量算法断言不存在任何长度 `>= 2` 的环或自环；
  3. **子域横向隔离与既有禁令 100% 继承**：锁死 `Tier 0/2A account/* -x-> policy/*`、`Tier 2B -x-> account/* | policy/*`、`policy/* -x-> screening`、`{ready_set, candidates, event_discovery} -x-> policy`、`TOKEN_READERS == {"market.py"}` 与收敛后的 `PROVIDER_IMPORTERS`；
  4. **`Tier 0` 纯计算标准库白名单与契约模型封闭性检查**：`Tier 0` 第三方与标准库导入严格采用白名单（拦截 `sqlite3`、`os`、`sys`、`pathlib.Path.read_text`/`read_bytes`、`open`、`importlib`、`subprocess`、`socket`、`pandas`、`numpy`），并由 AST 检查 `Tier 0` 所有 `BaseModel` 子类必须继承 `Value` 或声明 `extra="forbid"`；
  5. **非运维 `Tier 3` 全面零 SQL 门禁**：扫描 `web.py`、`web_auth.py`、`web_account.py`、`worker.py`、`template_filters.py`、`tools/*.py`，禁止调用 `.execute(`、`.executemany(`、`.executescript(`；
  6. **Web 子进程轻量启动门禁**：独立子进程 `import a_share_research.web` 及调用 `policy.presentation.owner_view` 后，断言 `sys.modules` 不含 `pandas`、`numpy`、`tushare`、`akshare`、`a_share_research.core.providers`、`a_share_research.policy.monitor_engine`、`a_share_research.tools.registry`；
  7. **单一外部网络出口门禁**：全包除 `a_share_research/core/providers/*` 与本机健康探针 `a_share_research/deploy.py` 外，禁止导入 `requests`、`httpx`、`urllib.request`、`http.client`、`socket`；
  8. **TypeScript Runner 纯度与反类型逃逸门禁**：扫描 `agent-runner/*.ts`（不含 `tests/`），禁止出现全部 12 个业务取证工具名字面量，且禁止出现 `: any`、`as any`、`@ts-ignore`、`@ts-expect-error`。

### 4. 一次性离线数据库切换管道（`scripts/cutover_v32.py`）

离线切换采用跨环境双阶段确定性执行，彻底消除新代码删除旧分支后的单进程比对悖论：

1. **阶段一（切换前在现役 v31 容器内执行 `--export-baseline`）**：停机停止 `worker`、`worker-fast`、`web` 后，先在**原 v31 容器环境**中只读挂载 `scripts/cutover_v32.py` 执行 `--export-baseline baseline_v31.json --source app.db --data-dir DATA_DIR`。该模式直接导入并调用 v31 现役函数（`account.nav`、`policy.monitor`、`validation`、`hypotheses`、`zones`、`capital_scoring`、`scans.open_events`、`ready_set`）将切库前真实基准指标完整序列化落盘。
2. **阶段二（在 v32 新镜像环境内离线建库与全量保真转换）**：预检 `DATA_DIR` 可用空间 `>= 3 * size(app.db)`，以只读 URI 打开旧 `app.db`，在 `app_v32.db.tmp` 上执行 `db.BASELINE_SCHEMA_V32` 建 33 张表（`PRAGMA user_version = 32`）：
   * **活跃表全量保真直迁**：100% 全量迁移 `api_keys`（拒绝存在未清理 `'research'` 旧角色行）、`oauth_*`、`sessions`、`remembered_devices`、`device_sessions`、`subscriptions`、`calls`、`prompt_blocks`、`reports`（`body` 原字节零改动）、`prices`、`scan_requests`、`scan_events`、`disclosure_checks`、`policy_versions`（全量历史行保留以闭合外键，同时断言当前激活版本必为 `schema_version == 4`）、`policy_activations`（全量历史行保留）、`capital_decision_tasks`、`capital_recommendations`（`proposal`/`snapshot`/`content_hash` 原字节零改动）、`capital_simulations`、`account_batches`（`request`/`request_sha256` 原字节零改动）、`account_journal`、`account_voids`、`account_observations`、`account_evidence_uploads`；迁移 `scans` 时对历史缺少 `summary` JSON 的早期 v7 行一次性补齐归一化 `summary`（使运行期彻底删除 `scans.legacy_sql`）；迁移 `scheduled_runs` 全量行并将 `evaluation_id` 置 `NULL`（完整保留 `state` JSON 去重水位）；旧英文 `policy_evaluations` 留存原冷备库。
   * **`runs.intent` 10 分支有序穷尽确定性回填**：保持 `runs.request`/`material`/`identity` 原字节不变。`web-retry:N` 沿旧库 `runs.id=N` 逐级追溯并继承根任务的 `intent`；遇到循环或缺失的原任务则停止转换。对根任务按以下优先级分类，第 5–7 项的哈希键均用 v31 的 `request_key(requester, raw_key)` 重建：
     1. `kind == 'price'` -> `'price'`
     2. `kind == 'diagnostic'` -> `'diagnostic'`
     3. `req.get('feedback') is not None` -> `'feedback'`
     4. `req.get('independent') is True` -> `'blind_second_check'`
     5. 旧库 `capital_recommendations` 的每条 `proposal.research[].code` 与建议 ID 组成 `request_key('capital-decision', f"{rec_id}:{code}")`。匹配该键或明文前缀 `capital-decision:` -> `'capital_followup'`
     6. 从根任务的 `created_at[:10]` 当天起向前共查 `event_discovery.MAX_CALENDAR_LOOKBACK_DAYS` 个自然日。匹配 `request_key(event_discovery.REQUESTER, f"{day:%Y%m%d}:{company_key}")` 或明文前缀 `event-discovery:` -> `'discovery_screen'`
     7. `batch_id IS NOT NULL`、匹配明文前缀 `screening-batch:`、问题为 `BATCH_QUESTION_V31`，或使用旧库任一 `batches.id` 匹配补位键 `request_key('screening-batch', f"batch{b}:{company_key}")` -> `'batch_screen'`
     8. `bool(req.get('events'))` 且（`(request_id or '').startswith('scan-')` 或 `not req.get('question')`） -> `'event_review'`
     9. `kind == 'research'` 且问题为空、缺省或完整匹配旧版自动续研问句（`v31_prior_q_v1` 或 `v31_prior_q_v2`） -> `'continuation'`，适用于有无 `parent_report_id` 的请求。
        v32 之前的回放若 `request` 为空，按本条回填为 `continuation`。正式记分查询排除回放，且空请求若继承 `event_review` 或 `feedback`，会因缺少必填的 `events` 或 `feedback` 而校验失败。旧版 `event_review` 回放使用的 v1 `prior_question` 问句已退役。
     10. 其余记录 -> `'user_question'`
   * **账户单绑定、成本期初清洗与周期政策基线物化**：校验 `account_source.mode == 'ledger'`，将 `account_scope` 与 `is_bound = 1` 写入绑定 `account_books`；合并 `policy_v0_account_openings.evidence_hashes` 至 `account_position_books.evidence_hashes`，同时剥离 `PositionSeed` 与 `Cycle` 上的 `legacy_holding_id` 与 `policy_identity` 后重放全量流水核验期末股数、现金与成本一致；结合旧 `holdings`、`policy_v0_profiles`、`policy_v0_account_openings` 与 `account_analysis_history`（含 `account_id = ''` 期初行）为全部非 `515800` 股票周期物化 `(bound_account_id, cycle_id, version=0..N)` 的 `CycleAnalysisState`（每个版本均携带冻结的 `policy_baseline`，其中切账前期初种子填入已核实的 `seed_stop_loss`、`seed_reference_cost`、`seed_initial_shares`、`seed_main_entry_basis`、`seed_additions_since_main` 及 `dividend_checked_through = opened_at[:10]`）。
   * **初筛批次 8 列合一与 `sqlite_sequence` 单调高水位对齐**：按确定性映射将 `batches` 旧 8 列转换为 `groups: dict[str, TrackedGroup]` 与 `h1_meta`；对所有 `AUTOINCREMENT` 表（含新库为空表的 `policy_evaluations`），按 `max(source_sqlite_sequence, source_max_id, target_max_id)` 写入 `sqlite_sequence`，确保新生成主键严格高于冷归档历史 ID。
3. **阶段三（内置 `--verify-baseline` Parity Gate 与完整性门禁）**：在 v32 代码环境下对 `app_v32.db.tmp` 运行 `PRAGMA integrity_check`、`PRAGMA foreign_key_check`、`integrity.check()`（校验 `json.loads(reports.body)["material_sha256"]`、`capital_recommendations.content_hash`、`account_batches.request_sha256`、`calls` 提示还原链与本地原件哈希）及 v32 净值/止损/记分引擎，与 `baseline_v31.json` 逐项做原生类型 `==` 断言（对 `scans.open_events()` / `ready_set`：不允许出现任何新未结案事件，若因移除 `'无法判断'` 假阳性解锁了存量事件则逐条校验其报告确实包含对应公告引文并打印审计清单，任何非预期差异立即非零退出并保留原库不动）。

## Alternatives Considered

### Alternative A: 保留现库旧表与 `_migrate_v1..v31`，在运行期读边界做适配器兼容
* **Pros**: 无需停机执行离线切库脚本，原 `app.db` 可原地启动；改动可按单模块渐进合入。
* **Cons**: 生产代码必须长期保留 `db.py` 578 行历史迁移链、16 张合仓/死表、`TEMP` 表 DDL 正则克隆、`batches` 5 版本分支、8 处 `PRAGMA table_info` 探针及旧提问字符串匹配逻辑；后续每次演进核验或记分规则均需同时维护新旧两套数据形态。
* **Reason for Rejection**: 无法根除双轨账本投影与历史兼容分支带来的状态空间膨胀；将历史数据形态一次性收敛至离线 `cutover_v32.py` 可使现役运行期代码保持单一声明式契约。

### Alternative B: 截断式建库（仅迁移账户账本与各公司最新一张盲研卡，丢弃历史正式报告、批次 1–3 与已冻结资金建议）
* **Pros**: 离线切库脚本最简，无需回填 `runs.intent`，亦无需转换批次 1–3 的 `groups` 与 `h1_meta`。
* **Cons**: 清空已积累的真实时点前瞻验证队列，导致 2027-01 年报季无法结算 `V0/V1/V4/V5/H1/H3/A3`，2027-03 无法完成首批冻结资金建议的 3 个月窗口双路径模拟复盘，破坏投研验证闭环。
* **Reason for Rejection**: 牺牲核心业务前瞻记分连续性；保持冻结 JSON 原字节不动并外提 `runs.intent` 列与 `batches.groups` 列，即可在零运行期旧表分支下 100% 保全前瞻记分样本。

### Alternative C: 新增独立关联表 `report_event_resolutions(report_id, event_id, ...)` 或在切库时改写存量 `reports.body`
* **Pros**: 表面上可将历史与新发公告核销统一映射至 `scan_events.id` 关系查询。
* **Cons**: 改写存量 `reports.body` 会直接击穿 `calls` 提示还原链与冻结报告完整性；新增第 34 张关系表不仅引入报告发布与增量扫描之间的双写同步负担，还会因绑定 `scan_events.id` 破坏“盲研先于入池扫描”与“后续定期报告自动覆盖业绩预告”的无状态因果推导。
* **Reason for Rejection**: 违反最小数据流与既有组件复用原则；保留 `event_evidence` 现有 60 行基于 `url` + `(issuer, period)` 的纯函数推导并在 Contract 27+ `SourceDoc` 上增加可选 `disposition` 即可闭合问题。

### Alternative D: 将政策风控字段塞入 `account/positions.py` 并在入账时返回 422 拒单，或引入 ORM / 多策略插件框架
* **Pros**: 入账强绑框架看似可阻止无框架持仓落库；ORM 或策略插件接口在形式上提供存储与策略替换抽象。
* **Cons**: 政策字段侵入 `account/` 会破坏 `policy → account` 单向边界、在准现金 `515800` 上崩溃，并在行业缓存过期时阻断真实券商交割单平账；单机 2 vCPU / 11 GiB 固定 SQLite WAL 与单套 `GIT_COMMIT` 投资规则下，ORM 与策略插件属于无真实需求支撑的样板抽象层。
* **Reason for Rejection**: 破坏经济事实账本与投资策略的职责分离并违反 YAGNI；将周期政策开仓基线置于 `CycleAnalysisState.policy_baseline` 并维持原生参数化 SQLite 查询最为直接可靠。

### Alternative E: 为追求「TypeScript 零中文字符」新增 `runner-config` MCP 资源与远程文案字典，或将 Web 单用户鉴权拆成 8 个微型文件
* **Pros**: 形式上可使 `agent-runner/*.ts` 不含中文字符，并将 Session 与 OAuth 按表拆出独立微文件。
* **Cons**: `research.ts` 与 `capital.ts` 本就读取各自的启动 `context` 资源，额外新建两个 `runner-config` 资源与跨进程催交短句字典会把紧耦合的循环协议控制流拆散到两端，且静态 `kind` 字典无法表达 `repair` 阶段 `submit_draft` 的隐藏降级回退；把 260 行单所有者登录与 MCP OAuth 拆成 8 个微型文件只会制造跨 5 层跳转的洋葱包装。
* **Reason for Rejection**: 属于典型的教条式过渡工程化；直接在既有 `research://run/context` 中增补 10 行 `stage_tools` / `compute_tools`、将 Session SQL 并入既有 `oauth_store.py` 并采用单一 `web_auth.py`，内聚度最高且代码量最省。

## Risks & Mitigations

* **R1（离线切库外键闭包断裂或空表 `AUTOINCREMENT` ID 重开撞车）**：若只迁移部分 `policy_versions` 或对空表 `policy_evaluations` 将 `sqlite_sequence` 置 0，会导致 `capital_recommendations` 外键失效或新评估 ID 冒名顶替历史归档 ID。**缓解**：`cutover_v32.py` 全量原样保留 `policy_versions`、`policy_activations` 与全部活跃业务表行；所有自增表统一按 `max(source_sqlite_sequence, source_max_id, target_max_id)` 写入 `sqlite_sequence`；退出前强制执行 `PRAGMA foreign_key_check`、`integrity.check()` 与双阶段 Parity Gate。
* **R2（容器回退时旧 v31 镜像误挂载新库引发迁移毁库）**：若重置 `user_version = 1`，旧 v31 容器启动时会误重跑 `_migrate_v2..v31`。**缓解**：设定单调递增 `SCHEMA_VERSION = 32`，触发 v31 现役 `version > 31` 防降级门禁硬性阻断写库；停机切换采用完整 `DATA_DIR` 备份（`0600` 权限）与原子替换。
* **R3（`float -> Decimal` 止损价 `0.001` 元半数舍入边界偏差）**：旧投影以 `float` 计算止损价，切换为全程 `Decimal` 后在极端半数边界可能产生 `0.001` 元舍入差异。**缓解**：统一采用 `Decimal.quantize(Decimal("0.001"), ROUND_HALF_EVEN)`；对切账前已核实且切账后无加仓/除权事件的期初种子直接在 `CyclePolicyBaseline.seed_stop_loss` 中沿用已核实止损价，后续发生加仓或送转股时基于 `seed_initial_shares`、`seed_main_entry_basis`、`seed_additions_since_main`（`Money`）精确重算，并由 Parity Gate 实测核验零偏差。
* **R4（冷归档旧英文 `policy_evaluations` 后的历史引用查阅降级）**：切库后主库 `policy_evaluations` 不存旧英文记录，存量 `capital_recommendations.snapshot.evidence_refs.monitor_evaluation_ids` 查询未命中。**缓解**：`capital_material.py` 与 `overview.py` 对主库未命中的历史评估 ID 统一返回结构化占位摘要 `{"id": eval_id, "archived": True}`，原始英文回执完整保存在切库前只读冷备库中。
* **R5（Web 启动期连带加载 `core.providers` / `pandas` 或宿主机磁盘空间不足）**：`web.py` 顶层导入 `companies.py` 与 `web_auth.py`，若顶层导入 `core/providers/*` 会违反 Web 轻量内存约束。**缓解**：清空 `core/providers/__init__.py`、拆出零 `pandas` 的 `http_common.py`，并在 `companies.refresh()` 与 `oauth.py` 网络函数内延迟导入具体 Provider，由 `test_layering.py` 子进程断言锁死；切库前预检 `DATA_DIR` 剩余磁盘空间 `>= 3 * size(app.db)`。

## Non-Functional Requirements

* **Security & Cognitive Isolation**：盲研认知隔离由 `Tier 1` `research_queries.py`（SQL 读隔离）、`Tier 0` `RunRequest` 判别联合（写边界推式物理隔离）、SQLite `runs` 表 `CHECK` 约束与 `tests/test_layering.py`（`Tier 2B` 零 `account`/`policy` 导入）四重锁定；凭据与切库备份维持 `0600` 权限，Web CSP 维持 `default-src 'self'`。
* **Prompt Cache & Runtime Memory Invariants**：单任务各轮调用间（及跨公司同阶段研究调用间）`system_prompt`、工具 JSON Schema 与 `sessionId` 字节恒定（由 `tests/test_prompts.py` 跨公司断言锁死），且研究契约表面受 `tests/test_judgment_contract.py` SHA-256 摘要门禁保护。
* **Atomic Cutover & Deterministic Rollback**：维护窗口流程——① 停止 `worker`、`worker-fast`、`web` 并完整备份 `DATA_DIR`；② 在原 v31 容器内运行 `cutover_v32.py --export-baseline`；③ 在新 v32 容器内运行 `cutover_v32.py --verify-baseline` 与 `integrity.py`；④ 校验全绿后原子替换 `app.db` 并拉起 v32 服务；若 `/ready` 健康探针异常，停机切回原 v31 `app.db` 备份与 v31 镜像即可确定性恢复。

## Detailed Implementation Plan

整个实施严格编排为 **4 个完全自包含、每阶段结束运行 `uv run pytest` 100% 绿灯通过的增量切片（Phase 0 → Phase 1 → Phase 2 → Phase 3）**。以下列出的全部相对路径构成完整写边界白名单（零通配符，每个新建文件均显式标注 `[Create]`），未列入的文件（含 `pyproject.toml`、`uv.lock`、`Dockerfile`、`method-cards/*.md`）均保持原样不动。

### Phase 0: 纯值底座、零 `pandas` 外部 HTTP 网关、隔离查询下沉与 `CloseHistory` 全调用方切换

**阶段目标与绿灯检查点**：不删除现有数据库表与业务分支，率先完成 `Tier 0` / `Tier 1` 纯值与网关基础设施收口，解开跨层辅助函数依赖，并一次性切换 `stock_codes`、`research_queries` 与 `CloseHistory` 的**全部真实调用方**。阶段结束执行 `uv run pytest` 必须 100% 全绿通过（含现役 `test_layering.py` Web 零 `pandas` 与零 `core.providers` 门禁）。

#### Target Files (`Phase 0`)

1. `./a_share_research/stock_codes.py`（`[Delete]`）与 `./a_share_research/core/stock_codes.py`（`[Create]`，`Tier 0`）
   * **Actionable Steps**: 将原 `stock_codes.py` 完整迁入 `core/stock_codes.py`（仅依赖 `a_share_research.core.boards`），不留顶层转发文件；同步切换全部 **27 个**引用方导入路径为 `from a_share_research.core import stock_codes`（`[Modify]`）：
     - 生产模块（22 个）：`./a_share_research/core/providers/tushare_financials.py`、`./a_share_research/core/providers/tushare_quotes.py`、`./a_share_research/core/providers/tushare_valuation.py`、`./a_share_research/account/ledger.py`、`./a_share_research/capital_quotes.py`、`./a_share_research/checking.py`、`./a_share_research/companies.py`、`./a_share_research/event_discovery.py`、`./a_share_research/industry.py`、`./a_share_research/market.py`、`./a_share_research/material.py`、`./a_share_research/overview.py`、`./a_share_research/policy/v0/market_quotes.py`（Phase 1 删除前过渡兼容）、`./a_share_research/reading.py`、`./a_share_research/ready_set.py`、`./a_share_research/research.py`、`./a_share_research/research_tools.py`、`./a_share_research/scans.py`、`./a_share_research/screening.py`、`./a_share_research/service.py`、`./a_share_research/sources.py`、`./a_share_research/web.py`；
     - 脚本与测试（5 个）：`./scripts/stability.py`、`./tests/test_data_foundation.py`、`./tests/test_event_discovery.py`、`./tests/test_layering.py`、`./tests/test_stock_codes.py`。

2. `./a_share_research/core/json_schema.py`（`[Create]`，`Tier 0`）、`./a_share_research/core/market_data.py`（`[Modify]`，`Tier 0`）、`./a_share_research/stance.py`（`[Modify]`，`Tier 0`）、`./a_share_research/report.py`（`[Modify]`，`Tier 0`）、`./a_share_research/tools/__init__.py`（`[Modify]`，`Tier 3`）
   * **Actionable Steps**:
     - `core/json_schema.py`：集中实现 `inline_json_schema_defs(schema)`、`omit_null(node)`、`strict_tool_schema(model, *, preserve_one_of=False)` 以及从 `tools/__init__.py:4-11` 下沉的 `validation_message(errors)`。
     - `tools/__init__.py`：从 `core.json_schema` 重导出 `validation_message`，并从 `tools/registry.py` 下沉承载公共协议类型 `Context`、`ToolError` 与 `domain_error`（为解除 `tools/scheduling.py -> tools/registry.py` 环路铺平道路）。
     - `core/market_data.py`：① 新增统一网关传输异常 `ProviderTransportError(RuntimeError)` 与 `MarketDataError(ProviderTransportError)`；② 从 `screening_factors.py` / `screening.py` 下沉纯标量日期/数值辅助函数 `months_after(day: date, months: int) -> date`、`positive_finite(value: object) -> bool`、`compact_date(day: date) -> str`（同步更新 `screening_factors.py`、`capital_simulation.py`、`screening.py`、`hypotheses.py`、`validation.py`、`zones.py` 改从 `core.market_data` 导入，彻底解除 `Tier 0 capital_simulation -> Tier 1 screening_factors` 与 `validation/hypotheses/zones -> screening` 耦合，`[Modify]`）。
     - `stance.py`：从 `ready_set.py` 下沉纯算术常量与函数 `REFRESH_DISTANCE`、`card_threshold(card, scan_day)`、`within_distance(close, threshold, limit)`（同步更新 `ready_set.py` 与 `scans.py` 改从 `stance` 导入，解除 `scans <-> ready_set` 循环导入，`[Modify]`）。
     - `report.py`：从 `scans.py` 下沉零 SQL 纯函数 `RESOLVED`、`period_of(title)`、`event_context(event)`、`event_evidence(body, event)`（`scans.py` 重导出供过渡调用，`research.py` 直接从 `report` 调用纯函数，为解除 `Tier 2B research -> Tier 2C-2 scans` 铺平道路）。

3. `./a_share_research/research_queries.py`（`[Create]`，`Tier 1`）与 `./a_share_research/db.py`（`[Modify]`，`Tier 1`）
   * **Actionable Steps**:
     - 在 `research_queries.py` 中集中定义：① 原 `db.py` 全部 **10 个**研究选样与认知隔离符号（`RESEARCH_ORIGINAL`、`FORMAL_REPORT`、`holdings_aware`、`HOLDINGS_AWARE`、`INPUT_MODE`、`RESEARCH_BLIND`、`BLIND_FORMAL_REPORT`、`isolated_blind_material_sql`、`COVERAGE`、`input_mode`）；② 原 `scans.py:210` 的只读查询 `open_events(conn, code)`（`research.py:210` 改调 `research_queries.open_events`，至此 `research.py` 彻底零 `scans` 导入）；③ 原 `service.py` 被下层模块反向引用的底层原语：`VERSION = "research-v1"`、`RequestError(ValueError)`、`ready(status, passed)`、`request_key(requester, request_id)`、`capital_request_id(...)`、`parse_capital_request_id(request_id)`、`aware_shanghai(stamp)`、`LATEST_FORMAL_REPORT_ID`、`latest_capital_task(conn, scope)`、`active_untradable_boards(conn)` 及纯盲研入队函数 `enqueue_blind_run(conn, request_id, ...)`（`service.py` 顶层重导出上述符号以保持对外 API 兼容）。
     - 从 `db.py` 移除上述 10 个研究隔离符号，同步切换全部 **28 个**调用方的导入路径（`[Modify]`）：
       - 生产模块（18 个）：`./a_share_research/account/ledger.py`、`./a_share_research/candidates.py`、`./a_share_research/capital_recommendations.py`、`./a_share_research/event_discovery.py`、`./a_share_research/hypotheses.py`、`./a_share_research/integrity.py`、`./a_share_research/overview.py`、`./a_share_research/reading.py`、`./a_share_research/ready_set.py`、`./a_share_research/research.py`、`./a_share_research/research_tools.py`、`./a_share_research/scans.py`、`./a_share_research/service.py`、`./a_share_research/tools/registry.py`、`./a_share_research/validation.py`、`./a_share_research/web.py`、`./a_share_research/zones.py`、`./scripts/stability.py`；
       - 测试与夹具（10 个）：`./tests/support/templates.py`、`./tests/test_agenda.py`、`./tests/test_annual_batch.py`、`./tests/test_capital_decide.py`、`./tests/test_company_identity.py`、`./tests/test_db.py`、`./tests/test_holdings_context.py`、`./tests/test_judgment_contract.py`、`./tests/test_stability.py`、`./tests/test_tools_service.py`。

4. **零 `pandas` HTTP 网关收口与 `CloseHistory` 全量 10 文件同步搬迁**：
   * 新建 `./a_share_research/core/providers/http_common.py`、`./a_share_research/core/providers/sina_quotes.py`、`./a_share_research/core/providers/cninfo_disclosures.py`、`./a_share_research/core/providers/github_oauth.py`（4 个文件均为 `[Create]`，`Tier 1`）；修改 `./a_share_research/core/providers/__init__.py`、`./a_share_research/core/providers/tushare_common.py`、`./a_share_research/companies.py`、`./a_share_research/sources.py`、`./a_share_research/event_discovery.py`、`./a_share_research/market.py`、`./a_share_research/scans.py`、`./a_share_research/service.py`、`./a_share_research/tools/registry.py`、`./a_share_research/tools/scheduling.py`（`[Modify]`）：
     - **清空 `core/providers/__init__.py`**（移除对 `tushare_*` 的顶层重导出，同步检查包内对 `core.providers` 的导入改为具体子模块路径），并将纯标准库 HTTP 会话重试、超时与凭据脱敏提炼至零 `pandas` 的 `http_common.py`（`tushare_common.py`、`sina_quotes.py`、`cninfo_disclosures.py`、`github_oauth.py` 统一复用 `http_common.py`）。
     - `cninfo_disclosures.py` 封装巨潮名录拉取、定期/临时公告检索与 `download_pdf(url, *, max_bytes)` 二进制流下载，网络异常统一抛 `ProviderTransportError`；`companies.py` **仅在 `refresh()` 函数体内延迟导入 `cninfo_disclosures`**（保持 `import a_share_research.web` 零加载 `a_share_research.core.providers`），`sources.py` 与 `event_discovery.py` 移除 `import requests`；`scans.py`、`service.py`、`tools/registry.py`、`tools/scheduling.py` 将 `requests.RequestException` 替换为 `ProviderTransportError`，并在 `./tests/test_layering.py` 中同步更新 `PROVIDER_IMPORTERS`。
     - 将 `CloseHistory` 从 `./a_share_research/account/nav.py`（`[Modify]`）迁入 `./a_share_research/market.py`（`[Modify]`，行情缺失抛 `MarketDataError`），并**一次性同步切换全部 9 个真实调用方**（`[Modify]`）：`./a_share_research/capital_scoring.py`、`./a_share_research/capital_snapshot.py`、`./a_share_research/service.py`、`./a_share_research/tools/registry.py`、`./tests/conftest.py`、`./tests/test_annual_batch.py`、`./tests/test_capital_decide.py`、`./tests/test_capital_snapshot.py`、`./tests/test_scheduled_annual.py`。
     - 迁移并新建网关测试：删除 `./tests/policy_v0/research/test_sina_quotes.py`（`[Delete]`），新建 `./tests/core/__init__.py`、`./tests/core/test_sina_quotes.py`、`./tests/core/test_cninfo_disclosures.py`（3 个 `[Create]`）。

### Phase 1: 声明式 `BASELINE_SCHEMA_V32`、离线 `cutover_v32.py` 与账户/策略净室重构闭环

**阶段目标与绿灯检查点**：一次性落地 `db.py` 33 表声明式基线 `SCHEMA_VERSION = 32` 与离线转换器 `scripts/cutover_v32.py`，同步拆除 `account/` 投影桥与 `policy/v0/` 子包，并将**全部关联的账户/策略生产调用方、前端模板/脚本与测试套件在同一阶段闭环更新**。阶段结束执行 `uv run pytest` 必须 100% 全绿通过。

#### Target Files (`Phase 1`)

5. **存储基线 `SCHEMA_VERSION = 32` 与离线切换器**：
   * `./a_share_research/db.py`、`./a_share_research/api_keys.py`、`./a_share_research/account/evidence.py`、`./a_share_research/oauth_store.py`（`[Modify]`，`Tier 1`/`2A`），`./scripts/cutover_v32.py`（`[Create]`），`./a_share_research/integrity.py`、`./a_share_research/backup.py`、`./a_share_research/deploy.py`（`[Modify]`，`Tier 3`）：
     - `db.py`：删除 `_migrate_v1.._migrate_v31`（578 行）、`call_prompt()` 中的 `PRAGMA table_info(calls)` 历史探针及全部包内业务模块导入；定义 33 表声明式 `BASELINE_SCHEMA_V32`（含 `runs.intent` 列与两个 `CHECK` 约束、`account_books` 的 `account_scope`/`is_bound`/`account_books_single_bound`、`account_analysis_history` `(account_id, cycle_id, version)` 主键、`batches` 的 `groups`/`h1_meta` 列）、`REQUIRED_TABLES`（33 表）、`SCHEMA_VERSION = 32`、`POST_BASELINE_MIGRATIONS = ()` 与 `check_ready(conn)`；`api_keys.py`（一并移除已退役 `'research'` 角色兼容清理代码）、`account/evidence.py`、`oauth_store.py` 移除各自旧增量建表函数。
     - `scripts/cutover_v32.py`：完整实现 Technical Plan §4 的三阶段管道（`--export-baseline` v31 原生提取、离线 33 表保真建库 + 10 分支 `runs.intent` 回填 + 旧 `scans.summary` 一次性补齐 + `policy_versions`/`policy_activations` 全量直迁 + `PositionSeed`/`Cycle` 剥离 `legacy_holding_id` 与 `policy_identity` + 非 `515800` `CycleAnalysisState` `version=0..N` 全版本携带 `policy_baseline` 物化 + `batches.groups`/`h1_meta` 8 列合一 + `max(source_seq, source_max_id, target_max_id)` 回填 `sqlite_sequence` + `--verify-baseline` Parity Gate）。
     - `integrity.py`、`backup.py`、`deploy.py`：`integrity.py` 移除旧表/旧列缺失宽容分支与 `policy.v0` 导入，校验 `db.REQUIRED_TABLES`、`account_books` 单一 `is_bound = 1`、`account_position_books` 重放一致性、`CycleAnalysisState` 反序列化、全部 `json.loads(reports.body)["material_sha256"]` / `coverage`、`capital_recommendations.content_hash`、`account_batches.request_sha256`、`calls` 提示还原链与本地原件哈希；`backup.py` 移除 v1 清单回退并直接读 `account_position_books.evidence_hashes`；`deploy.py` 对齐 `db.SCHEMA_VERSION == 32` 与 v4 `verify_active_policy`。

6. **拆除 `account/` 过渡桥与落地 `CyclePolicyBaseline` 纯值模型**：
   * 删除 5 个过渡/分裂模块（`[Delete]`）：`./a_share_research/account/mirror.py`、`./a_share_research/account/projection_ids.py`、`./a_share_research/account/analysis_projection.py`、`./a_share_research/account/analysis.py`、`./a_share_research/account/cycle_analysis.py`。
   * 新建 `./a_share_research/account/cycle_models.py`（`[Create]`，`Tier 0`）与 `./a_share_research/account/cycle_store.py`（`[Create]`，`Tier 2A`），修改 `./a_share_research/account/__init__.py`、`./a_share_research/account/positions.py`（`Tier 0`）及 `./a_share_research/account/position_store.py`、`./a_share_research/account/ledger.py`、`./a_share_research/account/audit.py`（`Tier 2A`）（`[Modify]`）：
     - `account/positions.py`：`PositionSeed` 收敛为 `(cycle_id: Text, code: Code, name: str | None = None, shares: PositiveId, cost_price: Annotated[Money, Field(gt=0)], buy_date: date)`；`Cycle` 移除 `legacy_holding_id` 与 `policy_identity`；**`PositionEntry` 保持严格 `Value`（`extra="forbid"`，仅含 `name: str | None = None`）**；在 `account/position_store.py` 重放历史已冻结 `account_batches.request` 的唯一入口处显式投影 `PositionEntry(name=v.get("name"))` 并移除 `mode='shadow'` / `policy_evaluation='pending'` 死字段。
     - `account/cycle_models.py`（`Tier 0`，零 SQL、零 `policy/*` 导入）：定义 `Thesis`、`L3Condition`、`CycleAlert`、`TierState`、`CyclePolicyBaseline`、`CycleAnalysisState`、`CycleBaselineInitRequest`、`CycleAnalysisUpdateRequest`：
       ```python
       class CyclePolicyBaseline(Value):
           policy_identity: Text
           framework: Text
           framework_confident: StrictBool
           stop_loss_pct: tuple[Decimal, Decimal]
           main_entry_ratio: Decimal
           seed_reference_cost: Money | None = None
           seed_stop_loss: tuple[Money, Money] | None = None
           seed_initial_shares: PositiveId | None = None
           seed_main_entry_basis: Money | None = None
           seed_additions_since_main: Money = Decimal("0")
           dividend_checked_through: date | None = None

       class CycleAnalysisState(Value):
           policy_baseline: CyclePolicyBaseline | None = None
           theses: list[Thesis] = Field(default_factory=list)
           active_thesis_version: StrictInt | None = None
           l3_conditions: list[L3Condition] = Field(default_factory=list)
           alerts: list[CycleAlert] = Field(default_factory=list)
           tier: TierState = Field(default_factory=TierState)
       ```
     - `account/cycle_store.py`（`Tier 2A`）：按 `(account_id, cycle_id, version)` 实现 `initialize_baseline`（若尚无记录写 `version=0`，若已有无基线记录则 CAS 追加 `latest.version + 1` 绑定 `policy_baseline`）、`update`（CAS 校验 `expected_version` 并**自动前向继承 `latest.policy_baseline`**；论点版本号按 `max((t.version for t in state.theses), default=0) + 1` 单调递增）、`advance_dividend_watermark`、`current`、`history`。
     - `account/ledger.py`：改读 `account_books`（`is_bound = 1`），提供 `verified_bound_account(conn, *, verify_evidence=True) -> str`，清理 `'shadow'` 与 `'external'` 报告生产者遗留分支，`account_submit` 保持 100% 纯经济平账校验。

7. **物理清空 `policy/v0/` 并建立内聚化 `policy/` 纯函数引擎与有状态服务**：
   * 物理删除 28 个旧策略代码/脚本文件（`[Delete]`）：
     - `policy/v0/` 全部 18 个 `.py`：`./a_share_research/policy/v0/__init__.py`、`./a_share_research/policy/v0/account_projection.py`、`./a_share_research/policy/v0/account_store.py`、`./a_share_research/policy/v0/commands_holdings.py`、`./a_share_research/policy/v0/commands_monitor.py`、`./a_share_research/policy/v0/db.py`、`./a_share_research/policy/v0/domain.py`、`./a_share_research/policy/v0/framework_catalog.py`、`./a_share_research/policy/v0/market_quotes.py`、`./a_share_research/policy/v0/monitor_contract.py`、`./a_share_research/policy/v0/monitor_research.py`、`./a_share_research/policy/v0/paths.py`、`./a_share_research/policy/v0/portfolio_scenario.py`、`./a_share_research/policy/v0/position_size.py`、`./a_share_research/policy/v0/research_client.py`、`./a_share_research/policy/v0/risk_budget.py`、`./a_share_research/policy/v0/risk_gates.py`、`./a_share_research/policy/v0/risk_policy.py`；
     - `policy/` 顶层 9 个碎片模块与 1 个旧月报脚本：`./a_share_research/policy/account_input.py`、`./a_share_research/policy/benchmark.py`、`./a_share_research/policy/capture.py`、`./a_share_research/policy/daily_brief.py`、`./a_share_research/policy/derived.py`、`./a_share_research/policy/evaluation.py`、`./a_share_research/policy/holdings_check.py`、`./a_share_research/policy/monitor.py`、`./a_share_research/policy/stop_alert.py`、`./ops/hermes/a-stock-benchmark-monthly.sh`。
   * 指南文档上移（6 个 `[Delete]` + 6 个 `[Create]`）：删除 `./a_share_research/policy/v0/RULES.md`、`./a_share_research/policy/v0/guide/a-stock-monitor/SKILL.md`、`./a_share_research/policy/v0/guide/a-stock-monitor/references/daily-monitoring-and-l3.md`、`./a_share_research/policy/v0/guide/a-stock-monitor/references/decision-table.json`、`./a_share_research/policy/v0/guide/a-stock-monitor/references/portfolio-risk.md`、`./a_share_research/policy/v0/guide/a-stock-monitor/references/valuation-and-annual-review.md`；新建 `./a_share_research/policy/RULES.md`、`./a_share_research/policy/guide/a-stock-monitor/SKILL.md`、`./a_share_research/policy/guide/a-stock-monitor/references/daily-monitoring-and-l3.md`、`./a_share_research/policy/guide/a-stock-monitor/references/decision-table.json`、`./a_share_research/policy/guide/a-stock-monitor/references/portfolio-risk.md`、`./a_share_research/policy/guide/a-stock-monitor/references/valuation-and-annual-review.md`。
   * 新建 8 个 `Tier 0` 纯函数策略模块与 1 个 `Tier 2C-1` 服务模块（全部显式 `[Create]`）：
     - `./a_share_research/policy/domain.py`（`[Create]`，`Tier 0`）、`./a_share_research/policy/framework_catalog.py`（`[Create]`，`Tier 0`）、`./a_share_research/policy/risk.py`（`[Create]`，`Tier 0`，内聚合并原 `risk_policy` + `risk_budget` + `risk_gates`，全 `Decimal` 计算，移除 `cli_override`/`compatibility_default`）、`./a_share_research/policy/position_size.py`（`[Create]`，`Tier 0`）、`./a_share_research/policy/portfolio_scenario.py`（`[Create]`，`Tier 0`）、`./a_share_research/policy/research_cards.py`（`[Create]`，`Tier 0`，承接原 `monitor_research.py` 去 SQL 后的盲研卡机会匹配、注意项提取与摘要纯函数，并彻底剔除 `"等证据"` 可执行分支）；
     - `./a_share_research/policy/models.py`（`[Create]`，`Tier 0`）：定义 `GapField`（覆盖全部 18 个缺口字段字面量）、`GapActionCode`、`DataGap`、**唯一拍板的 11 个 `Escalation` 子类**（① `PriceStopEscalation(reason_code: Literal["price_stop_1", "price_stop_2"], code: str, price: Decimal, stop_price: Decimal)`、② `DailyDropEscalation`、③ `RelativeUnderperformanceEscalation`、④ `TierReviewEscalation`、⑤ `AlertDueEscalation`、⑥ `L3Escalation`（覆盖 `l3_review_due | l3_candidate | l3_watch`）、⑦ `ThesisReviewEscalation`、⑧ `RiskBudgetEscalation`、⑨ `QuoteGapEscalation`、⑩ `DenominatorMissingEscalation`、⑪ `DataConflictEscalation`，精确覆盖 14 个 `reason_code`），每个类实现单源中文 `render_zh() -> str` 与带 `self.code` 前缀的 `dedup_key`；定义 `MonitorAccountSummary`、`MonitorHoldingRow`、`QuoteCoverage`、`MonitorSnapshot`、`StopAlertResult`、`DividendCheckResult`、`HoldingsCheckResult` 及状态提取纯函数 `monitor_status`、`receipt_status`、`monitor_attention`；
     - `./a_share_research/policy/monitor_engine.py`（`[Create]`，`Tier 0`）：纯函数实现基于 `Cycle` 经济事件、`position_distributions` 与 `CyclePolicyBaseline` 的 `reference_cost` / 两档止损重算（`ROUND_HALF_EVEN` 到 `0.001`；期初种子未发生切账后加仓/除权时直接采用 `seed_stop_loss`，否则按 `seed_initial_shares`、`seed_main_entry_basis`、`seed_additions_since_main` 与 `main_entry_ratio` 递推；`515800` 零止损线；`policy_baseline is None` 输出 `DataGap(field="framework")`）、监控快照生成、盘中止损分级与未记分红核对；
     - `./a_share_research/policy/service.py`（`[Create]`，`Tier 2C-1`）：承载 `watermarks(conn)`、`initialize_cycle_baseline(...)`、锁外行情采集 + `monitor_engine` 纯计算 + `policy_evaluations` 强类型落库与并发 CAS 重试。
   * 修改既有策略、调用方、Web 资产与运维配置（`[Modify]`）：
     - 策略与领域调用方：`./a_share_research/policy/__init__.py`、`./a_share_research/policy/identity.py`（更新 `GUIDE`/`RULES` 路径，仅允许安装/激活 v4 政策）、`./a_share_research/policy/registry.py`（移除 `_evaluation_columns`/`_capture_mode` 旧探针，`_version()` 对非活跃历史归档 v3 行仅返回元数据不做文件哈希重算）、`./a_share_research/policy/account_view.py`、`./a_share_research/policy/presentation.py`、`./a_share_research/scans.py`（迁入 `company_card` 与 `card_checks` 并移除 `scans.legacy_sql` v7 回退，不再导入 `service`）、`./a_share_research/ready_set.py`、`./a_share_research/event_discovery.py`、`./a_share_research/screening.py`、`./a_share_research/reading.py`、`./a_share_research/overview.py`（未命中归档评估返回 `{"id": eval_id, "archived": True}`，不再导入 `service` 与 `template_filters`）、`./a_share_research/candidates.py`、`./a_share_research/capital_snapshot.py`、`./a_share_research/capital_material.py`、`./a_share_research/capital_scoring.py`、`./a_share_research/capital_recommendations.py`、`./a_share_research/service.py`、`./a_share_research/template_filters.py`（删除 130 行英文正则反解，改调 `item.render_zh()`）、`./a_share_research/tools/advisor_text.py`、`./a_share_research/tools/scheduling.py`（改从 `tools` 导入 `Context`/`ToolError`，彻底移除对 `tools/registry.py` 与 `policy.benchmark` 的导入）、`./a_share_research/tools/registry.py`、`./a_share_research/web.py`（清理 `mode="account-shadow"`）、`./a_share_research/web_account.py`、`./ops/hermes/ashare_schedule.py`；
     - 前端模板与脚本（6 个，`[Modify]`）：`./a_share_research/templates/ledger_new.html` 与 `./a_share_research/static/ledger.js`（移除入账表单对已删 `policy_v0_profiles` / `policy_identity` / `framework` 的耦合，对账页仅提交纯经济字段）、`./a_share_research/templates/_overview.html` 与 `./a_share_research/templates/overview.html`（移除 `account.mode == 'ledger'` 旧分支并适配 `Decimal` 强类型字段与归档评估占位）、`./a_share_research/templates/monitor_detail.html`、`./a_share_research/templates/policy.html`。

8. **Phase 1 同步闭环的测试增删改（确保 Phase 1 末 `uv run pytest` 100% 全绿）**：
   * 删除 21 个已退役桥接/旧表测试（`[Delete]`）：`./tests/test_projection_ids.py`、`./tests/test_v0_account_projection.py`、`./tests/test_v0_account_store.py`、`./tests/test_benchmark_evaluation.py`、`./tests/test_analysis_scope_migration.py`、`./tests/test_policy_account_input.py`、`./tests/test_policy_capture.py`、`./tests/test_policy_derived_evaluation.py`、`./tests/test_policy_evaluation.py`、`./tests/test_policy_holdings_check.py`、`./tests/test_daily_evaluation.py`、`./tests/test_holdings_check_evaluation.py`、`./tests/test_stop_evaluation.py`、`./tests/policy_v0/__init__.py`、`./tests/policy_v0/conftest.py`、`./tests/policy_v0/helpers.py`、`./tests/policy_v0/test_boundaries.py`、`./tests/policy_v0/test_feasibility.py`、`./tests/policy_v0/test_monitor_contract.py`、`./tests/policy_v0/test_risk_policy.py`、`./tests/policy_v0/research/__init__.py`；
   * 迁移 `tests/policy_v0/research/test_cache.py`、`tests/policy_v0/monitor/*`（11 个）及 `tests/policy_v0/fixtures/*`（17 个）至扁平 `tests/policy/` 并新建 `./tests/test_cutover_v32.py`（共 29 个原路径 `[Delete]`，34 个新路径显式 `[Create]`）：
     - `[Delete]`（29 个）：`./tests/policy_v0/research/test_cache.py`、`./tests/policy_v0/monitor/__init__.py`、`./tests/policy_v0/monitor/test_concentration.py`、`./tests/policy_v0/monitor/test_daily_brief.py`、`./tests/policy_v0/monitor/test_liquidity_shock.py`、`./tests/policy_v0/monitor/test_monitor_snapshot.py`、`./tests/policy_v0/monitor/test_opportunity_digest.py`、`./tests/policy_v0/monitor/test_research_cards.py`、`./tests/policy_v0/monitor/test_research_cautions.py`、`./tests/policy_v0/monitor/test_research_opportunity.py`、`./tests/policy_v0/monitor/test_risk_closure.py`、`./tests/policy_v0/monitor/test_skill_contract.py`、`./tests/policy_v0/fixtures/monitor/agent-behavior-snapshots.json`、`./tests/policy_v0/fixtures/monitor/five-holding-snapshot.json`、`./tests/policy_v0/fixtures/monitor/opportunity-cards-20261102.json`、`./tests/policy_v0/fixtures/monitor/reference-evidence-cards.json`、`./tests/policy_v0/fixtures/monitor/research-add-trigger.json`、`./tests/policy_v0/fixtures/monitor/research-card-stance.json`、`./tests/policy_v0/fixtures/monitor/research-cards.json`、`./tests/policy_v0/fixtures/monitor/research-cautions-20261105.json`、`./tests/policy_v0/fixtures/sina/20261119-0904-preopen.txt`、`./tests/policy_v0/fixtures/sina/20261119-0931-intraday.txt`、`./tests/policy_v0/fixtures/sina/20261204-close-review.txt`、`./tests/policy_v0/fixtures/tushare/20250407-daily.csv.gz`、`./tests/policy_v0/fixtures/tushare/20250407-stk_limit.csv.gz`、`./tests/policy_v0/fixtures/tushare/20250407-suspend_d.csv`、`./tests/policy_v0/fixtures/tushare/20261204-daily.csv.gz`、`./tests/policy_v0/fixtures/tushare/20261204-stk_limit.csv.gz`、`./tests/policy_v0/fixtures/tushare/20261204-suspend_d.csv`；
     - `[Create]`（34 个）：`./tests/test_cutover_v32.py`、`./tests/policy/__init__.py`、`./tests/policy/conftest.py`、`./tests/policy/helpers.py`、`./tests/policy/test_cache.py`、`./tests/policy/test_risk_policy.py`、`./tests/policy/test_feasibility.py`、`./tests/policy/test_concentration.py`、`./tests/policy/test_daily_brief.py`、`./tests/policy/test_liquidity_shock.py`、`./tests/policy/test_monitor_snapshot.py`、`./tests/policy/test_opportunity_digest.py`、`./tests/policy/test_research_cards.py`、`./tests/policy/test_research_cautions.py`、`./tests/policy/test_research_opportunity.py`、`./tests/policy/test_risk_closure.py`、`./tests/policy/test_skill_contract.py`、`./tests/policy/fixtures/monitor/agent-behavior-snapshots.json`、`./tests/policy/fixtures/monitor/five-holding-snapshot.json`、`./tests/policy/fixtures/monitor/opportunity-cards-20261102.json`、`./tests/policy/fixtures/monitor/reference-evidence-cards.json`、`./tests/policy/fixtures/monitor/research-add-trigger.json`、`./tests/policy/fixtures/monitor/research-card-stance.json`、`./tests/policy/fixtures/monitor/research-cards.json`、`./tests/policy/fixtures/monitor/research-cautions-20261105.json`、`./tests/policy/fixtures/sina/20261119-0904-preopen.txt`、`./tests/policy/fixtures/sina/20261119-0931-intraday.txt`、`./tests/policy/fixtures/sina/20261204-close-review.txt`、`./tests/policy/fixtures/tushare/20250407-daily.csv.gz`、`./tests/policy/fixtures/tushare/20250407-stk_limit.csv.gz`、`./tests/policy/fixtures/tushare/20250407-suspend_d.csv`、`./tests/policy/fixtures/tushare/20261204-daily.csv.gz`、`./tests/policy/fixtures/tushare/20261204-stk_limit.csv.gz`、`./tests/policy/fixtures/tushare/20261204-suspend_d.csv`；
   * 同步更新受 v32 DDL 与账户/策略接口变更影响的全部支持夹具与测试（`[Modify]`）：`./tests/conftest.py`、`./tests/support/account_analysis.py`、`./tests/support/accounts.py`、`./tests/support/backup.py`、`./tests/support/evaluations.py`、`./tests/support/hermes.py`、`./tests/support/mcp.py`、`./tests/support/policy.py`、`./tests/support/policy_replay.py`、`./tests/support/positions.py`、`./tests/support/reports.py`、`./tests/support/scans.py`、`./tests/support/web.py`、`./tests/test_db.py`、`./tests/test_data_foundation.py`、`./tests/test_integrity.py`、`./tests/test_backup.py`、`./tests/test_deploy.py`、`./tests/test_deploy_policy.py`、`./tests/test_deploy_tools.py`、`./tests/test_api_keys.py`、`./tests/test_remember_device.py`、`./tests/test_account.py`、`./tests/test_account_audit.py`、`./tests/test_account_analysis.py`、`./tests/test_account_current.py`、`./tests/test_account_ledger.py`、`./tests/test_account_nav.py`、`./tests/test_analysis_transitions.py`、`./tests/test_cycle_analysis.py`、`./tests/test_position_store.py`、`./tests/test_positions.py`、`./tests/test_policy_identity.py`、`./tests/test_policy_ledger_monitor.py`、`./tests/test_policy_monitor.py`、`./tests/test_policy_portfolio_scenario.py`、`./tests/test_policy_position_size.py`、`./tests/test_policy_presentation.py`、`./tests/test_policy_registry.py`、`./tests/test_policy_samples.py`、`./tests/test_holdings_context.py`、`./tests/test_hermes_schedule.py`、`./tests/test_hermes_tools_advisor.py`、`./tests/test_ops_hermes.py`、`./tests/test_overview.py`、`./tests/test_scans.py`、`./tests/test_scheduling.py`、`./tests/test_tools_account.py`、`./tests/test_tools_cli.py`、`./tests/test_tools_lifecycle.py`、`./tests/test_tools_service.py`、`./tests/test_web_account_forms.py`、`./tests/test_web_candidates.py`、`./tests/test_web_ledger.py`、`./tests/test_web_policy.py`、`./tests/test_layering.py`。

### Phase 2: 强类型 `RunRequest`、Contract 27 `disposition`、批次/资金单源化与 `agent-runner` 工具表闭环

**阶段目标与绿灯检查点**：切换 `RunRequest` 判别联合与 `runs.intent` 消费链路、升级 `JUDGMENT_CONTRACT = 27`（`SourceDoc.disposition` + `CurrentReport` 退役字段剥离）、切换 `batches.groups`/`h1_meta` 全链路消费与模板、落地整数索引 `ResearchAskTarget` 及 `research://run/context` 内聚 `stage_tools`/`compute_tools`，并同步更新全部研究/批次/资金/Runner 测试。阶段结束执行 `uv run pytest` 与 `node --test agent-runner/tests/runner.test.ts` 必须 100% 全绿通过。

#### Target Files (`Phase 2`)

9. **研究契约 27、判别联合 `RunRequest` 与历史分支清零**：
   * 修改 `./a_share_research/contract.py`、`./a_share_research/report.py`、`./a_share_research/stance.py`、`./a_share_research/disclosure_checks.py`、`./a_share_research/checking.py`、`./a_share_research/reviewing.py`、`./a_share_research/drafts.py`、`./a_share_research/research.py`、`./a_share_research/research_queries.py`、`./a_share_research/db.py`、`./a_share_research/service.py`（`[Modify]`）：
     - `contract.py`：`JUDGMENT_CONTRACT = 27` 并加入 `INDEPENDENT_SECOND_CHECK_CONTRACTS`。
     - `report.py`：① 定义 10 变体 `RunRequest` 判别联合（`extra="forbid"`）与 `PublicDisclosureEvent`；② `SourceDoc` 新增 `disposition: Literal["included", "immaterial", "unable"] | None = None`；③ 拆开宽读模型 `Report` 与严写模型 `CurrentReport`（`CurrentReport`、`COMPACT_FIELDS`、`CARD_FIELDS` 彻底移除 `relative` 与 `producer`），删除 `report.py:160-169` 的 v1 `_ADAPTER`；④ `report.event_evidence(body, event)` 正式处理 `"included" | "immaterial" -> 已结案`、`"unable" -> 未结案`、`None -> 引文与账期覆盖推导`（零 `'无法判断'` 子串否决）。
     - `stance.py`：移除 `stance_add_trigger()` 中对 `"等证据"` 的反向遗留投影（仅保留 `StoredStance` 只读反序列化供 `validation.py` 与 `disclosure_checks.py` 记分）。
     - `checking.py`、`reviewing.py`、`service.py`、`research.py`：`checking._prior_valuation_drift` 改读 `run.intent == "continuation"` 并增加非空 `events` 的 `SourceDoc.disposition` 完备性与 `"included"` 引文校验；`reviewing.py` 与 `service.py:18, 696` 同步移除 `legacy_issue_view`；`research.prior_question(prior)` 删除旧回放无 `announcement_searches` 兼容分支（保持 6 行纯函数，不新建冗余 `.j2` 文件）；`service.requester()` 移除 pre-v25 PAT `token_hash` 身份桥与裸 `request_id` 扫描回退。

10. **提示词静态注入、单源工具 Schema 与既有 `research://run/context` 扩展**：
    * 修改 `./a_share_research/prompts.py`、`./a_share_research/research_mcp.py`、`./a_share_research/research_tools.py`、`./a_share_research/model_profile.py`、`./a_share_research/runner_process.py`（`[Modify]`，`Tier 2B`），修改模板 `./a_share_research/prompts/capital_decide_system.j2`、`./a_share_research/prompts/events.j2`、`./a_share_research/prompts/output_schema.j2`、`./a_share_research/prompts/patch_schema.j2`、`./a_share_research/prompts/protocol.j2`、`./a_share_research/prompts/review_system.j2`、`./a_share_research/prompts/prior.j2`、`./a_share_research/prompts/explore.j2`、`./a_share_research/prompts/repair.j2`（9 个 `.j2` `[Modify]`），以及 `./agent-runner/research.ts`（`[Modify]`）：
      - 研究四阶段 `*_system.j2` 严格维持零单任务动态参数；`protocol.j2`、`output_schema.j2`、`patch_schema.j2`、`events.j2`、`review_system.j2` 同步登记 `sources[i].disposition` 规则；`prompts.render_capital_system_prompt(active_profile)` 向 `capital_decide_system.j2` 注入 `active_profile.limits` 与静态阈值常量。
      - `research_mcp.py`：用 `core.json_schema.strict_tool_schema` 从 `DraftInput`、`PatchInput`、`ReviewDecisionInput` 单源导出工具 Schema（删除 98 行手写字典），并在既有 `research://run/context` 返回载荷中注入 `stage_tools`（含 `repair.fallback_submit = "submit_draft"`）与 `compute_tools = ["calculate", "valuation"]`。
      - `agent-runner/research.ts`：扩展 `runContextSchema` 校验 `stage_tools` 与 `compute_tools`，删除文件顶部硬编码的 `repairEvidence`、`authorEvidence`、`computes` 与阶段提交工具名硬编码，保持 `submit_patch` 校验失败时启用 `fallback_submit` 隐藏回退语义不变。
      - `research_tools.py:770` 与 `reading.py:201`：新写入可比公司快照 `source` 补充 `"name"`，读取侧优先读 `source.get("name")` 并保留 `label.rsplit("·", 1)[0]` 回退；`model_profile.py` 通过 `verify_runner` 回调解除与 `runner_process.py` 的双向导入。

11. **初筛批次 `TrackedGroup`、记分队列与资金 `ResearchAskTarget` 切换**：
    * 修改 `./a_share_research/batches.py`、`./a_share_research/charts.py`、`./a_share_research/screening_factors.py`、`./a_share_research/screening.py`、`./a_share_research/backtest.py`、`./a_share_research/validation.py`、`./a_share_research/hypotheses.py`、`./a_share_research/zones.py`、`./a_share_research/judgment_scoring.py`、`./a_share_research/capital_simulation.py`、`./a_share_research/capital_recommendations.py`、`./a_share_research/capital_decide.py`（`[Modify]`）及 6 个研究/批次 HTML 模板 `./a_share_research/templates/_batch_pool.html`、`./a_share_research/templates/_charts.html`、`./a_share_research/templates/_macros.html`、`./a_share_research/templates/batch.html`、`./a_share_research/templates/batches.html`、`./a_share_research/templates/report.html`（`[Modify]`）：
      - `batches.py`：定义 `class TrackedGroup(Value): codes: list[Code]; seats: PositiveId; candidates: list[dict[str, Any]] | None = None`；删除 `MECHANICAL_VERSIONS`、`RULE`（v1.1 旧常量）与 5 版本 `if/else`（同步清理 `screening_factors.py:162` 旧版本判断），`batches.returns()` 简化为遍历 `batch["groups"]` 的 6 行循环；存量批次 1–3 与新批次统一通过 `groups`（支持键 `Q20/Q5/L5/TOP/BOTTOM/S10/SQ3/SL3`）与 `h1_meta` 读取。
      - `validation.py`、`hypotheses.py`、`zones.py`、`judgment_scoring.py`：`validation.py` 删除 `BATCH_QUESTION`、`PRAGMA table_xinfo(runs)` 探针及 CLI `--hypotheses` 反向导入（迁至 `judgment_scoring.py`），直接消费 `(run.intent, holdings_aware)`；周度摘要排版统一归入 `tools/advisor_text.py`。
      - `charts.py`：现金流模式参数改为 `FlowMode = Literal["operating", "free_cash_flow", "capex"]`。
      - `capital_recommendations.py` 与 `capital_decide.py`：`ResearchAsk` 严格仅接收 `target: ResearchAskTarget`（`CardGapRef` 或 `PresetQuestionRef`），`validate_proposal` 接收运行时 `active_profile.limits.capital_research_requests`；`capital_decide.py` 使用 `core.json_schema` 单源 Schema 并调用 `research_queries.enqueue_blind_run`（`CapitalFollowupRun`，不再反向导入 `service.py`）。

12. **Phase 2 同步更新的测试清单（`[Modify]`）**：
    * `./tests/test_annual_batch.py`、`./tests/test_capital_decide.py`、`./tests/test_capital_recommendations.py`、`./tests/test_capital_simulation.py`、`./tests/test_capital_snapshot.py`、`./tests/test_charts.py`、`./tests/test_check.py`、`./tests/test_company_card.py`、`./tests/test_continuation.py`、`./tests/test_event_reviews.py`、`./tests/test_hypotheses.py`、`./tests/test_judgment_contract.py`、`./tests/test_model_profile.py`、`./tests/test_peer_snapshots.py`、`./tests/test_prompts.py`、`./tests/test_repair.py`、`./tests/test_report.py`、`./tests/test_research_mcp.py`、`./tests/test_review_evidence.py`、`./tests/test_scheduled_annual.py`、`./tests/test_screening.py`、`./tests/test_screening_entry.py`、`./tests/test_service_http.py`、`./tests/test_stance.py`、`./tests/test_validation.py`、`./tests/test_web_reading.py`、`./tests/test_worker_recovery.py`、`./agent-runner/tests/runner.test.ts`、`./agent-runner/tests/stdio_worker.py`。

### Phase 3: 单文件 `web_auth.py` 零裸 SQL 收口、防退化静态门禁封顶与文档同步

**阶段目标与绿灯检查点**：完成 `web.py` 认证与 OAuth 路由抽离至单一 `web_auth.py`（会话 SQL 并入 `oauth_store.py`，实现非运维 `Tier 3` 100% 零 SQL），落地 `tests/test_layering.py` 2.0 八项硬门禁、Contract 27 表面 SHA-256 摘要门禁与 `BASELINE_SCHEMA_V32` 冻结同构门禁，并同步全仓架构文档。

#### Target Files (`Phase 3`)

13. `./a_share_research/oauth_store.py`、`./a_share_research/oauth.py`、`./a_share_research/login_token.py`（`[Modify]`，`Tier 1`），`./a_share_research/reading.py`（`[Modify]`，`Tier 2C-3`），`./a_share_research/web.py`（`[Modify]`，`Tier 3`），`./a_share_research/web_auth.py`（`[Create]`，`Tier 3`）
    * **Actionable Steps**:
      - 将原 `web.py` 中对 `sessions`、`remembered_devices`、`device_sessions` 表的全部参数化 SQL 函数并入 `oauth_store.py`（不新建 `session_store.py`）；`oauth.py` 在令牌交换函数内延迟调用 `core/providers/github_oauth.py`。
      - 新建单一 `web_auth.py` 统一承载 GitHub 登录、验收令牌登录、设备会话与 MCP OAuth 2.1 授权/令牌端点（不新建 `web_oauth.py`）；将 `web.py` 剩余的个股页与批次页只读查询下沉至 `reading.py`，`/ready` 调用 `db.check_ready(conn)`，使 `web.py`、`web_auth.py`、`web_account.py` 全部达成 **0 处 SQL 调用**。

14. **防退化门禁封顶与文档同步**：
    * 修改测试 `./tests/test_layering.py`、`./tests/test_judgment_contract.py`、`./tests/test_prompts.py`、`./tests/test_db.py`、`./tests/test_login_token.py`、`./tests/test_web_oauth.py`（`[Modify]`）：
      - `tests/test_layering.py`：完整启用 Technical Plan §3.4 定义的 **8 项静态防退化门禁**（113 模块精确路径 Default-Deny `TIER_MAP`、全包 Tarjan 0-SCC 无环断言、子域横向隔离与既有禁令继承、`Tier 0` 标准库白名单与 `BaseModel` `extra="forbid"` 检查、非运维 `Tier 3` 全面零 SQL、Web 子进程零重依赖与零 `core.providers` 加载、唯一外部网络出口白名单、`agent-runner/*.ts` 零硬编码业务工具名与零 `any`/`@ts-ignore` 检查）。
      - `tests/test_judgment_contract.py` & `tests/test_prompts.py`：锁定 `JUDGMENT_CONTRACT = 27` 契约表面联合 SHA-256 摘要门禁，并断言跨不同公司渲染的研究四阶段 `(system_prompt, tools)` 字节 100% 恒等。
      - `tests/test_db.py`：锁定 `BASELINE_SCHEMA_V32` SHA-256 哈希，并注入一条合成 `_migrate_v33` 验证 `0 -> 32 -> 33` 与直建表结构同构。
    * 同步架构与运维文档（7 个 `[Modify]`）：`./ARCHITECTURE.md`、`./AGENTS.md`、`./DESIGN.md`、`./README.md`、`./docs/research.md`、`./docs/judgment-validation.md`、`./docs/implementation-plan.md`。

### Test Plan & Verification Gates

#### 1. 必测正向与故障注入边界用例规格

* **`tests/test_cutover_v32.py`**：
  - *Happy Path*：构造含切账前 `515800` 与普通股票种子（带送转股与分红历史）、非空历史 `policy_evaluations` 最大 ID（如 `id=185`）、历史 v3 与活跃 v4 `policy_versions`、未初始化 `account_id=''` 分析行、旧 v7 无 `summary` 扫描行、`kind='price'` 运行、失败 `scan_events.run_id`、`calls.prompt_base` 三层链、`scheduled_runs`（非空 `evaluation_id` + `acked` 状态）、Contract 26 含 `"等证据"` 报告、批次 1–3 及已冻结 `capital_recommendations` 的完整 v31 库，执行导出 -> 转换 -> `--verify-baseline` + `integrity.check()`，断言退出码为 `0`、`PRAGMA user_version == 32`、表集合精确等于 `db.REQUIRED_TABLES`（33 张）、新插入 `policy_evaluations` 自增 ID 严格从 `186` 起步且全部冻结哈希零变化。
  - *Failure Injection*：① 在转换后新库人工注入 `0.01` 元现金偏差、`1 ulp` 单位净值偏差、`0.001` 元止损价偏差或篡改 1 条 `V4` 立场记录，断言 `--verify-baseline` 非零退出并精确定位失配指标；② 传入 `user_version = 31` 旧库直接调用在线 `db.migrate()`，断言立即抛出指引执行 `cutover_v32.py` 的 `RuntimeError`。
* **`tests/test_layering.py`、`tests/test_judgment_contract.py` & `tests/test_db.py`**：
  - *Happy Path*：全包 113 个 `.py` 文件 100% 命中 `TIER_MAP` 且 Tarjan 强连通环数 `== 0`；子进程 `import a_share_research.web` 确认 `sys.modules` 不含 `pandas`、`numpy`、`tushare`、`akshare`、`a_share_research.core.providers`、`a_share_research.policy.monitor_engine`、`a_share_research.tools.registry`；Contract 27 表面 SHA-256 与 `BASELINE_SCHEMA_V32` SHA-256 校验通过。
  - *Failure Injection*：向检查器分别喂入未登记新模块路径、同层双向导入环、`Tier 0` 内调用 `os.getenv` 或未设 `extra="forbid"` 的 `BaseModel`、`Tier 2A` 导入 `policy`、`worker.py` 内调用 `.execute(`、`agent-runner` 内含 `as any` 以及篡改 1 个字符的研究 `.j2` 模板，断言全部精准阻断。
* **`tests/test_policy_monitor.py` & `tests/test_account_ledger.py`**：覆盖① `PositionEntry` 对未知多余字段严格抛校验错误，而历史已冻结批次无损重放；② 新股无 `CyclePolicyBaseline` 时 `account_submit` 200 平账且监控输出 `DataGap(field="framework")`，补调 `initialize` 与多次 `update` 后 `policy_baseline` 自动跨版本携带；③ 准现金 `515800` 零止损线且计入组合分母；④ 政策换版后老周期加仓（含小数金额 `seed_additions_since_main`）与送转股按冻结 `CyclePolicyBaseline` 精确重算止损价。
* **`tests/test_check.py`、`tests/test_scans.py` & `agent-runner/tests/runner.test.ts`**：覆盖① `RunRequest` 盲研变体传入 `holdings_snapshot` 或自由文本 `question` 时在 Pydantic 边界直接拒绝；② Contract 27 `disposition` 的 `"included"`（强制引文）、`"immaterial"`（免引文结案）、`"unable"`（未结案）三分支；③ `agent-runner/research.ts` 从 `research://run/context` 的 `stage_tools` 动态装配工具、`compute_tools` 免扣 `fetch_calls` 及 `repair` 阶段 `submit_patch -> submit_draft` 降级回退。

#### 2. 合并前阻断校验命令序列（Pre-Merge CI Gates）

1. `uv run ruff check a_share_research scripts tests`（退出码 `0`）
2. `uv run pytest tests/test_layering.py tests/test_judgment_contract.py tests/test_prompts.py tests/test_db.py`（退出码 `0`）
3. `uv run pytest`（全量 Python 套件退出码 `0`，如宿主机存在私有样本归档则额外确认 `tests/test_policy_samples.py` 非 `skipped` 通过）
4. `node --test agent-runner/tests/runner.test.ts`（退出码 `0`）
5. 变更规模核查：`git diff --shortstat 4861290a..HEAD -- 'a_share_research/**/*.py' 'a_share_research/*.py' 'agent-runner/*.ts'` 确认非测试生产代码净删减 `≥ 4,200` 行。

#### 3. 发布后跟踪事项（Post-Release Follow-up，非合并前 CI 门禁）

* 维护窗口完成生产库 `cutover_v32.py` 跨容器双阶段切换并上线 Contract 27 后，按 `AGENTS.md` `D1` 规程在一周内在独立 `EVAL_REPORT_DIR` 中完成 11 股 `EVAL_SET` 评估集与 `600519` / `603606` 同材料稳定性对照归档。

*Finalized & Approved with EGM (2026-12-10)*
