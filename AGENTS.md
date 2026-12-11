# a-share-research Agent 规则

统一约束所有 Agent 宿主的工程协作；`CLAUDE.md` 直接加载本文件。用户当次明确指令优先（下方“仅限所有者本人操作”项除外），本文件在宿主实际授予权限内生效。

## 文档职责

本文件规定架构不变量、授权、安全红线、协作与 A–G 门禁；实现与操作配方见下表，以代码与测试为准。例外：冻结记分判据以[判断验证规范](docs/judgment-validation.md)为准。改动前阅读归属文档，跨模块改动同步更新。

| 职责领域 | 归属文档 |
|---|---|
| 文档路由、架构锚点、授权分层、跨任务安全与运维红线、多会话协作与 A–G 验证门禁 | `AGENTS.md`（本文件） |
| 产品目标、评价口径、核心路径、体验原则与视觉组件规范 | [产品与界面设计](DESIGN.md) |
| 资金决定回路、模块归属、进程与鉴权边界、行情网关、runner 与数据迁移治理 | [系统架构](ARCHITECTURE.md) |
| 研究自主权、数据口径、情景估值、独立复核、接续议程、扫描与方法库 | [研究规范](docs/research.md) |
| 年度初筛、事件发现、开仓就绪、历史回测、判断契约、前瞻记分与稳定性 | [候选初筛与判断验证](docs/judgment-validation.md) |
| 排期观察、已交付里程碑与当前生产代码基线 | [实施计划](docs/implementation-plan.md) |
| 本地运行、Web/MCP 协议、宿主客户端、账户/政策命令、部署、跨版本回退与 Hermes 调度 | [运行与运维手册](README.md) |

## 架构锚点与演进原则

