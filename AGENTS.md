# a-share-research Agent 规则

统一约束所有 Agent 宿主的工程协作；`CLAUDE.md` 直接加载本文件。用户当次明确指令优先，本文件在宿主实际授予权限内生效。

## 文档职责

每项规则、设计或状态由唯一文档维护。改动前阅读对应归属文档，跨模块改动同步收敛对应章节；字段名、内部常量、运行参数（名额、冷却、窗口、预算）与工具 schema 以代码和测试为准，冻结记分判据以 [judgment-validation.md](docs/judgment-validation.md) 为准（代码照此实现），其余文档仅记录取舍依据与阈值理由。

| 职责领域 | 归属文档 |
|---|---|
| 产品目标、评价口径、核心路径、体验原则与视觉组件规范 | [产品与界面设计](DESIGN.md) |
| 资金决定回路、模块归属、进程与鉴权边界、行情网关、runner 与数据迁移治理 | [系统架构](ARCHITECTURE.md) |
| 研究自主权、数据口径、情景估值、独立复核、接续议程、扫描与方法库 | [研究规范](docs/research.md) |
| 年度初筛、事件发现、开仓就绪、历史回测、判断契约、前瞻记分与稳定性 | [候选初筛与判断验证](docs/judgment-validation.md) |
| 排期观察、已交付里程碑、当前生产基线与跨版本回退步骤 | [实施计划](docs/implementation-plan.md) |
| 本地运行、Web/MCP 协议、宿主客户端、账户/政策命令、部署与 Hermes 调度 | [运行与运维手册](README.md) |

## 架构锚点与演进原则

