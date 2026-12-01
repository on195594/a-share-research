# a-share-research

所有者在 Web 上提交 A 股公司和问题，阅读带原文出处的研究报告、跟踪判断，并用券商凭证核对账户。外部 Agent、CLI 和 Hermes 通过 MCP 访问同一服务。真实交易和投资政策由所有者决定。[产品说明](PRODUCT.md) · [系统架构](ARCHITECTURE.md) · [开发规则](AGENTS.md) · [实施计划](docs/implementation-plan.md)

## 项目目录

| 路径 | 职责 |
|---|---|
| `a_share_research/` | 网页与鉴权（`web.py`、`web_*.py`、`oauth*.py`、`api_keys.py`）、业务受理与账本基础（`service.py`、`reading.py`、`overview.py`、`db.py`、`gate.py`）、资金决定与模拟（`capital_*.py`）、研究与复核（`research.py`、`research_mcp.py`、`research_tools.py`、`runner_process.py`、`drafts.py`、`checking.py`、`reviewing.py`、`prompts/`）、初筛与验证（`screening.py`、`batches.py`、`backtest.py`、`validation.py`）、扫描与运维（`scans.py`、`worker.py`、`deploy.py`、`backup.py`、`integrity.py`）。 |
| `a_share_research/core/`、`account/`、`policy/`、`tools/` | 依赖方向 `policy → account → core`：数据提供方与确定性计算、账户账本与对账、版本化政策、受控工具与远程 MCP。见 [Provider 手册](a_share_research/core/PROVIDERS.md)和[工具手册](a_share_research/tools/README.md)。 |
| `agent-runner/` | worker 的 Node 24 TypeScript 子进程，通过宿主 pi 执行研究、复核、修补及资金决定。 |
| `skill/`、`scripts/` | 统一外部 Agent Skill（`skill/a-share/SKILL.md`）、本机标准库 MCP 客户端（`scripts/ashare.py`）与同材料稳定性脚本（`scripts/stability.py`）。 |
| `compose.yaml`、`ops/` | `web`、`worker`、`worker-fast` 三服务的单镜像部署，以及[宿主客户端](ops/clients/README.md)和 [Hermes 调度](ops/hermes/README.md)。 |
| `docs/`、`tests/` | [研究规范](docs/research.md)、[初筛实验](docs/screening-experiment.md)、[判断验证](docs/judgment-validation.md)与[实施计划](docs/implementation-plan.md)；回归用例、真实样本与公共支撑（见[测试说明](tests/README.md)）。 |

## 运行

准备 Python ≥3.13、uv、Node.js 24、本机 pi、`pdftotext` 和 `poppler-data`，从仓库根目录执行 `uv sync`。按 [.env.example](.env.example) 准备一份权限为 0600 的 `.env`，供 Web 和两个 worker 共用。填写行情凭据、pi 配置、`PUBLIC_BASE_URL`、至少 32 字符的 `SESSION_SECRET` 和 GitHub 登录配置（`GITHUB_CLIENT_ID`、`GITHUB_CLIENT_SECRET`、`GITHUB_USER_ID`）。本机开发可设 `PUBLIC_BASE_URL=http://127.0.0.1:8610` 和 `DEV_LOGIN=1`，用回环地址登录。`DATA_DIR` 默认为 `./data`，开发和验收使用独立数据目录。

空库、旧库或从备份恢复的副本先显式迁移，再分别在三个终端运行 Web、慢槽和快槽。Web 在同一端口提供页面、OAuth 和 `/mcp`。

```bash
uv run --env-file .env python -m a_share_research.db migrate
uv run --env-file .env uvicorn a_share_research.web:app --port 8610
uv run --env-file .env python -m a_share_research.worker --lane slow
uv run --env-file .env python -m a_share_research.worker --lane fast
```

也可直接在同一数据目录发起研究。

```bash
uv run --env-file .env python -m a_share_research.research 600519 --question '最新财报改变了什么？'
```

内置默认配置档随代码发布：`roles` 指定作者与复核员的提供方、模型、思考强度与输出 token 上限，`role_for` 分配研究阶段与资金决定的角色，`limits` 与 `rationale` 记录运行上限及依据。[模型配置档](a_share_research/model_profile.json)

