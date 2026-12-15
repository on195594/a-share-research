# a-share-research

本系统帮助单一所有者决定收盘后资金去向，分别检验[账户表现与建议增值](DESIGN.md#产品目标与成功标准)。所有者通过 Web 提交研究问题、核对原文证据、查看资金决定，凭券商原件对账；外部 Agent、CLI 与 Hermes（本机定时与消息投递宿主）经 Streamable HTTP MCP 访问同一服务。真实交易与投资政策切换仅由所有者执行。

- 使用与复盘：[收盘后决策](DESIGN.md#收盘后决策) · [研究规范](docs/research.md) · [初筛与判断验证](docs/judgment-validation.md) · [资金记分口径](docs/judgment-validation.md#资金建议记分与成交匹配)
- 开发与审查：[Agent 规则](AGENTS.md) · [系统架构与判断归属](ARCHITECTURE.md#投资决策的判断归属) · [实施计划与交付状态](docs/implementation-plan.md#交付状态)。计划不是运行手册，线上版本按[发布回执和容器提交](#故障恢复与跨版本回退)核实。

## 项目目录与本地运行

目录与边界见[架构](ARCHITECTURE.md#能力与状态归属)。

准备 Python ≥3.13、`uv`、Node.js 24、本机 `pi`（模型运行时与凭据目录默认 `~/.pi/agent`）、`pdftotext` 与 `poppler-data`，执行 `uv sync`；部署连接与凭据示例（`PUBLIC_BASE_URL`、`SESSION_SECRET`、GitHub OAuth、`TUSHARE_TOKEN`、`PI_*`）见 [`.env.example`](.env.example)。非生产进程一律显式使用独立 `DATA_DIR`；开发 Web **禁止加载生产 `--env-file .env`**。在独立 shell 启动回环实例（另开进程时沿用同一组开发环境变量；行情令牌 `TUSHARE_TOKEN` 按需单独注入）：

```bash
umask 077
work=$(mktemp -d)
export DATA_DIR="$work/data" EVAL_REPORT_DIR="$work/eval" REPORT_RC_DAILY_BUDGET=0
export PUBLIC_BASE_URL=http://127.0.0.1:8610 DEV_LOGIN=1
export SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uv run python -m a_share_research.db migrate
uv run uvicorn a_share_research.web:app --host 127.0.0.1 --port 8610
```

- **单股运行与行情窗口**：按需运行 `uv run python -m a_share_research.worker --lane slow`（或 `fast`）、`uv run python -m a_share_research.research 600519 --question '最新财报改变了什么？'`；无参数运行固定评估集（宿主机 CLI 默认加载仓内 `method-cards/`，可用 `METHOD_CARDS_DIR` 覆写）。非归档单股与回放的 `EVAL_REPORT_DIR` 须留在会话目录。优先 `--replay`；实时行情或以 SQLite 只读在线备份复制行情缓存时避开盘中与[定时窗口](#hermes-定时任务与同步)，不专测 `report_rc`（TuShare 卖方盈利预测接口）的在线验证设 `REPORT_RC_DAILY_BUDGET=0`。`TUSHARE_CACHE=0` 仅关闭响应缓存，不关闭日预算与冷却。不得裸 `cp` 运行中的生产数据库。

### 模型隔离、热覆写与回归测试

- **离线 pi 预检**：发布/热覆写入口自动隔离。手工检查同一份合并配置时，用私有副本，不在宿主状态目录直接跑：
  ```bash
  (
    set -e
    umask 077
    source_pi=${PI_AGENT_DIR:-$HOME/.pi/agent}
    agent=$(mktemp -d)
    trap 'rm -rf -- "$agent"' EXIT
    for name in auth.json models-store.json; do
      if test -f "$source_pi/$name"; then install -m 600 "$source_pi/$name" "$agent/$name"; fi
    done
    ln -s "$source_pi/install" "$agent/install"
    uv run python -c 'import sys; from a_share_research.model_profile import load_active; sys.stdout.buffer.write(load_active().raw)' > "$agent/profile.json"
    PI_AGENT_DIR="$agent" PI_OFFLINE=1 node agent-runner/main.ts check --profile "$agent/profile.json"
  )
  ```
- **在线模型验证**：OAuth（如 `openai-codex`）必须直接使用宿主 `PI_AGENT_DIR`（由 `pi` 运行时自动持文件锁），**禁止克隆 `auth.json` 至丢弃式目录**（单次有效的 refresh token 在临时目录刷新并被清理后会令宿主原凭据失效）；使用独立静态 `*_API_KEY` 时可用空 `0700` 临时目录，仅软链宿主 `install`。不混用两种配方，验证后仅清理本次副本。
- **模型热覆写**：运维先将候选 JSON 私下放到 worker 可读位置（非生效路径），执行 `docker compose exec -T worker python -m a_share_research.runner_process --apply /data/candidate.json`（同构隔离环境用同一模块入口；仅预览时用 `python -m a_share_research.model_profile --file /data/candidate.json`）。程序合并[默认档](a_share_research/model_profile.json)、执行离线 `pi` 预检、在数据库写锁内拒绝在途研究与资金决定任务，以 `0600` 备份原文件至同目录 `models-backup-*.json`，再原子替换 `models.json`（若候选与默认档一致则移除覆写文件恢复默认），下次任务生效；回切旧配置用备份走同一入口。所有者亦可在 Web `/connections`（导航“设置”）修改角色，Web 与 CLI 共用同一在途任务写锁、`0600` 备份与原子替换，但 Web 容器未挂载宿主 `pi`，不做离线凭据预检。
- **本地检查**：先 `uv sync --frozen`。GNU Make 串行执行；首次用 uvx 获取固定版本开发工具。可选 `uvx pre-commit@4.7.0 run --all-files`，要启用提交钩子再执行同版本的 install（只跑 Ruff，不替代专项验收）。
- `make check` 阻断应用 Ruff 规则、ty、Import Linter 和分层测试的失败。ty 检查整个包，`pyproject.toml` 的 `[tool.ty.src] exclude` 列出尚有诊断的模块，只减不增：修好一个删一条。`make audit` 只统计扩展规则债务，不要求清零。
- `make test TESTS=tests/test_service_delivery.py` 定向回归，省略 TESTS 跑全量。测试自动创建并清理独立数据和报告目录；`make research` 跑研究协议与 Node，`make policy` 跑政策回归及真实样本（可设 `POLICY_SAMPLES`，缺失时失败）。先按 [Agent 规则](AGENTS.md)核查资源。
- 中高风险用 `make check test`，按需在同一命令追加 `research`、`policy`。全量 pytest 已含分层与专项 Python 测试，只运行一次；Node 和政策样本要求仍生效。指定 `TESTS` 定向运行时不替代其他目标的检查。

## Web、MCP 接入与宿主客户端

### 服务端点、凭据与客户端包

`web` 在 `/mcp` 提供 Streamable HTTP MCP（资源地址 `PUBLIC_BASE_URL` + `/mcp`，Host/Origin 失配返回 421；`/health` 查存活，`/ready` 只读校验 schema 版本、WAL 与凭据状态，未就绪返回 503；每次调用写脱敏 `mcp_call` 日志）。网页 `/connections`（导航“设置”）用于复制地址、管理 OAuth 2.1 客户端授权、下载 Skill、切换暗色主题/设备记忆及设置模型角色；本机也可为各宿主签发独立 PAT 或管理网页进程内审计主体 `web-owner-proxy`：

```bash
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys create CLIENT --output-file /absolute/private/client.pat
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys list
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys revoke 授权编号
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys web-proxy enable   # 支持 enable / disable / strip-token
```

- **角色与轮换前置核查**：外部 MCP PAT 一律使用默认 `--role assistant`。`owner` 访问 `/mcp` 返回 401。未撤销的旧 `research` 凭据会阻止 Web 和 worker 冷启动，此时 Web 无探针响应；已运行的 Web 若在库中发现这类凭据，`/ready` 返回 503。用 `revoke` 撤销旧凭据。`create` 以 `0600` 独占新建凭据文件，不向终端输出明文 bearer；`strip-token` 仅清空外部 bearer 哈希而保留进程内 `key_id` 审计记录。轮换/撤销在用 Hermes PAT 或停用网页代理前，核对 `scheduled_runs` 去重和代理影响。在途请求结果未明时，沿用原身份与 `request_id` 查回执。

生成各宿主（Claude Code、Codex、Hermes、AGY、pi 1.9.1）的隔离配置包（生成前须提交 `ops/clients`、`scripts/ashare.py`、`skill` 改动，`--output` 父目录须已存在且目标目录尚不存在）：

```bash
python3 ops/clients/prepare.py --output /absolute/private/client-bundle --home /home/lin --mcp-url https://stock.keyi.win/mcp
```

按生成的 `manifest.json` 与已安装产物核对哈希，存在差异时备份原配置、避开定时窗口并以同目录临时文件原子替换：将 `bin/ashare`（`0700`）装入 `~/.local/bin/ashare`，将 `skill/a-share/SKILL.md` 与对应 `configs/*` 合入各宿主配置并配置 `ASHARE_{HOST}_ASSISTANT_TOKEN`（AGY 通过插件变量而非进程环境变量注入；pi 同机已装 Codex `~/.agents/skills/a-share/` 时自动复用发现，配置启用后执行 `/reload`），调用 `research_card` 完成验权。

### CLI 与退出码

`ashare tools` 列契约；`ashare call research_card --json '{"code":"600519"}'` 验权。默认配置 ~/.config/ashare/client.json（0600），Hermes 用 hermes-assistant.json，cron 可配 connect 指向 http://127.0.0.1:8621。大文件用 `--json - < upload.json`（≤28 MiB）。
- 0：成功，读 result.data（account_research_coverage 读 result.rows），定时确认见[调度](#hermes-定时任务与同步)。
- 21：满槽、限流或未受理，预算内按原时段或 run_id 重试。22：超时、断连或 502，按原身份与原键查回执。
- 20：政策已切换且未落库，交互重读 policy_current，定时失败。23：回执超 64 MiB。1：检查凭据与参数。

## 工具契约、账户对账与政策操作

以[工具注册表](a_share_research/tools/registry.py)和 tools/list 为准；运行时还可返回政策切换、并发和服务错误。公司总览未绑账本也能读研究，缺口见 account_gaps。研究请求默认盲研，holdings_context=true 才知仓。
- 带 request_id 的写入仅在同一未轮换、未 strip-token 的凭据下复用。无此参数时按业务键：研究重试按 run_id，订阅按 codes 覆盖；资金决定按范围和收盘日，完成后仅在冻结批次之后有新增或冲销流水时追加账本版本，同秒入账也可识别。仅版本变更、重复提交不重算；旧快照沿用时间边界，不倒填。上传原件按哈希复用文件但新增记录。
- 资金决定：收盘对照基准走势与 A 股涨跌分布、成交额，缺值标未知，不以早一日代替；补证仅限展示的盲研卡缺口，同覆盖期已有通过的资金补证不再重复。临近未就绪不等于可买，符合[自动二检条件](docs/judgment-validation.md#同期盲研与开仓就绪)的候选共享发现名额，旧覆盖期多卡仍须逐股确认。
- 唯一账本：account_evidence 上传 ≤20 MiB 原件，account_state 核对版本、股数和现金。凭完整证据用 account_submit 提交预期版本、流水和期末快照，更正作废后重提。确认 posted，结果未明查 account_receipt，仅有截图用 account_observe。
- 普通股新仓用 account_cycle_analysis_initialize 绑定周期框架与止损基线，515800 豁免。后续修订见[政策规则](a_share_research/policy/RULES.md)。
- 复盘分开查：`capital_recommendation` 看建议与裁决，`capital_scores` 看模拟增值和账本匹配，`account_nav` 看实际扣费净值（修正 Dietz，对照 H00906.CSI 全收益）。`account_research_coverage` 区分成交明确采用的报告和当时可查的报告。

### 政策登记、监控与测算

Web `/policy` 支持查看生效政策并按 CAS 微调风险参数即时启用（主体 `web:owner`）；在实例主机上将 `DATA_DIR` 指向已迁移的目标实例后，可通过 CLI 登记和激活（主体 `local:deploy`）。`--parameters` 指向的 JSON 文件须归当前用户所有、可读，且组与其他用户均无权限（如 `0600` 或 `0400`）。从 `register` 输出的 JSON 对象取 `.identity` 字符串作为 `activate` 的第一个参数；激活前先核对 `current` 输出的 `activation.id`（仅首次激活、`activation` 为 `null` 时传 `0`）：

```bash
umask 077
export DATA_DIR=/path/to/migrated-data   # 目标已迁移实例目录；effective-parameters.json 须为当前用户 0600 权限
uv run python -m a_share_research.policy.registry register --parameters /private/effective-parameters.json
uv run python -m a_share_research.policy.registry current &&
  read -r -p '核对后输入 activation.id（首次为 0）：' expected_id &&
  uv run python -m a_share_research.policy.registry activate policy:IDENTITY --expected-id "$expected_id" --request-id unique-id --reason '切换依据'
```

MCP 侧先调 `policy_current` 读取当前 `activation.id`，作为后续请求的 `expected_activation_id`（指南用 `policy_guide` 读取，历史评估查 `policy_evaluation`），再以新 `request_id` 调用 `policy_monitor` 或 `policy_holdings_check` 隔离采集评估；`policy_position_size` 与 `policy_portfolio_scenario` 基于指定 `monitor_evaluation_id` 试算定仓与静态卖出情景。

## 重放、备份、初筛与记分命令

`integrity` 只读巡检会校验报告正文结构。字段异常按报告编号和字段定位，不回写历史报告。

```bash
# 本地示例沿用独立 DATA_DIR/EVAL_REPORT_DIR；先准备隔离材料副本。
# 材料重放、调用报表、只读巡检与同版本备份恢复
uv run python -m a_share_research.research --replay 1
uv run python -m a_share_research.research_mcp --replay 1   # 供 runner / MCP 客户端经 stdio 管道连接，终端直跑会等待 JSON-RPC 输入
DATA_DIR=/path/to/data uv run python -m a_share_research.eval_report RUN_ID   # 单次运行逐步骤；网页 /usage 看月度汇总
docker exec a-share-research-worker python -m a_share_research.integrity
uv run python -m a_share_research.backup create /absolute/data/app.db /absolute/private/new-backup
uv run python -m a_share_research.backup verify /absolute/private/new-backup
uv run python -m a_share_research.backup restore /absolute/private/new-backup /absolute/private/new-recovery
# 仅限同 schema 版本恢复切回 WAL；跨版本回退严禁跑新版 migrate，须按下节用目标旧镜像容器执行
uv run python -m a_share_research.db migrate --database /absolute/private/new-recovery/app.db

# 独立目录在线初筛、历史回测、前瞻判断记分（--forecasts/--stances/--hypotheses/--agenda/--frozen）、稳定性与区间诊断
# 借 --env-file .env 读取 TUSHARE_TOKEN 时须显式覆盖独立 DATA_DIR，按“单股运行与行情窗口”避开盘中及 Hermes 定时窗口，非专测设 REPORT_RC_DAILY_BUDGET=0
score_dir=$(mktemp -d)
DATA_DIR="$score_dir" REPORT_RC_DAILY_BUDGET=0 uv run --env-file .env python -m a_share_research.screening
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.backtest --out DIR --start 201601 --end 202510
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.validation --database /path/to/app.db --forecasts --frozen --html review.html --json review.json
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.validation --database /path/to/app.db --stances
# 资金建议里未选的近价候选，非实际成交；按公司/月/阻碍组合去重，逐条结果放私有目录
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.validation --database /path/to/app.db --opportunities --json "$score_dir/opportunities.json"
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.judgment_scoring --database /path/to/app.db --hypotheses
uv run python scripts/stability.py --db /path/to/app.db
docker exec a-share-research-worker python -m a_share_research.consensus_backfill
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.zones --database /path/to/app.db
```

## 部署、政策校验与回退

生产拓扑见[架构](ARCHITECTURE.md)，Nginx 转发 https://stock.keyi.win（/mcp 与 /account/evidence 上限 28m）。主工作区用干净生产 shell，不继承开发环境。先 `make release-check BASE=<线上完整提交>` 查看区间和 ENTRY_PATHS；它不查在线状态或授权，不发布。逐笔验收后才运行下列固定入口。发布器另查构建路径、政策、账本作用域与三服务配置哈希；确认配置变更再加 --allow-config。

```bash
set -e -o pipefail
git fetch origin main
revision=$(git rev-parse HEAD)
test "$revision" = "$(git rev-parse origin/main)"
release_code=$(git rev-parse --short "$revision")
git archive "$revision" | docker build --build-arg GIT_COMMIT="$revision" -t "a-share-research-web:$release_code" -
git fetch origin main
test "$revision" = "$(git rev-parse HEAD)" && test "$revision" = "$(git rev-parse origin/main)" || exit 1
uv run python -m a_share_research.deploy "$release_code" \
  "$HOME/.local/share/a-share-research-evaluations/deploy-$release_code-$(date +%Y%m%d-%H%M%S)"
```

发布工具先检查空闲状态。配置或影响冻结批次入场计价的 `ENTRY_PATHS`（含 `screening*.py`、`batches.py`、`market.py`、`db.py` 和 `core/`）变化时，待入场冻结批次会拦截发布。若三容器在线、各自镜像已是目标镜像且配置未变，直接验收。需要切换或恢复时先校验 Web 配置；目标为 `HEAD` 时执行 `agent-runner check`（含配置变化或离线恢复），历史镜像回退跳过模型预检。

切换时先排空停服并复查，备份 SQLite 与原件至生产 `DATA_DIR/backup-pre-<code>-<timestamp>.db` 与 `.bundle`；镜像变化时给旧镜像打 `rollback-<code>` 标签。用目标镜像执行 `db migrate`、启动三容器，验收 8620/8621 的 `/ready`、双槽与生效政策状态（发版不改写 `policy_activations`，风险参数变更经 `/policy` 或 `policy.registry` 显式激活）。轮替保留最近 3 份备份与两级回退镜像。若构建期间主线前进，重新核对区间并构建，不得用回退开关绕过预检。

### v31 至 v32 离线切库

已完成，脚本见 `ab4e4e8:scripts/cutover_v32.py`。v32 发布前检查和备份工具都拒绝 v31，不能直接用新版 --rollback 恢复旧库。三容器全停时 --recover-offline 仅恢复同提交，--rollback 仅历史提交，--after-cutover 仅旧版全停且离线切库后前进到 HEAD。

### 故障恢复与跨版本回退

先确认 `.git/ashare-deploy.lock` 未被持有，核查最新发布目录的 `release-state.json`、备份 manifest 与 `PRAGMA user_version`。回执的 `code` 是目标提交；实际版本和运行状态逐一查三容器的 `GIT_COMMIT` 与 `State.Running`，`/ready` 只用于就绪检查。迁移前中止并成功重启原容器为 `aborted_restarted`；迁移/启动/验收失败且已停服为 `failed_offline`。若 `restart_failed`、`stop_failed`，或进程被强杀/主机掉电只留下 `switching`，不能据此判定运行态；锁空闲且部分存活时只可先 `docker compose stop` 收敛至全停服，再按下表恢复。禁止在发布工具外执行 `docker compose up -d`。

| 故障场景 | 容器与 Schema 状态 | 恢复操作与开关 | 硬性前提 |
|---|---|---|---|
| 同 Schema 回退上一版本 | 在线或 `failed_offline` · Schema 未递增 | `uv run python -m a_share_research.deploy <prev_short> <evidence_dir> --rollback`（配置有变加 `--allow-config`） | 目标提交是 `origin/main` 的祖先，且目标标签的镜像仍在；对照上一次成功上线该版本的 `release-state.json`（`status=succeeded`），核实完整提交号及镜像 ID |
| 已跟踪 Compose 配置错误 | 仍在线 · Schema 未递增 | 推送 `git revert` 恢复配置，按固定入口加 `--allow-config` 构建发布新 `HEAD` | `HEAD == origin/main` |
| 已跟踪 Compose 配置错误导致停服 | `failed_offline` 全停服 · Schema 未递增 | 先推送 `git revert`，再用 `--rollback --allow-config` 重发上一已验证生产提交恢复在线，最后按固定入口发布新 `HEAD` | 全停服禁止直接推进新 `HEAD`；`--recover-offline` 不得跨提交 |
| 同提交 `.env` 配置错误导致停服 | `failed_offline` 全停服且三容器均属 `HEAD` | 恢复事前 `0600` `.env` 私有备份，执行 `deploy <head_short> <evidence_dir> --recover-offline --allow-config` | 仍执行目标镜像 `agent-runner` 模型预检 |
| 跨 Schema 版本回退（含 v32 切库，须先核实上节的发布与备份版本校验） | 已完成新版迁移 · Schema 已递增 | 获所有者当次授权确认回退窗口后，在 v31 镜像或旧提交代码下恢复兼容备份，再按下方 4 步重发旧镜像 | 严禁对恢复副本执行新版 `HEAD` 的 `db migrate`、`backup verify/restore` |

**跨数据库版本回退步骤**

若需超过自动轮替窗口长期留存，事前将已核验的完整 `.bundle` 另存 `DATA_DIR` 外。旧镜像使用不同于 `a-share-research-web` 的仓库名留存，或用 `docker save` 归档；轮替会删除 `a-share-research-web` 仓库中过期镜像的所有标签。

1. **用目标旧版本镜像/代码恢复升级前备份包至全新私有目录**：v32 的 `backup verify`/`restore` 会拒绝 `user_version < 32` 的备份包，因此跨越 v32 回退至 v31 时须改用目标旧镜像（如 `a-share-research-web:<old_short>`）或检出的旧提交工作树，从生产 `DATA_DIR`（或外部归档）选取升级前 `backup-pre-*.bundle` 执行 `backup restore <backup-pre-*.bundle> /absolute/private/new-recovery`。
2. **用目标旧镜像切回 WAL 并巡检**：确认旧镜像 ID 与成功发布回执一致，且 `a-share-research-web:<old_short>` 标签可用（必要时从归档加载并补打该标签），在隔离容器内完成旧版本迁移与原件完整性核查：
   ```bash
   docker run --rm --network none --user 1000:1000 -v /absolute/private/new-recovery:/data -e DATA_DIR=/data a-share-research-web:<old_short> python -m a_share_research.db migrate --database /data/app.db
   docker run --rm --network none --user 1000:1000 -v /absolute/private/new-recovery:/data -e DATA_DIR=/data a-share-research-web:<old_short> python -m a_share_research.integrity --db /data/app.db --pdf-dir /data/pdf
   ```
3. **排空停服、抬齐序列并切换目录**：

   - 在线时先执行 `docker compose stop -t 65 web` 停止接单，保留两个 worker 完成在途任务。待现库通过发布器的 `idle` 检查，再执行 `docker compose stop -t 30 worker worker-fast`。全停服后复查现库 `idle`，通过后才继续。
   - 记录现库全部活跃自增表（`runs`、`reports`、`api_keys`、`policy_activations`、`policy_evaluations`、`capital_recommendations`）的 `sqlite_sequence.seq` 高水位和账本已引用的报告编号。核实回退后保留的账本引用在恢复库中均有对应报告；备份后若有新入账引用新报告，先由所有者确认回退边界。
   - 在恢复库开启一个事务。对上述各表中恢复库已存在的表逐表绑定 `:name` 和现库的 `:high_water`（从未分配过编号取 0），执行下列两句。全部处理后，查询确认每表恰有一行且 `seq` 均不低于各自高水位，再 `COMMIT`；否则 `ROLLBACK`。

     ```sql
     UPDATE sqlite_sequence SET seq = max(seq, :high_water) WHERE name = :name;
     INSERT INTO sqlite_sequence(name, seq)
       SELECT :name, :high_water WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = :name);
     ```

   - 按需复制 `models.json`。发布器从既有 Web 容器的 `/data` 挂载源确定生产目录。确认恢复目录、生产目录及留存原目录的位置在同一文件系统，令 `PROD_DATA` 为原挂载源、`OLD_DATA` 为尚不存在的同级路径。先执行 `mv -T "$PROD_DATA" "$OLD_DATA"`；成功后执行 `mv -T /absolute/private/new-recovery "$PROD_DATA"`。若第二步失败，立即用 `mv -T "$OLD_DATA" "$PROD_DATA"` 复位，核实原目录后中止本次切换。若更改 Compose 挂载路径，须先对齐容器挂载并加 `--allow-config`。

4. **重发目标旧镜像并验收**：执行 `uv run python -m a_share_research.deploy <old_short> "$HOME/.local/share/a-share-research-evaluations/deploy-<old_short>-$(date +%Y%m%d-%H%M%S)" --rollback`，验收 8620/8621 `/ready` 与政策状态。

### 凭据签发与发布后只读验收

在生产运维 shell 指定生产 DATA_DIR 与站点 PUBLIC_BASE_URL（不能直连回环地址或用开发登录）。运行 `uv run python scripts/readonly_web_check.py`，脚本隔离桌面和手机会话，自动吊销清理。
- 手工扩展按[同一脚本](scripts/readonly_web_check.py)签发 ≤15 分钟只读状态，私有目录、umask 077，不输出状态或 cookie，退出或异常时先 revoke 再删除。旧普通会话须登出或等过期。
- 仅 GET/HEAD；跳过 /account/evidence、/account/ledger/new、/auth/*、/oauth/*、/oauth_callback 和 /mcp（403）。

## Hermes 定时任务与同步

服务端发版并核对 CLI/PAT 后，同步安装 `ops/hermes/` 定时脚本（执行 `--apply` 前须确保 `ops/hermes/` 已全部提交、无被忽略的 `.py`/`.sh` 文件且全部 8 项定时任务锁空闲；新增采集任务避开 09–15 点 5 分钟整点以留足 25 秒采集余量）：

```bash
python3 ops/hermes/install.py --apply
python3 ops/hermes/install.py --check
```

脚本按上海时间计算 `slot` 调 `schedule_run(job, slot)` 受理或查回；当 `status == "ready"` 时按需输出 `text`（静默轮次为空）并调 `schedule_ack(run_id)` 确认去重，`failed` / `expired` 即使含部分披露正文也不调用 `schedule_ack`（重试预算见 [`ashare_schedule.py`](ops/hermes/ashare_schedule.py)，宿主 `cron.script_timeout_seconds=600`）：

| 任务（`job`） | Hermes ID / 脚本 | 调度与 `slot`（上海时间） | 输出与确认语义 |
|---|---|---|---|
| `stop_alert` | `ca568f56d9ef` · `a-stock-stop-alert.sh` | 工作日 09–15 点每 5 分钟 · `YYYY-MM-DDTHH:MM` | 同日按标的继承已确认最高止损档；超 15 分钟静默过期 |
| `daily_brief` | `7ab0ded3121c` · `a-stock-daily-brief.sh` | 工作日 15:37 · `YYYY-MM-DD` | 输出持仓与分红核查；跨日未就绪返回 `expired` |
| `advisor_scan` | `fbb0cbf6ee60` · `a-share-advisor.sh` | 工作日 20:37 · `YYYY-MM-DD` | 跨日先补待送披露，再评当日公告扫描与建仓机会 |
| `capital_decide` | `a4330a913b63` · `a-share-capital-decide.sh` | 工作日 21:07 · `YYYY-MM-DD` | 记录快槽 `task_id` 并静默确认（新入账支持重算） |
| `advisor_weekly` | `7845e96f4184` · `a-share-advisor-weekly.sh` | 周日 18:07 · `GGGG-Www` | 汇总研究状态、披露缺口与换仓复核，按本任务已确认记录对换仓复核去重 |
| `annual_submit` | `3d8b860808e4` · `a-share-annual-submit.sh` | 每日 20:00 · `YYYY-MM-DD` | 在年度窗口内静默建批或复用当年有效批次 |
| `annual_status` | `112633a18054` · `a-share-annual-status.sh` | 每日 20:30 · `YYYY-MM-DDTHH` | 初筛失败、盲研提交缺口或超 48 小时未完成时推送一次 |
| `judgment_scoring` | `2c0e2f798501` · `a-share-scoring.sh` | 周日 19:07 · `GGGG-Www` | 慢槽串行算 V0/V1/H1/H3/A3，成熟样本数变化时推送摘要 |
