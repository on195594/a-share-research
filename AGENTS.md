# a-share-research Agent 规则

统一约束所有 Agent 宿主的工程协作；`CLAUDE.md` 直接加载本文件。用户当次明确指令优先（下方“仅限所有者本人操作”项除外），本文件在宿主实际授予权限内生效。

## 文档职责

本文件仅维护**文档路由、架构锚点、授权分层、跨任务安全与运维红线、多会话协作与 A–G 验证门禁**；子系统实现、运维命令、字段名、内部常量、运行参数与工具 schema 归属对应文档及代码测试（避免跨文档抄录易变取值，冲突时以代码和测试为准；但冻结记分判据以 [judgment-validation.md](docs/judgment-validation.md) 为准，代码须照此实现）。改动前阅读对应归属文档，跨模块改动同步更新对应章节。

| 职责领域 | 归属文档 |
|---|---|
| 文档路由、架构锚点、授权分层、跨任务安全与运维红线、多会话协作与 A–G 验证门禁 | `AGENTS.md`（本文件） |
| 产品目标、评价口径、核心路径、体验原则与视觉组件规范 | [产品与界面设计](DESIGN.md) |
| 资金决定回路、模块归属、进程与鉴权边界、行情网关、runner 与数据迁移治理 | [系统架构](ARCHITECTURE.md) |
| 研究自主权、数据口径、情景估值、独立复核、接续议程、扫描与方法库 | [研究规范](docs/research.md) |
| 年度初筛、事件发现、开仓就绪、历史回测、判断契约、前瞻记分与稳定性 | [候选初筛与判断验证](docs/judgment-validation.md) |
| 排期观察、已交付里程碑、当前生产基线与跨版本回退步骤 | [实施计划](docs/implementation-plan.md) |
| 本地运行、Web/MCP 协议、宿主客户端、账户/政策命令、部署与 Hermes 调度 | [运行与运维手册](README.md) |

## 架构锚点与演进原则