运行期可直接用 `DATA_DIR/models.json` 覆写 `author` 和/或 `reviewer`（至少填一个角色，删除文件即恢复默认），无需重建镜像或重启服务。两槽 worker 在主循环感知该文件增删改后立即重新离线预检：通过即以该预检快照对下一条任务生效（在途任务沿用启动时冻结配置），写错或缺少凭据时模型任务自动留队、非模型任务照常执行，修正后自动恢复（失败期间仍每 5 分钟复探）。

例如仅将作者思考强度调为 `high` 的候选覆写文件（建议先写临时候选文件、预检通过后再 `mv` 原子替换 `DATA_DIR/models.json`，避免非原子半写）：

```json
{
  "author": {"provider": "openai-codex", "model": "gpt-6.2-sol", "reasoning": "high", "max_tokens": 48000}
}
```

查看当前生效配置、预检候选文件并原子切换：

```bash
uv run --env-file .env python -m a_share_research.model_profile
uv run --env-file .env python -m a_share_research.model_profile --check --file /tmp/models.next.json
mv /tmp/models.next.json "$DATA_DIR/models.json"
# 线上容器内预检候选文件（放在挂载的 /data 目录下）或复核已生效配置：
docker exec a-share-research-worker python -m a_share_research.model_profile --check --file /data/models.next.json
mv /home/lin/a-share-research-data/models.next.json /home/lin/a-share-research-data/models.json
```

初筛的历史行情与财报查询可复用 `DATA_DIR/tushare_cache.db` 中的响应。需要向上游重查数据时，`TUSHARE_CACHE=0` 可旁路该库，不会刷新已有条目。

### 浏览器验收会话

开发验收使用本机实例的 `.env`、`PUBLIC_BASE_URL` 和开发数据副本。需要直接进入登录后的页面时，在同一数据目录签发短期会话，将输出文件传给 Playwright 的 `storageState`。

```bash
release_browser_dir=$(mktemp -d /tmp/a-share-browser.XXXXXX)
uv run --env-file .env python -m a_share_research.login_token \
  --minutes 15 --storage-state "$release_browser_dir/state.json"
```

`--storage-state` 独占创建 0600 文件。用桌面和手机尺寸核对登录、首屏和报告阅读，再用开发副本中已绑定的账本核对凭证上传、入账回执与 `/account/nav`。验收后在页面退出并删除本次临时会话文件。

## 投资政策

