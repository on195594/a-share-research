# a-share-research

所有者通过 Web 提交 A 股公司与研究问题、阅读带一手原文引证的研究报告、查看收盘资金决定，并凭券商原件核对账户与单位净值；外部 Agent、CLI 与 Hermes 经 Streamable HTTP MCP 访问同一服务。真实交易与投资政策由所有者决定。

[产品与界面设计](DESIGN.md) · [系统架构](ARCHITECTURE.md) · [Agent 规则](AGENTS.md) · [研究规范](docs/research.md) · [初筛与判断验证](docs/judgment-validation.md) · [实施计划](docs/implementation-plan.md)

## 项目目录与本地运行

| 路径 | 职责 |
|---|---|
| `a_share_research/` | Web/OAuth/MCP 入口、资金决定、研究复核、初筛记分与运维主代码，含 `core/`、`account/`、`policy/`、`tools/` 子包（见[能力归属](ARCHITECTURE.md#能力与状态归属)）。 |
| `agent-runner/` | Node 24 TypeScript 子进程，加载宿主 pi 运行研究、复核、修补与资金决定。 |
| `method-cards/`、`skill/`、`scripts/` | 运行方法卡、可分发 `a-share` Skill、标准库 MCP 客户端 `ashare.py` 与稳定性测量 `stability.py`。 |
| `compose.yaml`、`ops/`、`docs/`、`tests/` | 单镜像三进程编排、宿主客户端打包与 Hermes 定时脚本、专题规范与实施计划、回归测试套件。 |

准备 Python ≥3.13、`uv`、Node.js 24、本机 pi、`pdftotext` 与 `poppler-data`，执行 `uv sync`。非生产进程一律显式使用独立 `DATA_DIR`；开发 Web **禁止加载生产 `--env-file .env`**。在独立 shell 启动回环实例（另开进程时沿用同一组开发环境变量；行情令牌按需单独注入）：

```bash
umask 077
work=$(mktemp -d)
export DATA_DIR="$work/data" EVAL_REPORT_DIR="$work/eval" REPORT_RC_DAILY_BUDGET=0
export PUBLIC_BASE_URL=http://127.0.0.1:8610 DEV_LOGIN=1
export SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uv run python -m a_share_research.db migrate
uv run uvicorn a_share_research.web:app --host 127.0.0.1 --port 8610
```

按需运行 `uv run python -m a_share_research.worker --lane slow`（或 `fast`）、`uv run python -m a_share_research.research 600519 --question '最新财报改变了什么？'`；无参数运行固定评估集。非归档单股与回放的 `EVAL_REPORT_DIR` 须留在会话目录。优先 `--replay`；实时行情或以 SQLite 只读在线备份复制行情缓存时避开盘中与[定时窗口](#hermes-定时任务与同步)，不专测 `report_rc` 的在线验证设 `REPORT_RC_DAILY_BUDGET=0`。`TUSHARE_CACHE=0` 仅关闭响应缓存，不关闭日预算与冷却。不得裸 `cp` 运行中的生产数据库。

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
- **在线模型验证**：OAuth（如 `openai-codex`）必须使用带锁的宿主 `PI_AGENT_DIR`，**禁止克隆 `auth.json` 至丢弃式目录**；使用独立静态 `*_API_KEY` 时可用空 `0700` 临时目录，仅软链宿主 `install`。不混用两种配方，验证后仅清理本次副本。
- **模型热覆写**：所有者仍可在 Web 设置角色。运维先将候选 JSON 私下放到 worker 可读位置（非生效路径），执行 `docker compose exec -T worker python -m a_share_research.model_profile --apply /data/candidate.json`。同构隔离环境用同一模块入口；`--file` 仅预览。程序合并[默认档](a_share_research/model_profile.json)、离线预检、在数据库写锁内拒绝在途研究与资金决定任务，以 `0600` 备份原文件至同目录 `models-backup-*.json`，再原子替换 `models.json`（若候选与默认档一致则移除覆写文件恢复默认），下次任务生效。回切旧配置用备份走同一入口；无覆写时使用默认档。
- **靶向回归**：在独立数据目录以 `nice -n 15 uv run pytest -x -q <测试路径>` 运行对应 `tests/test_<模块>*.py`、`tests/core/`、`tests/policy_v0/` 或 `tests/test_layering.py`。跨模块跑 `nice -n 15 uv run --no-sync --offline pytest -x -q tests/`；涉及 runner 或协议跑 `nice -n 15 node --test 'agent-runner/tests/*.test.ts'`。

## Web、MCP 接入与宿主客户端

`web` 在 `/mcp` 提供 Streamable HTTP MCP（资源地址 `PUBLIC_BASE_URL` + `/mcp`，Host/Origin 失配返回 421；`/health` 查存活，`/ready` 只读校验 schema 版本、WAL 与凭据状态，未就绪返回 503；每次调用写脱敏 `mcp_call` 日志）。网页 `/connections` 用于复制地址、管理 OAuth 2.1 客户端授权与下载 Skill；本机也可为各宿主签发独立 PAT 或管理网页审计主体 `web-owner-proxy`：

```bash
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys create CLIENT --output-file /absolute/private/client.pat
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys list
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys revoke 授权编号
uv run --env-file .env python -m a_share_research.api_keys web-proxy enable   # 支持 enable / disable / strip-token
```

生成各宿主（Claude Code、Codex、Hermes、AGY、pi 1.8.0）的隔离配置包：

```bash
python3 ops/clients/prepare.py --output /absolute/private/client-bundle --home /home/lin --mcp-url https://stock.keyi.win/mcp
```

生成前须提交打包输入；按生成的 `manifest.json` 与已安装产物核对哈希，存在差异时备份原配置、避开定时窗口并以同目录临时文件原子替换：将 `bin/ashare`（`0700`）装入 `~/.local/bin/ashare`，将 `skill/a-share/SKILL.md` 与对应 `configs/*` 合入各宿主配置并设置 `ASHARE_{HOST}_ASSISTANT_TOKEN`（pi 同机已装 Codex `~/.agents/skills/a-share/` 时自动复用发现，配置启用后执行 `/reload`），调用 `research_card` 完成验权。

### CLI 与退出码

`ashare` 默认读取 `0600` `~/.config/ashare/client.json`（Hermes 用 `hermes-assistant.json`，本机 cron 可加 `"connect": "http://127.0.0.1:8621"` 直连回环端口；大文件支持 `--json - < upload.json` 标准输入，≤28 MiB）：

```bash
ashare tools
ashare call research_card --json '{"code":"600519"}'
```

| 退出码 | 含义与恢复方式 | Hermes 定时脚本动作 |
|---|---|---|
| `0` | 成功返回 JSON 封套 `{"ok": true, "result": ...}`（多数工具为 `result.data`，`account_research_coverage` 为 `result.rows`；`ashare tools` 返回 `{"tools": [...]}`）至 stdout | 处理状态、输出非空正文并调 `schedule_ack` |
| `21` | 限流、满槽（`busy`）或暂未受理 | 预算内按原时段或 `run_id` 重试 |
| `22` | 502、超时或断连，结果待确认 | 按原身份与 `request_id`/时段查回回执 |
| `20` | 生效政策已切换且原请求未落库 | 交互调用重读 `policy_current`；定时按失败结束 |
| `23` / `1` | 回执超 64 MiB 上限 / 凭据或参数错误（见 stderr） | 按失败结束并核查配置参数 |

## 工具契约、账户对账与政策操作

所有工具的完整名称、输入输出 Schema、读写属性与错误码以 [`a_share_research/tools/registry.py`](a_share_research/tools/registry.py) 单源定义为准，运行时通过 `ashare tools` 或 MCP `tools/list` 实时获取（`errors` 字段仅列通用基础错误码，运行时还可能返回 `policy_activation_changed`、并发控制错误或 `service_failure`）：

- **研究、初筛、扫描与资金决定**：涵盖检索与读卡（`research_search`、`research_cards`、`research_card`、`research_report`、`research_reports`、`research_methods`、`research_method`、`research_company_lookup`；`compact=false` 展开原文或明细）、研究与纠错受理（`research_request` 支持 `holdings_context=true`、`research_feedback`、`research_status`、`research_queue`、`research_retry`）、短期价格参考（`research_price_request`、`research_price`）、年度批次（`research_batch*`）、扫描与订阅（`research_scan_*`、`research_subscriptions*`）及收盘资金决定与模拟记分（`capital_decision_request`、`capital_recommendation`、`capital_scores`）。支持 `request_id` 的写请求仅在同一未轮换、未 `strip-token` 的凭据下按 `request_id` 幂等复用；轮换或剥离 bearer 后先查旧回执，不能换身份盲重试；无 `request_id` 的工具按各自业务键复用或覆盖（如 `capital_decision_request` 按资金范围/收盘日/账本版本、`research_retry` 按 `run_id`、`research_subscriptions_replace` 按 `codes`），`account_evidence` 标为非幂等写入（重复上传复用文件哈希但会新增上传记录）。

### 账户凭证、周期分析与净值

账户工具默认绑定唯一有效账本（Web 对应 `/portfolio/overview`、`/account/evidence`、`/account/ledger/new`、`/account/nav`）：
1. **存证与对账入账**：先经 `account_evidence` 上传原件（≤20 MiB，按 SHA-256 去重，`account_evidence_recent` 查最近哈希），再读 `account_state` 核对版本、股数与现金。具备完整凭证时用 `account_submit` 提交预期版本、流水事件（含现金收益 `cash_income`、新开仓 `position_entries`、分红绑定 `position_dividends`、每股除权 `position_distributions`，更正通过 `void_event_ids` 作废原事件并重提）与期末快照，核查 `posted` 回执（结果未明时用 `account_receipt` 查回）；仅资产截图用 `account_observe` 记录观察。
2. **周期分析与单位净值**：用 `account_cycle_analysis_initialize` / `current` / `history` / `update` 管理持仓周期的论点、L3、预警与 Tier；`account_nav` 按交易时段修正 Dietz 即时计算相对 `H00906.CSI` 全收益的区间与逐日净值；`account_research_coverage` 对照成交指定报告与当时可查报告。

### 政策登记、监控与测算

Web `/policy` 支持查看生效政策并按 CAS 微调风险参数即时启用（主体 `web:owner`）；在实例主机上将 `DATA_DIR` 指向已迁移的目标实例后，可通过 CLI 登记和激活（主体 `local:deploy`）。先核对 `current` 输出的当前身份，`--expected-id` 使用其中的 `activation.id`；仅在首次激活、`activation` 为 `null` 时使用 `0`：

```bash
export DATA_DIR=/path/to/migrated-data   # 目标已迁移实例目录
python -m a_share_research.policy.registry register --parameters /private/effective-parameters.json
python -m a_share_research.policy.registry current &&
  read -r -p '核对后输入 activation.id（首次为 0）：' expected_id &&
  python -m a_share_research.policy.registry activate policy:IDENTITY --expected-id "$expected_id" --request-id unique-id --reason '切换依据'
```

MCP 侧先调 `policy_current` 读取当前 `activation.id`，作为后续请求的 `expected_activation_id`（指南用 `policy_guide` 读取，历史评估查 `policy_evaluation`），再以新 `request_id` 调用 `policy_monitor` 或 `policy_holdings_check` 隔离采集评估；`policy_position_size` 与 `policy_portfolio_scenario` 基于指定 `monitor_evaluation_id` 试算定仓与静态卖出情景。

## 重放、备份、初筛与记分命令

```bash
# 本地示例沿用上方独立 DATA_DIR/EVAL_REPORT_DIR；先准备隔离材料副本。
# 材料重放（整跑或 stdio MCP 单跑）、调用报表、只读巡检与备份恢复（恢复后须执行目标版本 migrate 切回 WAL）
uv run python -m a_share_research.research --replay 1
uv run python -m a_share_research.research_mcp --replay 1
DATA_DIR=/path/to/data uv run python -m a_share_research.eval_report RUN_ID
docker exec a-share-research-worker python -m a_share_research.integrity
uv run python -m a_share_research.backup create /absolute/data/app.db /absolute/private/new-backup
uv run python -m a_share_research.backup verify /absolute/private/new-backup
uv run python -m a_share_research.backup restore /absolute/private/new-backup /absolute/private/new-recovery
uv run python -m a_share_research.db migrate --database /absolute/private/new-recovery/app.db

# 独立初筛、历史回测、前瞻判断记分（--forecasts/--stances/--hypotheses/--agenda/--frozen）、稳定性与区间诊断
uv run --env-file .env python -m a_share_research.screening
uv run --env-file .env python -m a_share_research.backtest --out DIR --start 201601 --end 202510
score_dir=$(mktemp -d)
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.validation --database /path/to/app.db --forecasts --frozen --html review.html --json review.json
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.validation --database /path/to/app.db --stances
uv run python scripts/stability.py --db /path/to/app.db
docker exec a-share-research-worker python -m a_share_research.consensus_backfill
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.zones --database /path/to/app.db
```

## 部署、政策激活与回退

生产三容器（`web` 映射 `127.0.0.1:8620/8621:8620`，两槽 worker 挂载 `~/.pi`）共用镜像 `a-share-research-web:<commit>`、`.env` 与 `/home/lin/a-share-research-data`，Nginx 转发 `https://stock.keyi.win`（`/mcp` 与 `/account/evidence` 请求体上限 `28m`）。从干净的生产运维 shell（不继承开发用 `DATA_DIR` 等 Compose 覆盖变量）在与 `origin/main` 同步的 `HEAD` 上执行固定发布入口；意外命中配置门禁先核对三服务配置哈希，不要盲加开关（改配置加 `--allow-config`；仅预览政策差异加 `--plan-policy`）：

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

发布工具依次完成：① 空闲与 `ENTRY_PATHS` 冻结批次检查、Web 配置及角色模型预检（切换到 `HEAD` 时执行 `agent-runner check`，重发历史镜像或镜像/政策未变化时跳过）；② 停服复查、SQLite 与原件备份及 `rollback-<code>` 镜像打标；③ 目标镜像 `db migrate` 与三容器启动；④ 8620/8621 `/ready`、双槽与政策自动激活验收（身份变化时以 `local:deploy` 沿用原参数激活），并轮替保留最近 3 份备份与两级回退镜像。若构建期间主线前进，重新核对区间、构建，不得用回退开关绕过预检。

**故障恢复**：先确认 `.git/ashare-deploy.lock` 未被持有，核查最新发布目录的 `release-state.json`、实际容器、备份 manifest 与 `PRAGMA user_version`。迁移前中止并成功重启原容器为 `aborted_restarted`；迁移/启动/验收失败且已停服为 `failed_offline`。若 `restart_failed`、`stop_failed`，或进程被强杀/主机掉电只留下 `switching`，不能据此判定运行态；锁空闲且部分存活时只可先 `docker compose stop` 收敛至全停服，再恢复。禁止在发布工具外 `docker compose up -d`。

- schema 未递增：重发已验证的上一生产镜像，历史提交必须显式加 `--rollback`；配置差异另加 `--allow-config`。若跟踪的 Compose 变更有误，先推送 `git revert` 恢复配置：若服务仍在线，按常规入口加 `--allow-config` 构建发布恢复后的 `HEAD`；若已全停服（`failed_offline`），先用 `--rollback --allow-config` 重发上一已验证生产提交恢复在线，再按常规入口发布 `HEAD`（全停服禁止直接推进新 `HEAD`，`--recover-offline` 也不得跨提交）。若仅同提交 `.env` 配置错误，恢复事前 `0600` 私有备份，在现有容器全停服且均属 HEAD 时以 `--recover-offline --allow-config` 重发 HEAD，仍须模型预检。
- schema 已递增：旧镜像不能直开，须获当次授权才可恢复备份/切换生产数据目录，按[跨版本回退](docs/implementation-plan.md#当前部署)用**目标旧版本**恢复，禁止对恢复副本跑新版迁移。若需超过自动轮替窗口长期留存，预先把已核验的完整备份（含原件 bundle）另存 `DATA_DIR` 外，将旧镜像打入独立仓库名或用 `docker save` 归档。
- **凭据与只读验收**：按[客户端命令](#webmcp-接入与宿主客户端)用 `api_keys create CLIENT --output-file <新路径>` 签发 PAT（独占创建 `0600` 文件，不输出 bearer）。轮换/撤销在用 Hermes PAT 或停用网页代理前，核对 `scheduled_runs` 去重和代理影响。
- 发布后只读验收：在主机生产运维 shell 指定正确的生产 `DATA_DIR` 与 `PUBLIC_BASE_URL`（不是开发登录），在独立子 shell 执行下例。桌面/手机均只访只读页；验收会话禁止表单、授权及其他写请求。用毕或异常时用 CLI 吊销，再删除本次临时状态；旧版签发的普通会话仍须按原方式登出或等其过期。

```bash
(
  set -e
  umask 077
  state_dir=$(mktemp -d)
  state="$state_dir/state.json"
  uv run python -m a_share_research.login_token --minutes 15 --storage-state "$state"
  trap 'uv run python -m a_share_research.login_token revoke --storage-state "$state" && rm -f "$state" && rmdir "$state_dir"' EXIT
  # 在此使用 "$state" 完成只读浏览器验收；不得输出文件或 cookie。
)
```

## Hermes 定时任务与同步

服务端发版并核对 CLI/PAT 后，同步安装 `ops/hermes/` 定时脚本（新增采集任务避开 09–15 点 5 分钟整点以留足 25 秒采集余量）：

```bash
python3 ops/hermes/install.py --apply
python3 ops/hermes/install.py --check
```

脚本按上海时间计算 `slot` 调 `schedule_run(job, slot)` 受理或查回，输出非空 `text` 后调 `schedule_ack(run_id)` 确认去重（重试预算见 [`ashare_schedule.py`](ops/hermes/ashare_schedule.py)，宿主 `cron.script_timeout_seconds=600`）：

| 任务（`job`） | Hermes ID / 脚本 | 调度与 `slot`（上海时间） | 输出与确认语义 |
|---|---|---|---|
| `stop_alert` | `ca568f56d9ef` · `a-stock-stop-alert.sh` | 工作日 09–15 点每 5 分钟 · `YYYY-MM-DDTHH:MM` | 同日按标的继承已确认最高止损档；超 15 分钟静默过期 |
| `daily_brief` | `7ab0ded3121c` · `a-stock-daily-brief.sh` | 工作日 15:37 · `YYYY-MM-DD` | 输出持仓与分红核查；跨日未就绪返回 `expired` |
| `benchmark` | `93c4f5a4d0fc` · `a-stock-benchmark-monthly.sh` | 每月 1 日 09:02 · `YYYY-MM` | 截至首次受理日与请求月末较早者，对比双全收益基准 |
| `advisor_scan` | `fbb0cbf6ee60` · `a-share-advisor.sh` | 工作日 20:37 · `YYYY-MM-DD` | 跨日先补待送披露，再评当日公告扫描与建仓机会 |
| `capital_decide` | `a4330a913b63` · `a-share-capital-decide.sh` | 工作日 21:07 · `YYYY-MM-DD` | 记录快槽 `task_id` 并静默确认（新入账支持重算） |
| `advisor_weekly` | `7845e96f4184` · `a-share-advisor-weekly.sh` | 周日 18:07 · `GGGG-Www` | 汇总研究状态、披露缺口与换仓复核，机会与扫描共享去重 |
| `annual_submit` | `3d8b860808e4` · `a-share-annual-submit.sh` | 每日 20:00 · `YYYY-MM-DD` | 在年度窗口内静默建批或复用当年有效批次 |
| `annual_status` | `112633a18054` · `a-share-annual-status.sh` | 每日 20:30 · `YYYY-MM-DDTHH` | 初筛失败、盲研提交缺口或超 48 小时未完成时推送一次 |
| `judgment_scoring` | `2c0e2f798501` · `a-share-scoring.sh` | 周日 19:07 · `GGGG-Www` | 慢槽串行算 V0/V1/H1/H3/A3，成熟样本数变化时推送摘要 |
