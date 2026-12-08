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

准备 Python ≥3.13、`uv`、Node.js 24、本机 `pi`、`pdftotext` 与 `poppler-data`，执行 `uv sync`。按 [`.env.example`](.env.example) 创建 `0600` `.env`，配置 TuShare 凭据、pi 路径、`PUBLIC_BASE_URL`、≥32 字符 `SESSION_SECRET` 及 GitHub OAuth 参数（本地开发可设 `PUBLIC_BASE_URL=http://127.0.0.1:8610`、`DEV_LOGIN=1` 与独立 `DATA_DIR`）。显式迁移数据库后启动服务、运行单股研究或跑固定评估集：

```bash
uv run --env-file .env python -m a_share_research.db migrate
uv run --env-file .env uvicorn a_share_research.web:app --port 8610
uv run --env-file .env python -m a_share_research.worker --lane slow
uv run --env-file .env python -m a_share_research.worker --lane fast
uv run --env-file .env python -m a_share_research.research 600519 --question '最新财报改变了什么？'
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.research   # 无参数运行固定评估集
```

- **模型热切换与缓存**：Web「设置」页修改角色模型会写入 `DATA_DIR/models.json` 并自下一任务生效，删除该文件即恢复[内置配置](a_share_research/model_profile.json)。设 `TUSHARE_CACHE=0` 可关闭行情响应缓存（`report_rc` 每日预算与冷却仍记录于 `DATA_DIR/tushare_cache.db`）。
- **浏览器验收会话**：签发短期 `0600` Playwright `storageState` 在桌面与手机尺寸验收页面与账本流程，结束后退出并清理临时目录：
  ```bash
  release_browser_dir=$(mktemp -d /tmp/a-share-browser.XXXXXX)
  uv run --env-file .env python -m a_share_research.login_token --minutes 15 --storage-state "$release_browser_dir/state.json"
  ```

## Web、MCP 接入与宿主客户端

`web` 在 `/mcp` 提供 Streamable HTTP MCP（资源地址 `PUBLIC_BASE_URL` + `/mcp`，Host/Origin 失配返回 421；`/health` 查存活，`/ready` 只读校验 schema 版本、WAL 与凭据状态，未就绪返回 503；每次调用写脱敏 `mcp_call` 日志）。网页 `/connections` 用于复制地址、管理 OAuth 2.1 客户端授权与下载 Skill；本机也可为各宿主签发独立 PAT 或管理网页审计主体 `web-owner-proxy`：

```bash
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys create CLIENT
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys list
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys revoke 授权编号
uv run --env-file .env python -m a_share_research.api_keys web-proxy enable   # 支持 enable / disable / strip-token
```

生成各宿主（Claude Code、Codex、Hermes、AGY、pi 1.8.0）的隔离配置包：

```bash
python3 ops/clients/prepare.py --output /absolute/private/client-bundle --home /home/lin --mcp-url https://stock.keyi.win/mcp
```

按生成的 `manifest.json` 核对哈希并备份原配置后，将 `bin/ashare`（`0700`）装入 `~/.local/bin/ashare`，将 `skill/a-share/SKILL.md` 与对应 `configs/*` 合入各宿主配置并设置 `ASHARE_{HOST}_ASSISTANT_TOKEN`（pi 同机已装 Codex `~/.agents/skills/a-share/` 时自动复用发现，配置启用后执行 `/reload`），调用 `research_card` 完成验权。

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

- **研究、初筛、扫描与资金决定**：涵盖检索与读卡（`research_search`、`research_cards`、`research_card`、`research_report`、`research_reports`、`research_methods`、`research_method`、`research_company_lookup`；`compact=false` 展开原文或明细）、研究与纠错受理（`research_request` 支持 `holdings_context=true`、`research_feedback`、`research_status`、`research_queue`、`research_retry`）、短期价格参考（`research_price_request`、`research_price`）、年度批次（`research_batch*`）、扫描与订阅（`research_scan_*`、`research_subscriptions*`）及收盘资金决定与模拟记分（`capital_decision_request`、`capital_recommendation`、`capital_scores`）。支持 `request_id` 的写请求按调用凭据与 `request_id` 幂等复用；无 `request_id` 的工具按各自业务键复用或覆盖（如 `capital_decision_request` 按资金范围/收盘日/账本版本、`research_retry` 按 `run_id`、`research_subscriptions_replace` 按 `codes`），`account_evidence` 标为非幂等写入（重复上传复用文件哈希但会新增上传记录）。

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
# 材料重放（整跑或 stdio MCP 单跑）、调用报表、只读巡检与备份恢复（恢复后须执行目标版本 migrate 切回 WAL）
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.research --replay 1
DATA_DIR=/tmp/research-eval uv run python -m a_share_research.research_mcp --replay 1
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

生产三容器（`web` 映射 `127.0.0.1:8620/8621:8620`，两槽 worker 挂载 `~/.pi`）共用镜像 `a-share-research-web:<commit>`、`.env` 与 `/home/lin/a-share-research-data`，Nginx 转发 `https://stock.keyi.win`（`/mcp` 与 `/account/evidence` 请求体上限 `28m`）。在与 `origin/main` 同步的 `HEAD` 上执行固定发布入口（改配置加 `--allow-config`；仅预览政策差异加 `--plan-policy`）：

```bash
set -o pipefail
release_code=$(git rev-parse --short HEAD)
git archive "$release_code" | docker build --build-arg GIT_COMMIT=$(git rev-parse HEAD) -t "a-share-research-web:$release_code" -
uv run python -m a_share_research.deploy "$release_code" \
  "$HOME/.local/share/a-share-research-evaluations/deploy-$release_code-$(date +%Y%m%d-%H%M%S)"
```

发布工具依次完成：① 空闲与 `ENTRY_PATHS` 冻结批次检查、Web 配置及角色模型预检（切换到 `HEAD` 时执行 `agent-runner check`，重发历史镜像或镜像/政策未变化时跳过）；② 停服复查、SQLite 与原件备份及 `rollback-<code>` 镜像打标；③ 目标镜像 `db migrate` 与三容器启动；④ 8620/8621 `/ready`、双槽与政策自动激活验收（身份变化时以 `local:deploy` 沿用原参数激活），并轮替保留最近 3 份备份与两级回退镜像。同库版本回退直接用同一入口重发目标提交镜像；跨数据库版本回退见[实施计划](docs/implementation-plan.md#当前部署)。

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