所有者在 `/policy` 查看生效身份、实际参数、适用账户、有效期和账户来源。政策登记与切换使用[本地政策命令](a_share_research/tools/README.md#政策登记与切换)。

## Web 与 MCP 接入

在 Web 的 `/connections` 复制 MCP 地址、登记客户端的 OAuth 回调地址、查看或撤销授权，并下载配套 a-share Skill。支持 OAuth 的网页客户端连接 `https://stock.keyi.win/mcp` 后，由所有者登录并授权。

从 `/portfolio/overview` 进入账户操作。先在 `/account/evidence` 上传原图或交割单（每份最多 20 MiB），再到 `/account/ledger/new` 填写已发生成交，选择凭证，核对现金、持仓和市值。提交后检查业务回执；结果未知时，先查最近回执，再用原编号和原内容恢复。`/account/nav` 按账本与收盘价自动显示账户逐日净值及相对中证800全收益的超额。

本机宿主使用原生 HTTP MCP。为每个 CLI 或脚本签发独立的 PAT。以下命令在持有实例数据目录的宿主运行，签发时仅显示一次明文。

```bash
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys create CLIENT
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys list
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys revoke 授权编号
```

网页账户操作用 `web-owner-proxy` 记录 `key_id`，以账本绑定及该主体的启用状态控制访问。首次为开发账本启用或应急恢复时运行 `enable`，停用时运行 `disable`（也可用 `revoke 授权编号` 撤销指定 grant）。`strip-token` 用于升级，清除旧 Bearer 摘要，保留当前启停状态。`enable` 复用原审计主体或在缺失时创建。按需要选择一项操作，例如启用开发账本的网页账户操作。

```bash
uv run --env-file .env python -m a_share_research.api_keys web-proxy enable
```

`ashare` 读取私有配置 `~/.config/ashare/client.json`（可用 `--config` 指定），先发现工具与参数再调用；安装与退出码见[客户端手册](ops/clients/README.md#cli-与本机-cron)，业务参数见[工具手册](a_share_research/tools/README.md)。

```bash
ashare tools
ashare call research_card --json '{"code":"600519"}'
```

## 运行身份与材料重放

运行身份与调用记录见[系统架构](ARCHITECTURE.md#研究与模型调用)；发布镜像还带有构建所用的完整提交号。普通单股研究可从 worker 镜像内的 `METHOD_CARDS_DIR` 读取仓库 `method-cards/` 运行目录的方法卡。[方法库](docs/research.md#方法库与评估集)

`--replay` 按原任务编号复用已保存且哈希匹配的材料，重新成文、核验与复核，生成独立任务。以下命令分别建立评估集基线并重放指定任务。

```bash
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.db migrate
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.research
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.research --replay 1
```

开发用 MCP 客户端可用 `uv run python -m a_share_research.research_mcp --replay 1` 启动 stdio 服务，从 `DATA_DIR` 只读加载该任务的材料，在内存中提交试稿、复核决议及修补。

单股研究 CLI（默认评估集或指定代码）结束时输出调用报表。JSON 默认写入 `~/.local/share/a-share-research-evaluations/eval-reports/`，可用 `EVAL_REPORT_DIR` 覆盖。
已有任务用 `DATA_DIR=/path/to/data uv run python -m a_share_research.eval_report RUN_ID ...` 出报表，括号内显示相对上一份报表中同一公司的差值。

完整性巡检只读，可在线运行，有问题时以 1 退出。正式备份包含 SQLite 一致快照、PDF 与已引用的账户证据。

```bash
docker exec a-share-research-worker python -m a_share_research.integrity
uv run python -m a_share_research.backup create /absolute/data/app.db /absolute/private/new-backup
uv run python -m a_share_research.backup verify /absolute/private/new-backup
uv run python -m a_share_research.backup restore /absolute/private/new-backup /absolute/private/new-recovery
uv run python -m a_share_research.db migrate --database /absolute/private/new-recovery/app.db
```

备份默认读取数据库同目录的 `pdf/`、`account-evidence/`，也可用 `--pdf-directory`、`--evidence-directory` 指定原件。备份与恢复均使用尚不存在的目标目录。备份快照使用 DELETE 日志模式。恢复到独立目录后，用将要启动的版本执行上面的 `migrate`，将副本切回 WAL 并迁移至所需版本。同版本恢复也须切回 WAL。切换数据前核对序列高水位、引用和备份后的写入。[数据层治理](ARCHITECTURE.md#数据层与迁移治理)

## 候选初筛

从网页“候选初筛”创建月度批次，自动月批经 `research_batch_monthly_request` 提交；机械选样、入场与跟踪规则见[初筛实验](docs/screening-experiment.md)。

仅运行初筛或执行确定性 Q20/Q5 历史回测：

```bash
uv run --env-file .env python -m a_share_research.screening
uv run --env-file .env python -m a_share_research.backtest --out DIR --start 201601 --end 202510
```

回测优先复用输出目录中的接口缓存，补算缺少的到期收益窗口。要完整重新取数，使用新的输出目录并旁路 TuShare 共享缓存。

### 判断记分

`validation` 只读打开 `--database` 指定的研究库。无模式参数时计算事后超额；`--forecasts` 评估预测，`--stances` 查看立场兑现与等待代价，`--hypotheses` 检查避坑与研究速度，`--agenda` 查看旧风险与检查点的后续表现。可用 `--json` 保存逐份结果。用临时 `DATA_DIR` 写入行情缓存。[判断验证方案](docs/judgment-validation.md)

```bash
score_dir=$(mktemp -d)
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.validation --database /path/to/app.db --stances
uv run python -m a_share_research.validation --database /path/to/app.db --forecasts --frozen --html review.html --json review.json
uv run python scripts/stability.py --db /path/to/app.db
```

`--forecasts --frozen` 只导出冻结预测和已存信息，不联网。稳定性主动实验可用 `scripts/stability.py --label NAME --runs [PATH:]RUN_ID ...` 分别统计新旧配置的指定任务。

### 卖方覆盖补取与区间诊断

论点卡与扫描工具见[工具手册](a_share_research/tools/README.md#研究订阅与扫描)，设计见[研究与主动跟踪规范](docs/research.md#论点卡披露扫描与买卖复核)。慢槽空闲时补取缺少的卖方覆盖数据。以下命令分别查看补取进度和计算区间条件收益诊断。

```bash
docker exec a-share-research-worker python -m a_share_research.consensus_backfill
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.zones --database /path/to/app.db
```

## 部署

三个 Compose 服务使用同一镜像 `a-share-research-web:<commit>`、`.env` 和 `DATA_DIR`（默认 `/home/lin/a-share-research-data`）。镜像内的 `/method-cards` 来自构建提交。生产基线见[当前部署](docs/implementation-plan.md#当前部署)。

- `web` 在容器内监听 8620，提供网页、OAuth 和 `/mcp`。宿主映射 `127.0.0.1:8620:8620` 与 `127.0.0.1:8621:8620`，两端口的 `/ready` 查同一 Web 进程的数据库就绪状态。使用 8621 的本机 cron 沿用原地址。
- `worker` 是慢槽（`a-share-research-worker`），`worker-fast` 是快槽（`a-share-research-worker-fast`）。只有两个 worker 挂载宿主 `~/.pi`。Compose 的 `.env` 设置 `PI_AGENT_DIR=/home/lin/.pi/agent` 以使用该目录。`PI_RUNTIME` 平时留空跟随 `current-version`，仅排查回归或跨版本回退时临时指向固定版本根目录（或该版本的 `@earendil-works/pi-coding-agent` 包目录）；升级 pi 前保留可回退版本目录。
- 设置 `PUBLIC_BASE_URL=https://stock.keyi.win`。Nginx 经 `nginx-network` 将精确 `location = /mcp` 转给 `http://a-share-research-web:8620`，保留路径、公网 Host（含非默认端口）、Authorization 与 `28m` 请求体上限。精确 `location = /account/evidence` 沿用 `location /` 的 `proxy_pass`、`Host`、`Early-Data` 和 `proxy.conf`，该路径的 `client_max_body_size` 设为 `28m`。页面、OAuth 和发现文档均由 Web 提供。

### 发布与政策激活

按[开发规则](AGENTS.md#验证与交付)完成验证，纯文档无须发布。在与 `origin/main` 同步的 `HEAD` 上从仓库根目录执行固定入口；更改 `compose.yaml`、`.env` 等配置或门禁参数时，在最后一条命令追加 `--allow-config`。

```bash
set -o pipefail
release_code=$(git rev-parse --short HEAD)
git archive "$release_code" | docker build --build-arg GIT_COMMIT=$(git rev-parse HEAD) -t "a-share-research-web:$release_code" -
uv run python -m a_share_research.deploy "$release_code" \
  "$HOME/.local/share/a-share-research-evaluations/deploy-$release_code-$(date +%Y%m%d-%H%M%S)"
```

1. 发布工具先查空闲并冻结政策计划，并用目标镜像和 `.env` 预检必填 Web 配置。已冻结、只待入场的批次只在生产提交到目标提交之间改动 `deploy.ENTRY_PATHS`（初筛、批次、行情、数据层与 `core/`，不含文档）或 Compose/环境配置变化时视为忙碌，取不到生产提交或比对失败时同样视为忙碌；慢槽正在取入场价时批次标记为 `step='entry'`，与其余在途任务一律视为忙碌（中断重启后由 worker 恢复释放）。所有者当次明确授权跳过待入场拦截时可追加 `--allow-frozen-entry`（仅放行 `step` 为空的冻结批次），结果记入 `release-state.json` 的 `frozen_batches_held` 与 `allow_frozen_entry`。
2. 发布工具停下现有 Web 与 worker，复查空闲后备份 SQLite 和原始证据，给旧镜像打 `rollback-<code>` 标签。停服、复查或备份失败时，工具重启原先运行的容器。
3. 工具用目标镜像显式执行 `python -m a_share_research.db migrate`，随后启动 `web`、`worker`、`worker-fast`。切换前已撤销的网页主体继续停用。
4. 工具核对宿主 8620 和 8621 的 `/ready`、两槽运行状态和实际镜像，记录慢槽离线模型预检。模型预检失败时两槽按运行规则降级并定期复探。政策门禁核对当前激活编号、实装身份、参数、有效期及账户范围。两个端口的回执见 `web-ready.json`，模型预检见 `worker-preflight.json`，最终状态及政策差异见 `release-state.json`。全部就绪后轮替备份和镜像，保留最近三份发布备份、相应证据及当前与两级回退镜像，明细见 `manifest.json`。最后比对各宿主已安装的 Skill 副本，与仓库不一致时警告并列出路径，按[宿主客户端手册](ops/clients/README.md)重装。

政策身份变化时，发布工具按常设授权从目标身份、原参数和前驱激活编号生成激活意图，记录主体 `local:deploy`。也可用 `--approval <文件>` 指定当前用户持有的 0600 JSON，四个字段为 `identity`、`expected_id`、`request_id`、`reason`。本机政策操作无须令牌。激活回执丢失时，沿用原 `request_id` 与 `expected_id`。生产政策门禁要求已有可核对的有效激活，仅从未启用政策的纯研究实例可指定 `--policy-not-applicable`。预览目标镜像、前驱、参数与身份差异用以下只读计划，配置变更时同样追加 `--allow-config`。

```bash
uv run python -m a_share_research.deploy "$release_code" "<新的私有计划目录>" --plan-policy
```

### 回退

同一拓扑用固定发布入口重新发布目标提交的镜像。迁移已开始时，须先核对库版本再恢复旧服务。新容器启动、就绪或政策门禁失败时，发布工具停止已切换的新服务，保留发布前备份。

跨 S4 回退按以下顺序恢复（在 S3 移出两级回退窗口前，保留 `.env.pre-s4`、`.env.web`、`.env.tools`、`owner.json`、`stock.conf.pre-s4.bak` 及原 pi 版本目录）。

1. 先停止已启动的新 Web 和两槽 worker，释放 8621 并停止写入。以前向提交恢复 S3 的 `compose.yaml`、`deploy.py` 和旧环境文件。若容器已替换，以旧 `web`、`worker` 的 `rollback-<code>` 镜像及原 pi 版本重建 Web 和两个 worker，暂缓启动。
2. 若 schema 仍为原版本且仅清除了代理摘要，对原先有效的 `web-owner-proxy` 使用旧 `.env.web` 中 `ASHARE_TOOLS_TOKEN` 的 SHA-256 定向恢复原 grant 的 `token_hash`，保留其 `revoked_at` 和其他账本写入。如数据库升级导致旧镜像不兼容，由所有者确认备份后写入的处理，再恢复发布前备份、恢复 WAL 并核对序列与引用。[恢复规则](ARCHITECTURE.md#数据层与迁移治理)
3. 若已切换宿主 Nginx，恢复原 `stock.conf` 的 `/mcp` 上游与上传上限，`nginx -t` 通过后 reload。启动原服务，并 `docker start a-share-research-tools` 后用旧容器的 `resume` 恢复受理。若已移除旧 tools，由恢复后的旧配置重建。核对旧 `/ready` 及网页账户写入。

跨 S3 进一步回退时先停止并移除 `a-share-research-worker-fast`，以前向提交恢复单 worker 的 `compose.yaml` 与 `deploy.py`（去掉 `--lane` 和 `worker-fast`），带 `--allow-config` 重新发布。

### 服务端与宿主客户端同步顺序

先发布服务端，再核对同版本 MCP CLI、旧待查请求与 Hermes 专属 PAT，最后同步 helper 和调用方脚本。`python3 ops/hermes/install.py --apply` 从已提交版本同步，`--check` 只读核对安装。宿主待查请求的恢复与调度见 [Hermes 手册](ops/hermes/README.md)。