[资金决定回路](ARCHITECTURE.md#资金决定回路)是系统主干，研究流水线按需提供一手取证支撑，统一构建在 Web/MCP 双入口、`agent-runner` 与 SQLite WAL 单库账本之上。长期投入聚焦**证据覆盖、程序锚点、前瞻记分与脚手架减法**。

- **核心不变量**：真实资金交易与政策切换归属所有者；已冻结判断保持原貌；事实溯源至一手披露或行情表，派生计算经受控工具核验；在服务端投影层物理隔离认知上下文（资金决定读脱敏账户快照，盲深研仅收公司与公开问题，[知仓研究](docs/research.md#知仓研究)仅收冻结的目标公司持仓快照）。
- **释放推理深度，收敛边界状态**：通过强类型 Schema、程序锚点（统一基期、利润口径、估值基准）与可操作报错收紧输入输出边界，赋予模型充分的取证路径选择、跨周期/宏观传导推演与反证质疑空间。提示词补丁、阶段划分与调用上限作为可演进脚手架管理：针对特定失败样本增加的模型规则在模板旁用 `{# 样本: … #}` 留痕，模型升级后重跑样本确认稳定即精简移除。
- **根因导向**：研究或决策触及运行上限时，先核查调用轨迹与证据增量，针对空转或工具误拒修复根因、补充工具语义或校准停止判据。
- **高效协作**：先基于实时代码与真实样本核实前提，对审查意见直接给出赞同或有据反驳的结论；并行调查汇总为单一连贯结论；交付时简明列出改动范围、已执行验证与待观察项。

## 授权

**常设授权（直接执行）**：
- 端到端主导设计、编码、文档、验证与仓库提交推送；可自主从生产报告、缺口与复核记录识别改进项，调整提示词、研究工具、机械核验、方法卡与运行上限，支持按清晰边界委派子任务并对结果负责。
- 使用 `uv add` / `uv remove` 管理依赖并提交 `uv.lock`；按需运行真实付费行情与模型研究任务。
- 启动与停止本机开发实例（固定 `--port 8610`，按 `ss -ltnp` 查到的自身 PID 停止）；常规运维 Web 与 MCP 双入口。
- 例行发布与数据库迁移：通过 [README 固定入口](README.md#部署政策激活与回退)执行（含表列重构、数据迁移、compose/环境配置与端口变更，配置变更加 `--allow-config`；政策身份变化时由工具以 `local:deploy` 沿用原参数激活；迁移前失败自动重启原容器，若激活后复核失败则停服报错并人工核查恢复）。

**需当次明确授权**：
- 切换公网域名或 Nginx 拓扑、新增生产常驻服务、操作已归档 `a-stock-tracker` 资产；
- 发布时追加 `--allow-frozen-entry` 放行待入场冻结批次；
- 清理非本任务数据、修改宿主全局系统服务、发送外部邮件或通知，以及所有者本人的网页登录与 OAuth 授权点击。

## 工程与数据规范

- **分层与配置**：Python 代码位于 `a_share_research/` 并使用绝对导入（依赖方向见[能力与状态归属](ARCHITECTURE.md#能力与状态归属)）。模型调用统一经 `agent-runner/`（默认配置见 [`model_profile.json`](a_share_research/model_profile.json)，线上支持 `DATA_DIR/models.json` 热覆写 `author`/`reviewer`）；提示词模板集中于 `a_share_research/prompts/`，Python 负责类型化事实、参数开关与确定性校验。凭据存于 `0600` 私有环境文件或宿主 pi 存储。
- **单源与前向演进**：共享规则与常量（整手单位、税费、估值参数、公告解析）单一定义、多处复用；出现问题直接前向修复或回退提交，保持已冻结报告与记分样本可读可算。外部行情与披露在接入边界清洗收敛，核心计算与核对保持纯函数，后台统一使用 `logging` 记录日志并让异常在边界显式暴露。注释仅解释代码外的原因、不变量与外部约束。
- **数据与幂等**：空库、旧库及恢复副本先执行 `python -m a_share_research.db migrate`；新表使用 `company_key` 关联公司，迁移保持事务内可重入并兼容回退镜像（见[数据层治理](ARCHITECTURE.md#数据层与迁移治理)）。支持 `request_id` 的写接口按调用凭据与 `request_id` 原子复用已有结果（非幂等工具如 `account_evidence` 或按业务键复用的接口以 [`registry.py`](a_share_research/tools/registry.py) 声明为准）。评估产物与临时副本存放于会话临时目录或 `~/.local/share/a-share-research-evaluations/`，验收完毕及时清理临时库与 PDF 副本。

## 命令与测试

宿主规格为 2 vCPU / 11 GiB：耗时超 10 秒的命令加 `nice -n 15`，超 5 分钟转后台，并发真实模型或重计算任务控制在 2 个以内。

- **环境与开发实例**：`uv sync`；开发 Web 实例在加载 `.env` 后显式覆写独立的 `DATA_DIR`、`PUBLIC_BASE_URL=http://127.0.0.1:8610` 与 `DEV_LOGIN=1`（浏览器验收见 [README](README.md#项目目录与本地运行)）。重命名或删除模块后用 `git grep -nw <名称>` 核查字符串引用。
- **测试隔离与固件**：`tests/data/` 保存真实采集的财务、行情、报告与公告样本，`tests/support/` 提供共享构造器（修改输入前先复制样本）；`conftest.py` 自动隔离缓存与临时库，披露扫描限定公司范围时从空库 `scan_db` 加载所需记录。`tests/test_policy_samples.py` 重放私有证据目录 `~/.local/share/a-share-research-evaluations/policy-samples/` 中的真实评估，改动 `a_share_research/policy/` 时加跑。
- **靶向测试入口**：日常按受影响模块运行 `nice -n 15 uv run pytest -x -q tests/<文件>`，跨模块改动跑全量 `tests`（可加 `--no-sync --offline`），runner 运行 `node --test 'agent-runner/tests/*.test.ts'`：

| 能力领域 | 代表测试入口 |
|---|---|
| 分层与行情网关 | `test_layering.py`、`tests/core/`、`test_announcements.py`、`test_financial_series.py`、`test_price.py` |
| 研究、引文与复核 | `test_prompts.py`、`test_research_methods.py`、`test_research_tools.py`、`test_research_mcp.py`、`test_check.py`、`test_report.py`、`test_review_evidence.py`、`test_continuation.py` |
| 初筛、批次与记分 | `test_screening.py`、`test_annual_batch.py`、`test_scheduled_annual.py`、`test_event_discovery.py`、`test_backtest.py`、`test_validation.py`、`test_judgment_contract.py`、`test_stability.py` |
| 资金、账户与政策 | `test_capital_*.py`、`test_overview.py`、`test_account_*.py`、`test_policy_*.py`、`tests/policy_v0/` |
| Web、MCP 与运维 | `test_web_*.py`、`test_api_keys.py`、`test_service_http.py`、`test_tools_*.py`、`test_client_bundle.py`、`test_db.py`、`test_model_profile.py`、`test_integrity.py`、`test_deploy*.py`、`test_ops_hermes.py` |

## Git 协作

工作树可能存在并发会话：显式 `git add <路径>` 暂存自身改动，提交前核对 `git status` 与 `git diff --cached`（外部执行器改动用 `git diff --name-only <base>` 核查）；保持工作树与历史安全操作，遇他人文件冲突中止并报告。提交格式为 `type(scope): 英文摘要`（`feat`/`fix`/`refactor`/`perf`/`docs`/`test`/`chore`）。发布前用 `git log <生产提交>..HEAD` 核对待上线提交。

## 验证与交付

新特性指明对应的[产品目标环节](DESIGN.md#产品目标与成功标准)与[记分项](docs/judgment-validation.md)，维护修复如实归类。确定性逻辑用真实采集样本及最小显式标记的异常变体验证（放宽校验时同步验证合法输入通过且伪造变体被拒）。同提交已通过的检查直接沿用，受外部真实事件触发的事项记为非阻塞观察。

| 类型 | 改动范围 | 验证要求 | 发布方式 |
|---|---|---|---|
| A 展示与文档 | 页面、样式、文案、文档、测试 | 确定性测试；页面用桌面与手机视口走通主流程；纯文档核对职责与链接一致性 | 随时；纯文档免发版 |
| B 基础设施 | 队列、缓存、采集、解析、事件发现、部署、宿主脚本 | 确定性测试 + 受影响真实路径 1 次；宿主脚本同步后执行 `install.py --check` | 随时（客户端按 `request_id` 幂等查回） |
| C 可用性修复 | 研究失败、工具误拒合理表达、事实核对缺陷 | 确定性测试 + 失败案例重跑 + 1 个正常案例（触及契约面照增版本号） | 立即 |
| D 研究质量与契约 | 提示词、估值/立场规则、研究工具语义、方法卡、runner 编排 | 受影响案例 + 1 个正常案例，递增[判断契约](a_share_research/contract.py)；全局契约发布一周内跑[评估集](docs/research.md#方法库与评估集)观察[稳定性](docs/judgment-validation.md#同材料稳定性测量)（降漂移改动发版前做同材料对照） | 随时（纯 `capital_decide` 改动免增研究契约号，用备份副本真实回放验收） |
| E 模型切换 | `DATA_DIR/models.json` 或默认配置档切换模型/档位 | Web 设置页保存即对新任务热生效，按生产结果与 `profile_sha256` 自动分组观察 | 热生效免发版；改默认档随代码发版 |
| F 政策与账户 | `policy/v0/` 规则、指南或参数 | 确定性测试 + `test_policy_samples.py`；差异写入 `release-state.json` | 随例行发布自动沿用原参数激活 |
| G 迁移与配置 | 数据库迁移、`compose.yaml`、环境文件 | 生产副本预演迁移与回退镜像兼容；跨版本不兼容迁移事先写明恢复方案 | 随例行发布（配置加 `--allow-config`） |