- **核心不变量**：已冻结判断保持原貌；事实溯源至一手披露或行情表，派生计算经受控工具核验；在服务端投影层严格隔离认知上下文（资金决定与盲研隔离见[系统架构](ARCHITECTURE.md#资金决定回路)，知仓隔离见[研究规范](docs/research.md#知仓研究)）。
- **边界约束与脚手架管理**：用强类型 Schema、统一口径的程序锚点与可操作报错约束输入输出，不以提示词硬编码限制取证路径与推理步骤。提示词补丁、阶段划分与调用上限按可演进脚手架管理：针对特定失败样本增加的规则在模板旁用 `{# 样本: … #}` 留痕，模型升级后重跑样本确认稳定即移除。
- **根因导向**：研究或决策触及运行上限时，先核查调用轨迹与证据增量，优先修复空转、工具误拒或停止判据而非盲调上限。

## 授权

**常设授权（直接执行）**：
- 端到端主导设计、编码、文档、验证与仓库提交推送；可自主识别改进项，调整提示词、研究工具、机械核验、方法卡、`a_share_research/policy/v0/`（规则实现、`RULES.md`、`guide/`）以及 [`model_profile.json`](a_share_research/model_profile.json)（角色与运行上限）和 `DATA_DIR/models.json`；可委派子任务，提交前须核验其改动与测试结果。
- 使用 `uv add` / `uv remove` 管理开发与生产依赖并提交 `uv.lock`（新增生产依赖自审必要性与镜像影响，无需逐次审批）；运行真实付费行情与模型研究/评估任务（含单股验证、评估集与同材料稳定性对照）。
- 启停本机开发实例；常规运维 Web、MCP 与宿主客户端（含生产 `backup`/`integrity` 巡检）；同步宿主 Hermes 定时脚本、生成并按需安装宿主客户端配置包；调用只读 MCP 工具。
- 签发短期 `login_token` 执行发布后只读浏览器验收：`--storage-state` 建于 `0700` 会话临时目录、有效期 ≤15 分钟、严禁明文输出至 stdout、仅访只读页且禁触任何写表单路径，用毕或异常时登出并清理。
- 管理 `api_keys`（PAT 与 `web-owner-proxy`）：签发 PAT 须在 `umask 077` 下直接重定向至 `0600` 私有文件、严禁明文输出至 stdout；轮换/撤销在用 Hermes PAT 或停用 `web-owner-proxy` 前须先核对 `scheduled_runs` 去重与网页代理影响。
- 故障排查或维护时启停/重启生产容器：须先确认 `.git/ashare-deploy.lock` 空闲并核查容器运行态与最新 `deploy-*` 目录 `release-state.json`（确认非进行中发布；若异常中断留下部分存活容器且锁已释放，仅允许先 `docker compose stop` 收敛为全停服态再按 G 类回退），重启运行中 worker 前先核查活跃队列与后台任务以免中断在途工作，常规维护仅使用 `docker compose stop/start/restart`，严禁在 `deploy.py` 外执行 `docker compose up -d`。
- 例行发布与数据库迁移：在主工作区通过 [README 固定入口](README.md#部署政策激活与回退)执行（含表列重构、数据迁移、非需批项的 Compose/环境配置变更及政策身份自动激活；各类发版门禁见下方 A–G 表与 `## Git 协作`，政策与迁移/配置细则见 F/G 类）。

**需当次明确授权（获批后可由 Agent 执行）**：
- 切换公网域名或 Nginx 拓扑、新增生产常驻服务、操作已归档 `a-stock-tracker` 资产；
- 调用 MCP 账户写入工具（账本入账须凭核实凭证并遵循 `skill/a-share/SKILL.md`）或替换外部订阅；
- 发布时追加 `--allow-frozen-entry` 放行待入场冻结批次；
- 恢复生产备份或切换生产 `DATA_DIR`（可能回退备份后的新写入）；
- 清理非本任务数据、修改宿主全局系统服务、主动发送外部邮件或通知。

**仅限所有者本人操作**：
- 真实资金交易、调整线上投资政策风险参数（含 Web `/policy` 与 CLI 改参激活），以及所有者本人的网页登录与 OAuth 授权点击。

## 工程与数据规范

- **代码分层、凭据与错误处理**：模块依赖方向与静态导入边界遵循[能力与状态归属](ARCHITECTURE.md#能力与状态归属)及 `tests/test_layering.py`。凭据严禁入库或经 stdout、命令行参数或日志明文输出，仓库外私有凭据文件权限须为 `0600`（宿主 pi 存储除外）。不得静默吞错：后台以 `logging` 记录，并在 Web/MCP/worker 入口边界返回明确且脱敏的错误状态；出现问题直接前向修复或回退提交。
- **迁移与幂等**：禁止在跨版本回退时用新版代码对恢复副本执行 `migrate`；迁移只升不降，递增 schema 版本后旧镜像无法直开（细则与回退步骤见[数据层治理](ARCHITECTURE.md#数据层与迁移治理)与[当前部署](docs/implementation-plan.md#当前部署)）。写接口幂等与非幂等边界以 [`registry.py`](a_share_research/tools/registry.py) 及 [README 工具契约](README.md#工具契约账户对账与政策操作)为准（`request_id` 仅在同一未轮换/未 `strip-token` 凭据下复用）。

## 命令与测试

- **资源并发**：宿主为 2 vCPU / 11 GiB，耗时超 10 秒加 `nice -n 15`，超 5 分钟转后台；启动本地重计算或真实模型任务前先只读核查生产活跃队列（`deploy.py:idle` 口径，另须留意周日 `judgment_scoring` 与 worker 空闲后台任务 `consensus_backfill`/`event_discovery`/`capital_scoring`）及运行中重进程，与生产合并控制在 2 并发以内。
- **隔离运行与开发态**：所有非生产本地运行必须显式指定独立 `DATA_DIR`，严禁指向 `/home/lin/a-share-research-data`；非归档 `research` / `--replay` 运行同时须将 `EVAL_REPORT_DIR` 指向会话临时目录以免写入共享评估基线。开发 Web 启用 `DEV_LOGIN=1` 时**禁传生产 `--env-file .env`**，改用回环 `PUBLIC_BASE_URL` 与临时随机 `SESSION_SECRET`（按需单独传 `TUSHARE_TOKEN`，本地启动参数见 [README](README.md#项目目录与本地运行)）。
- **副本、pi 隔离与产物卫生**：禁止对运行中生产 `.db` 文件裸 `cp`——获取 `app.db` 副本须经 `backup create/restore` 或 SQLite 在线备份 API；本地涉行情验证优先 `--replay`，确需拉取实时行情或经 SQLite 只读在线备份复制生产 `tushare_cache.db` 时应避开盘中与[定时调度窗口](README.md#hermes-定时任务与同步)，且不专门验证 `report_rc` 的本地在线运行应设 `REPORT_RC_DAILY_BUDGET=0` 避免撞击生产上游限频。本地执行离线 `agent-runner check` 须使用 `0700` 私有 `PI_AGENT_DIR` 副本（按 `deploy.py` 复制 `auth.json` 与 `models-store.json` 并软链 `install`）；在线真实模型验证使用 `auth.json` OAuth 凭据（如 `openai-codex`）时**严禁克隆 `auth.json` 至丢弃式临时目录**（防刷新令牌轮换吊销生产凭据），应共用宿主带锁 `PI_AGENT_DIR` 或独立 API Key（仅静态 `*_API_KEY` 场景用空 `0700` `PI_AGENT_DIR` 软链 `install`）。临时副本放会话临时目录并及时清理；`~/.local/share/a-share-research-evaluations/` 下的 `deploy-*`、`policy-samples/`、`eval-reports/` 与归档评估基线须保留，仅清理本次新建临时副本。
- **靶向测试入口**：按受影响模块名检索 `tests/test_<模块>*.py`、`tests/core/`、`tests/policy_v0/` 及 `tests/test_layering.py`，运行 `nice -n 15 uv run pytest -x -q <路径>`；跨模块改动跑全量 `nice -n 15 uv run --no-sync --offline pytest -x -q tests/`；涉及 `agent-runner/` 或其协议时跑 `node --test 'agent-runner/tests/*.test.ts'`。勿原地修改 `tests/data/` 中的真实采集样本，构造异常或伪造变体须在副本或测试内复制后修改。

## Git 协作

- **并发隔离与安全**：保持 `origin/main` 恒可发布——需经 C/D/F/G 发版前门禁或多笔连续提交的改动优先在独立 `git worktree` 分支完成本地门禁验证后再合入推送（`deploy` 须在主工作区执行）；任何时候均禁止强推或改写已推送历史，共用工作树时同时禁止 `git stash`、`git checkout --`、`git reset --hard` 与 `git clean`。
- **提交与委派核查**：提交前用 `git status --short` 核对改动归属，确保本次提交路径（独立工作树时含暂存区）无他人文件；共用工作树已跟踪文件用 `git commit --only <自身路径>`，含新增文件先 `git add -N <新文件>` 再 `git commit --only <全部自身路径>`（若提交失败须立即仅对自身新增路径执行 `git reset -- <自身新文件>` 清理残留索引），遇他人文件冲突中止并报告。委派子任务改动须同时用 `git status --short -uall` 与 `git diff --name-status <委派前基线提交>` 核查（覆盖未跟踪新文件）。提交格式为 `type(scope): 英文摘要`（`feat`/`fix`/`refactor`/`perf`/`docs`/`test`/`chore`）。
- **发版区间门禁**：发布前以线上容器当前 `GIT_COMMIT` 为基线核对 `git log <生产提交>..HEAD` 并确认 `git status --short -- skill` 干净，确保区间内**每一笔**提交均满足对应 A–G 门禁且无其他会话未完结变更；`git archive`、镜像构建与 `deploy` 全程固定同一 `HEAD == origin/main` 完整提交号（若构建期间 `origin/main` 前进须重新核对并重建，避免正向发版因 `revision != head` 跳过模型预检）。

## 验证与交付

新特性在交付摘要（或[实施计划](docs/implementation-plan.md)）中指明对应的[产品目标环节](DESIGN.md#产品目标与成功标准)与[记分项](docs/judgment-validation.md)（维护修复免映射，按改动类型验收）；交付时基于当前代码与真实样本简明列出改动范围、已执行验证与待观察项。确定性逻辑用真实采集样本及基于其构造、在测试名或注释中显式标注的最小异常/伪造变体验证（放宽校验时同步验证合法输入通过且伪造变体被拒）。同提交已通过的检查直接沿用；跨会话延后补跑或受外部真实事件触发的观察项记入[实施计划待观察项](docs/implementation-plan.md#待真实事件的观察)。

| 类型 | 改动范围 | 验证与发布门禁 |
|---|---|---|
| A 展示与文档 | 页面、样式、文案、项目文档、测试 | 确定性测试；纯项目文档（不含 `a_share_research/policy/v0/{RULES.md,guide/**}`、`method-cards/`、`skill/` 等运行时 Markdown）或纯测试改动免发版；页面、样式与页面文案改动经 `deploy` 发布后，用桌面与手机视口完成只读主路径验收（涉及写入交互须先在隔离开发实例验证） |
| B 基础设施 | 队列、缓存、采集、解析、事件发现、部署、宿主/客户端脚本与 `skill/` | 确定性测试 + 受影响真实路径 1 次；涉及容器内代码或 `skill/` 资产经 `deploy` 发布（纯 `ops/` 或 `scripts/` 不入镜像、免 `deploy`）；采集或解析改动若影响模型可见输入或证据提取口径，同步按 D 类递增 `JUDGMENT_CONTRACT` 并履行对应要求；改动 `ops/hermes/` 须先提交再按 [README](README.md#hermes-定时任务与同步) 安装（涉及服务端须先提交推送并完成 `deploy`）；改动 `ops/clients/`、`scripts/ashare.py` 或 `skill/` 须先提交（`skill/` 先推送完成 `deploy`）再核对 `ops/clients/prepare.py` 产物，产物有变更时按 [README](README.md#webmcp-接入与宿主客户端) 避开定时窗口并原子替换同步宿主安装目录 |
| C 可用性修复 | 研究失败、工具误拒合理表达、事实核对缺陷 | 确定性测试 + 隔离副本失败案例重跑（`--replay` 或真实模型运行）+ 1 个正常案例；触及[判断契约](docs/judgment-validation.md#判断契约与优势假设)口径或判断输入时，同步按 D 类递增 `JUDGMENT_CONTRACT` 并履行对应评估集与同材料稳定性对照要求；验证通过后经 `deploy` 发布 |
| D 研究质量与契约 | 提示词、估值/立场规则、研究工具语义、方法卡、`agent-runner` 编排、初筛与记分 | 确定性测试 + 隔离副本受影响案例与 1 个正常案例，递增 [`JUDGMENT_CONTRACT`](a_share_research/contract.py) 后经 `deploy` 发布；影响共享模板/工具/估值/立场的契约改动在一周内补跑[评估集](docs/research.md#方法库与评估集)并做同材料[稳定性](docs/judgment-validation.md#同材料稳定性测量)对照（发版后补跑须登记至[实施计划待观察项](docs/implementation-plan.md#待真实事件的观察)，降漂移改动发版前做同材料对照）；纯 `capital_decide`、初筛或记分改动免增 `JUDGMENT_CONTRACT`：`capital_decide` 改以确定性测试 + 隔离副本真实回放验收后经 `deploy` 发布，初筛与记分须满足历史回测依据、核查 `ENTRY_PATHS` 冻结批次影响并保持已冻结历史记分零漂移后经 `deploy` 发布 |
| E 模型切换 | `DATA_DIR/models.json` 热覆写或默认档 `model_profile.json` | 热覆写写入生产 `DATA_DIR/models.json` **前**须先用 `uv run python -m a_share_research.model_profile --file <候选文件>` 校验，再在当前线上 worker 镜像（或同构本地隔离环境）下以合并后的生效 profile 与私有 `PI_AGENT_DIR` 执行 `agent-runner check`（或隔离副本单股真实模型验证），确认无在途 `running` 研究任务并私有备份原 `models.json` 后，在 `DATA_DIR` 同目录写临时文件（容器 UID:GID `1000:1000` 可读）经 `os.replace` 原子替换（免发版）；改默认档须跑 `tests/test_model_profile.py`、在不含 `models.json` 的空 `/data` 下验证裸默认档 `agent-runner check` 并经 `deploy` 发版（注意 `DATA_DIR/models.json` 存在时会遮蔽默认档对应角色，预检规则见 [README](README.md#部署政策激活与回退)）；上线后按 `profile_sha256` 分组执行[判断记分与稳定性](docs/judgment-validation.md#判断记分与稳定性)观察 |
| F 政策与账户 | `a_share_research/policy/`（规则实现、`RULES.md`、`guide/`）、`a_share_research/account/` 及鉴权/OAuth/MCP 权限边界 | 确定性测试（鉴权/权限边界改动须含隔离负例验证）；改动 `a_share_research/policy/` 须实跑 `tests/test_policy_samples.py` 并核实非 `skipped`；改动其下 `.py` 投资规则语义须同步更新 `RULES.md`（或升政策版本）以变更 `policy:IDENTITY`；经 `deploy` 发布（预览差异与自动激活见 [README](README.md#部署政策激活与回退)） |
| G 迁移与配置 | 数据库迁移、`compose.yaml`、`.env`、`Dockerfile`、`pyproject.toml`/`uv.lock` | 数据库迁移须在生产副本预演 `db migrate` 与 `integrity.py` 巡检；跨 schema 变更须事前核对备份恢复步骤，需超自动轮替窗口（见 [README](README.md#部署政策激活与回退)）长期留存时将备份另存 `DATA_DIR` 外、旧镜像打入独立仓库名或 `docker save` 归档；配置变更先留存 `.env` `0600` 备份并保留 `web` 健康检查端口映射，经 `deploy --allow-config` 发布（依赖/镜像变更经构建与 `deploy` 验收）；在线发版若停服后、迁移前失败会自动重启原容器；若迁移、启动或验收任一步失败则保持停服且 `a-share-research-web:latest` 已指向新镜像——须核查 `release-state.json` 与 `PRAGMA user_version`：schema 未递增时在全停服状态下通过固定入口重发上一生产提交（若因 `compose.yaml` 变更失败，须先向 `origin/main` 推送 `git revert` 并加 `--allow-config`），schema 已递增时须获批恢复升级前备份并按[当前部署](docs/implementation-plan.md#当前部署)回退 |