- **核心不变量**：已冻结判断保持原貌；事实溯源至一手披露或行情表，派生计算经受控工具核验；在服务端投影层严格隔离认知上下文（资金决定与盲研隔离见[系统架构](ARCHITECTURE.md#资金决定回路)，知仓隔离见[研究规范](docs/research.md#知仓研究)）。
- **边界约束与脚手架管理**：用强类型 Schema、统一口径的程序锚点与可操作报错约束输入输出，不以提示词硬编码限制取证路径与推理步骤。提示词补丁、阶段划分与调用上限按可演进脚手架管理：针对特定失败样本增加的规则在模板旁用 `{# 样本: … #}` 留痕，模型升级后重跑样本确认稳定即移除。
- **根因导向**：研究或决策触及运行上限时，先核查调用轨迹与证据增量，优先修复空转、工具误拒或停止判据而非盲调上限。

## 授权

**常设授权（直接执行）**：
- 端到端主导设计、编码、文档、验证与仓库提交推送；可自主识别改进项，调整提示词、研究工具、机械核验、方法卡、`a_share_research/policy/`（规则实现、`RULES.md`、`guide/`）以及 [`model_profile.json`](a_share_research/model_profile.json)（角色与运行上限）和 `DATA_DIR/models.json`；可委派子任务，提交前须核验其改动与测试结果。
- 使用 `uv add` / `uv remove` 管理开发与生产依赖并提交 `uv.lock`（新增生产依赖自审必要性与镜像影响，无需逐次审批）；运行真实付费行情与模型研究/评估任务（含单股验证、评估集与同材料稳定性对照）。
- 启停开发实例、常规运维 Web/MCP 与宿主客户端（含生产 `backup`/`integrity`、只读 MCP、`ops/hermes/install.py --apply`、`ops/clients/prepare.py` 与按需安装）。
- 按[凭据与验收规程](README.md#凭据签发与发布后只读验收)签发 ≤15 分钟只读 `login_token`；私有临时状态仅用于只读页，跳过规程所列的 403 路径，用毕或异常须吊销并清理。
- 管理 PAT 与 `web-owner-proxy`：按[凭据命令](README.md#服务端点凭据与客户端包)签发 `assistant` 角色 PAT 至 `0600` 私有文件，轮换/撤销在用 Hermes PAT 或停用代理前须核对定时去重及网页代理影响。
- 可启停或重启生产容器：先确认发布锁空闲，核查最新发布状态与容器实况，排除进行中的发布，重启 worker 前核查队列与后台任务。异常部分存活仅可先收敛至全停服再按[恢复规程](README.md#故障恢复与跨版本回退)处置；常规维护限 `docker compose stop/start/restart`，严禁在 `deploy.py` 外执行 `docker compose up -d`。
- 在主工作区经[固定入口](README.md#部署政策校验与回退)例行发布与迁移（含表列重构、数据迁移、非需批项 Compose/`.env` 经 `--allow-config` 发布）；遵守下列 Git 与 A–G 门禁。

**需当次明确授权（获批后可由 Agent 执行）**：
- 切换公网域名或 Nginx 拓扑、新增生产常驻服务、操作已归档 `a-stock-tracker`（早期独立持仓跟踪旧仓）资产；
- 调用 MCP 账户写入工具（账本入账须凭核实凭证并遵循 `skill/a-share/SKILL.md`）或替换外部订阅；
- 发布时每次使用 `--allow-frozen-entry` 放行待入场冻结批次（配置变化或 `ENTRY_PATHS` 变更均可触发拦截）；
- 恢复生产备份或切换生产 `DATA_DIR`（可能回退备份后的新写入）；
- 清理非本任务数据、修改宿主全局系统服务、主动发送外部邮件或通知。

**仅限所有者本人操作**：
- 真实资金交易、调整线上投资政策风险参数（含 Web `/policy` 与 CLI 改参激活），以及所有者本人的网页登录与 OAuth 授权点击。

## 工程与数据规范

- **代码分层、凭据与错误处理**：模块依赖方向与静态导入边界遵循[能力与状态归属](ARCHITECTURE.md#能力与状态归属)及 `tests/test_layering.py`。全包按四层目录约定（`pure` / `infra` / `domain` / `entry`）组织，须满足单向依赖、子域与认知隔离、全包 0-SCC 无环及非运维 `entry` 零 SQL 门禁（新增 `pure` / `infra` / `entry` 模块须在测试显式归类，新业务模块默认归入 `domain`）。凭据严禁入库或经 stdout、命令行参数或日志明文输出，仓库外私有凭据文件权限须为 `0600`（宿主 pi 存储除外）。不得静默吞错：后台以 `logging` 记录，并在 Web/MCP/worker 入口边界返回明确且脱敏的错误状态；出现问题直接前向修复或回退提交。
- **迁移与幂等**：跨版本回退禁止用新版代码迁移恢复副本，见[数据层治理](ARCHITECTURE.md#数据层与迁移治理)与[跨版本回退](README.md#故障恢复与跨版本回退)。写接口的幂等键、凭据边界与非幂等操作以[工具注册表](a_share_research/tools/registry.py)及[工具契约](README.md#工具契约账户对账与政策操作)为准。

## 命令与测试

- **资源**：2 vCPU / 11 GiB，超 10 秒用 `nice -n 15`，超 5 分钟转后台。重计算或真实模型任务前只读核查生产队列（`deploy.idle` 含运行中的判断记分）、空闲 worker 后台任务（`consensus_backfill`/`event_discovery`/`capital_scoring`）与重进程；与生产合计最多 2 并发。
- **本地隔离与凭据**：显式指定独立 `DATA_DIR`（严禁指向生产 `/home/lin/a-share-research-data`）。非归档研究与回放须将 `EVAL_REPORT_DIR` 设在会话目录；开发启动、行情窗口/预算、禁止裸 `cp` 生产库及离线/在线 `pi` 凭据隔离均遵循[本地运行](README.md#项目目录与本地运行)与[模型隔离规程](README.md#模型隔离热覆写与回归测试)。及时清理本次会话副本；保留 `~/.local/share/a-share-research-evaluations/` 的 `deploy-*`、`policy-samples/`、`eval-reports/` 与归档基线。
- **验证**：按[测试入口](README.md#模型隔离热覆写与回归测试)做模块回归，跨模块跑全量，runner/协议改动加跑 Node。禁止原地改 `tests/data/` 真实样本，只在副本或测试内构造变体。

## Git 协作

- **并发隔离与安全**：保持 `origin/main` 恒可发布——需经 C/D/F/G 发版前门禁或多笔连续提交的改动优先在独立 `git worktree` 分支完成本地门禁验证后再合入推送（`deploy` 须在主工作区执行）；任何时候均禁止强推或改写已推送历史，共用工作树时同时禁止 `git stash`、`git checkout --`、`git reset --hard` 与 `git clean`。
- **提交与委派核查**：
  - 提交前用 `git status --short` 核对改动归属，确保本次提交路径（独立工作树时含暂存区）无他人文件；委派子任务改动须同时用 `git status --short -uall` 与 `git diff --name-status <委派前基线提交>` 核查未跟踪新文件。
  - 共用工作树仅含已跟踪文件时用 `git commit --only <自身路径>`；含新增文件时先 `git add -N <新文件>` 再 `git commit --only <全部自身路径>`（提交失败须立即仅对自身新增路径执行 `git reset -- <自身新文件>` 清理索引），遇他人文件冲突中止并报告。
  - 提交格式为 `type(scope): 英文摘要`（`feat`/`fix`/`refactor`/`perf`/`docs`/`test`/`chore`）。
  - 多 Agent 协作按风险分层审查：账本、政策、判断契约、权限、部署与资金决定等高风险边界由独立审查作里程碑合审与整包终审；纯机械整理或底座搬迁以确定性测试与 diff 核对为主，避免逐小包重复消耗审查配额。单包要求一次最小实现，禁止先落过渡包装或冗余别名再另开清理包。
- **发版区间**：以线上 `GIT_COMMIT` 为基线逐笔核对 `git log <生产提交>..HEAD` 的 A–G 门禁，人工确认无其他会话未完结变更方可发布。`deploy.py` 另行检查 10 个构建/应用路径（含 `README.md` 与 `.dockerignore`），其中任何未提交改动均拦截发布。归档、构建、发布固定同一 `HEAD == origin/main` 完整 SHA；主线推进须重新核对与构建，不得借 `--rollback` 跳过正向预检。

## 验证与交付

新特性在交付摘要（或[实施计划](docs/implementation-plan.md)）中指明对应的[产品目标环节](DESIGN.md#产品目标与成功标准)与[记分项](docs/judgment-validation.md)（维护修复免映射，按改动类型验收）；交付时基于当前代码与真实样本简明列出改动范围、已执行验证与待观察项。确定性逻辑用真实采集样本及基于其构造、在测试名或注释中显式标注的最小异常/伪造变体验证（放宽校验时同步验证合法输入通过且伪造变体被拒）。同提交已通过的检查直接沿用；跨会话延后补跑或受外部真实事件触发的观察项记入[实施计划待观察项](docs/implementation-plan.md#待真实事件的观察)。

| 类型 | 改动范围 | 验证与发布门禁 |
|---|---|---|
| A 展示与文档 | 页面、样式、文案、项目文档、测试 | 确定性测试。纯项目文档或纯测试免发版（政策规则/指南、方法卡、`skill/` 等运行时 Markdown 不属纯文档；注意主工作区未提交的 `README.md` 改动仍会被 `deploy.py` 洁净门禁拦截）。页面改动发布后按[只读验收规程](README.md#凭据签发与发布后只读验收)覆盖桌面与手机主路径；写交互先在隔离开发实例验证 |
| B 基础设施 | 队列、缓存、采集、解析、事件发现、部署、宿主脚本与 `skill/` | 确定性测试 + 受影响真实路径 1 次。容器代码/`skill/` 须发布，纯 `ops/`、`scripts/` 免发版。采集/解析影响模型输入或证据口径时另按 D1 递增契约。`ops/hermes/` 提交后按[定时同步](README.md#hermes-定时任务与同步)安装（涉及服务端先推送发布）；`ops/clients/`、`scripts/ashare.py` 或 `skill/` 提交后核对[客户端包](README.md#服务端点凭据与客户端包)，`skill/` 先推送发布，有产物变更避开定时窗口原子同步 |
| C 可用性修复 | 研究失败、工具误拒合理表达、事实核对缺陷 | 确定性测试 + 隔离副本失败案例重跑（`--replay` 或真实模型运行）+ 1 个正常案例；触及[判断契约](docs/judgment-validation.md#判断契约与优势假设)口径或判断输入时，同步按 D1 递增 `JUDGMENT_CONTRACT` 并履行评估集与稳定性对照要求；验证通过后经 `deploy` 发布 |
| D1 研究判断契约 | 估值/立场/预测记分规则、复核放行门或盲研/知仓/独立二检的认知隔离边界（不改上述四项语义的提示词脚手架、方法卡文案、样式与内部清理免升契约，按 `code_commit` 溯源） | 确定性测试 + 隔离副本受影响案例与 1 个正常案例，触及上述四项契约语义时递增 [`JUDGMENT_CONTRACT`](a_share_research/contract.py) 后经 `deploy` 发布；影响估值/立场/复核放行或认知隔离的契约改动在一周内补跑[评估集](docs/research.md#方法库与评估集)并做同材料[稳定性](docs/judgment-validation.md#同材料稳定性测量)对照（发版后补跑须登记至[实施计划待观察项](docs/implementation-plan.md#待真实事件的观察)，降漂移改动发版前做同材料对照） |
| D2 资金决定与初筛记分 | 纯 `capital_decide`、年度初筛或前瞻记分逻辑 | 免增 `JUDGMENT_CONTRACT`：`capital_decide` 以确定性测试 + 隔离副本真实回放验收后经 `deploy` 发布；初筛与记分须通过确定性测试，并在隔离副本验证受影响案例与 1 个正常案例，满足历史回测依据、核查 `ENTRY_PATHS` 冻结批次影响并保持已冻结历史记分零漂移后经 `deploy` 发布 |
| E 模型切换 | `DATA_DIR/models.json` 热覆写或默认档 `model_profile.json` | 热覆写在 worker 或同构环境经[热覆写入口](README.md#模型隔离热覆写与回归测试)完成合并校验、私有预检、在途检查、私有备份及原子安装，免发版。默认档改动跑 `tests/test_model_profile.py`，在无覆写的空 `/data` 预检裸默认档后发布（生产覆写可能遮蔽角色）。上线按 `profile_sha256` 分组观察[判断记分与稳定性](docs/judgment-validation.md#判断记分与稳定性) |
| F 政策与账户 | `a_share_research/policy/`（规则实现、`RULES.md`、`guide/`）、`a_share_research/account/` 及鉴权/OAuth/MCP 权限边界 | 全类经 `deploy` 发布。发布前做确定性测试（鉴权/权限边界改动须含隔离负例验证）；改动 `a_share_research/policy/` 须实跑 `tests/test_policy_samples.py` 并核实非 `skipped`。`policy:IDENTITY`（`SCHEMA_VERSION = 4`）仅绑定所有者风险参数 `parameters`，规则实现与 `guide/` 文档版本随镜像 `GIT_COMMIT`（`code_commit`）固化并由 `policy_guide` 直读磁盘：改动 `.py` 投资规则语义须同步更新 `RULES.md` 与 `guide/`；发版由 `deploy.py` 只读校验生效政策与账本作用域，不自动轮换 `activation.id`（参数调整经 Web `/policy` 或 `policy.registry` 显式激活，见 [README](README.md#部署政策校验与回退)） |
| G 迁移与配置 | 数据库迁移、`compose.yaml`、`.env`、`Dockerfile`、`pyproject.toml`/`uv.lock` | 33 表 `BASELINE_SCHEMA_V32` 以摘要冻结，后续升级在 `POST_BASELINE_MIGRATIONS` 追加，并在生产副本预演 `db migrate` 与 `integrity.py`（v31→v32 已于生产完成切换，历史切库脚本留存于 `ab4e4e8:scripts/cutover_v32.py`）。涉及跨 schema 或停机窗口的方案，须在设计阶段端到端核验 `backup → migrate/cutover → deploy.py → rollback` 全链路衔接；跨 schema 事前核对恢复步骤，需超轮替窗口留存时归档完整备份与旧镜像。配置变更先私下备份 `.env`（`0600`），保留 Web 健康端口映射，经 `deploy --allow-config` 发布；依赖/镜像变更须构建发布验收。失败或跨版本回退（恢复生产备份/切换数据目录仍须当次授权）按[故障恢复与跨版本回退](README.md#故障恢复与跨版本回退)执行 |
