# a-share-research

所有者在 Web 上提交 A 股公司和问题，阅读带原文出处的研究报告、跟踪判断，并用券商凭证核对账户。外部 Agent、CLI 和 Hermes 通过 MCP 访问同一服务。真实交易和投资政策由所有者决定。[产品说明](PRODUCT.md) · [系统架构](ARCHITECTURE.md) · [开发规则](AGENTS.md) · [实施计划](docs/implementation-plan.md)

## 项目目录

| 路径 | 职责 |
|---|---|
| `a_share_research/` | Web/鉴权、资金决定、研究复核、初筛记分与运维主代码（逐模块归属见[系统架构](ARCHITECTURE.md#能力与状态归属)），及 `core/`、`account/`、`policy/`、`tools/` 子包（[Provider 接口](a_share_research/core/PROVIDERS.md)、[工具手册](a_share_research/tools/README.md)）。 |
| `agent-runner/` | worker 的 Node 24 TypeScript 子进程，经宿主 pi 执行研究、复核、修补与资金决定。 |
| `method-cards/`、`skill/`、`scripts/` | 精简方法卡运行目录、外部 Agent Skill（`skill/a-share/SKILL.md`）、本机 MCP 客户端（`scripts/ashare.py`）与稳定性脚本（`scripts/stability.py`）。 |
| `compose.yaml`、`ops/` | 三服务单镜像部署配置，以及[宿主客户端与 Hermes 手册](ops/README.md)。 |
| `docs/`、`tests/` | [研究规范](docs/research.md)、[候选初筛与判断验证](docs/judgment-validation.md)、[实施计划](docs/implementation-plan.md)与回归测试（[测试说明](tests/README.md)）。 |

## 运行

准备 Python ≥3.13、uv、Node.js 24、本机 pi、`pdftotext` 和 `poppler-data`，从仓库根目录执行 `uv sync`。按 [.env.example](.env.example) 准备权限为 `0600` 的 `.env`（供 Web 与两槽共用），填写行情凭据、pi 配置、`PUBLIC_BASE_URL`、≥32 字符 `SESSION_SECRET` 及 GitHub 登录配置（`GITHUB_CLIENT_ID`、`GITHUB_CLIENT_SECRET`、`GITHUB_USER_ID`）。本机开发可设 `PUBLIC_BASE_URL=http://127.0.0.1:8610` 与 `DEV_LOGIN=1`。`DATA_DIR` 默认 `./data`，开发与验收使用独立目录。

空库、旧库或恢复副本须先显式迁移，再分别在三个终端启动 Web（同端口提供页面、OAuth 与 `/mcp`）、慢槽与快槽，或直接发起研究：

```bash
uv run --env-file .env python -m a_share_research.db migrate
uv run --env-file .env uvicorn a_share_research.web:app --port 8610
uv run --env-file .env python -m a_share_research.worker --lane slow
uv run --env-file .env python -m a_share_research.worker --lane fast
uv run --env-file .env python -m a_share_research.research 600519 --question '最新财报改变了什么？'
```

内置[模型配置档](a_share_research/model_profile.json)随代码发布（定义 `roles`、`role_for`、`limits` 与 `rationale`）。运行期可用 `DATA_DIR/models.json` 热覆写 `author` 和/或 `reviewer`（删除恢复默认），两槽在下一条任务生效（在途任务沿用启动冻结配置；写法有误或缺凭据时模型任务留队、非模型任务照常执行并每 5 分钟复探）。建议先写临时文件离线预检再 `mv` 原子替换：

```json
{
  "author": {"provider": "openai-codex", "model": "gpt-6.2-sol", "reasoning": "high", "max_tokens": 48000}
}
```

```bash
uv run --env-file .env python -m a_share_research.model_profile
uv run --env-file .env python -m a_share_research.model_profile --check --file /tmp/models.next.json
mv /tmp/models.next.json "$DATA_DIR/models.json"
# 线上容器内预检候选文件（放在挂载的 /data 目录下）或复核已生效配置：
docker exec a-share-research-worker python -m a_share_research.model_profile --check --file /data/models.next.json
mv /home/lin/a-share-research-data/models.next.json /home/lin/a-share-research-data/models.json
```

初筛历史行情与财报复用 `DATA_DIR/tushare_cache.db`；设 `TUSHARE_CACHE=0` 旁路该库直接重查上游（不刷新已有条目）。

### 浏览器验收会话

开发验收使用本机实例的 `.env`、`PUBLIC_BASE_URL` 和开发数据副本。签发短期 `0600` 会话文件传给 Playwright `storageState`，以桌面和手机尺寸核对登录、首屏、报告阅读及绑定账本的凭证上传、入账回执与 `/account/nav`；验收后在页面退出并删除临时会话文件：

```bash
release_browser_dir=$(mktemp -d /tmp/a-share-browser.XXXXXX)
uv run --env-file .env python -m a_share_research.login_token \
  --minutes 15 --storage-state "$release_browser_dir/state.json"
```

## Web 与 MCP 接入

在 Web `/connections` 复制 MCP 地址、登记 OAuth 回调、管理授权并下载 `a-share` Skill；支持 OAuth 的网页客户端连接 `https://stock.keyi.win/mcp` 登录授权。生效政策身份、参数与范围在 `/policy` 查看，登记与切换见[本地政策命令](a_share_research/tools/README.md#政策登记与切换)。

从 `/portfolio/overview` 进入账户操作：先在 `/account/evidence` 上传原图或交割单（≤20 MiB），再到 `/account/ledger/new` 提交成交与期末快照并核对回执（结果未知先查最近回执再用原号与原内容恢复）；`/account/nav` 逐日显示单位净值及相对中证 800 全收益的超额。

本机宿主使用原生 HTTP MCP，在持有实例数据目录的宿主为各客户端签发独立 PAT（仅显示一次明文）或管理网页审计主体 `web-owner-proxy`（`enable`/`disable` 启停、`strip-token` 清旧 Bearer 摘要）：

```bash
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys create CLIENT
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys list
DATA_DIR=/path/to/data uv run python -m a_share_research.api_keys revoke 授权编号
uv run --env-file .env python -m a_share_research.api_keys web-proxy enable
```

`ashare` 读取私有配置 `~/.config/ashare/client.json`（可用 `--config` 指定），安装与退出码见[宿主与 Hermes 手册](ops/README.md#cli-与退出码)，业务参数见[工具手册](a_share_research/tools/README.md)：

```bash
ashare tools
ashare call research_card --json '{"code":"600519"}'
```

## 运行身份与材料重放

运行身份、调用记录与方法卡目录见[系统架构](ARCHITECTURE.md#研究与模型调用)与[方法库](docs/research.md#方法库与评估集)。`--replay` 按原任务编号复用哈希匹配的材料重新成文与复核；单股 CLI 结束时输出调用报表到 `~/.local/share/a-share-research-evaluations/eval-reports/`（可用 `EVAL_REPORT_DIR` 覆盖）。

```bash
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.db migrate
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.research
DATA_DIR=/tmp/research-eval uv run --env-file .env python -m a_share_research.research --replay 1
uv run python -m a_share_research.research_mcp --replay 1   # stdio 只读加载供开发 MCP 调试
DATA_DIR=/path/to/data uv run python -m a_share_research.eval_report RUN_ID ...
```

只读完整性巡检有问题时以 1 退出；正式备份与恢复须用尚不存在的目标目录（默认包含同目录 `pdf/` 与 `account-evidence/`，可用 `--pdf-directory`/`--evidence-directory` 指定）。备份快照使用 DELETE 模式，恢复后须在切换数据前执行目标版本的 `migrate` 切回 WAL 并核对高水位与引用（[数据层治理](ARCHITECTURE.md#数据层与迁移治理)）：

```bash
docker exec a-share-research-worker python -m a_share_research.integrity
uv run python -m a_share_research.backup create /absolute/data/app.db /absolute/private/new-backup
uv run python -m a_share_research.backup verify /absolute/private/new-backup
uv run python -m a_share_research.backup restore /absolute/private/new-backup /absolute/private/new-recovery
uv run python -m a_share_research.db migrate --database /absolute/private/new-recovery/app.db
```

## 候选初筛

网页“候选初筛”与 MCP `research_batch_monthly_request` 提交月度批次，规则见[候选初筛与判断验证](docs/judgment-validation.md#候选初筛与机械月批)。单独初筛或执行确定性回测（复用输出目录接口缓存，完整重取须换新目录并设 `TUSHARE_CACHE=0`）：

```bash
uv run --env-file .env python -m a_share_research.screening
uv run --env-file .env python -m a_share_research.backtest --out DIR --start 201601 --end 202510
```

### 判断记分

`validation` 只读打开 `--database`（临时 `DATA_DIR` 存行情缓存）：默认事后超额，`--forecasts` 评预测，`--stances` 看立场与等待代价，`--hypotheses` 查避坑与速度，`--agenda` 看议程统计；`--forecasts --frozen` 只读冻结数据不联网。稳定性脚本支持自然重跑与 `--runs` 主动实验，见[判断验证](docs/judgment-validation.md)。

```bash
score_dir=$(mktemp -d)
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.validation --database /path/to/app.db --stances
uv run python -m a_share_research.validation --database /path/to/app.db --forecasts --frozen --html review.html --json review.json
uv run python scripts/stability.py --db /path/to/app.db
```

### 卖方覆盖补取与区间诊断

```bash
docker exec a-share-research-worker python -m a_share_research.consensus_backfill
DATA_DIR="$score_dir" uv run --env-file .env python -m a_share_research.zones --database /path/to/app.db
```

## 部署

`web`、`worker`（慢槽）与 `worker-fast`（快槽）共用同一镜像 `a-share-research-web:<commit>`、`.env` 与 `DATA_DIR`（默认 `/home/lin/a-share-research-data`），镜像 `/method-cards` 来自构建提交。生产基线见[当前部署](docs/implementation-plan.md#当前部署)。

- `web` 监听 8620（提供页面、OAuth 与 `/mcp`），宿主映射 `127.0.0.1:8620:8620` 与 `127.0.0.1:8621:8620`（两端口 `/ready` 查同一进程，本机 cron 沿用 8621）。只有两槽 worker 挂载宿主 `~/.pi`（`.env` 设 `PI_AGENT_DIR=/home/lin/.pi/agent`）；`PI_RUNTIME` 留空跟随 `current-version`，仅排查回归时临时指向固定版本。
- `PUBLIC_BASE_URL=https://stock.keyi.win`。Nginx 经 `nginx-network` 将精确 `location = /mcp` 转至 `http://a-share-research-web:8620`（保留路径、公网 Host、Authorization 与 `28m` 请求体上限）；精确 `location = /account/evidence` 沿用 `location /` 的代理配置并将 `client_max_body_size` 设为 `28m`。

### 发布与政策激活

按[开发规则](AGENTS.md#验证与交付)验证后，在与 `origin/main` 同步的 `HEAD` 上从仓库根目录执行固定入口（改 `compose.yaml`、`.env` 等配置或门禁参数加 `--allow-config`；仅在所有者当次明确授权放行待入场 `step` 为空冻结批次时加 `--allow-frozen-entry`）：

```bash
set -o pipefail
release_code=$(git rev-parse --short HEAD)
git archive "$release_code" | docker build --build-arg GIT_COMMIT=$(git rev-parse HEAD) -t "a-share-research-web:$release_code" -
uv run python -m a_share_research.deploy "$release_code" \
  "$HOME/.local/share/a-share-research-evaluations/deploy-$release_code-$(date +%Y%m%d-%H%M%S)"
```

1. **预检与冻结保护**：检查空闲、冻结政策计划并用目标镜像与 `.env` 预检 Web 配置。生产到目标提交改动 `deploy.ENTRY_PATHS` 或配置时拦截仅待入场冻结批次（取不到生产提交同拦）；`step='entry'` 与其他在途任务一律拦截。结果写入 `release-state.json` 的 `frozen_batches_held` 与 `allow_frozen_entry`。
2. **停服与备份**：停下现有服务复查空闲后备份 SQLite 与原始证据，为旧镜像打 `rollback-<code>` 标签（任一步失败则重启原容器）。
3. **迁移与启服**：目标镜像执行 `python -m a_share_research.db migrate` 后启动三容器，保留已撤销网页主体停用状态。
4. **验收与轮替**：核对 8620/8621 `/ready`（`web-ready.json`）、两槽运行状态、慢槽离线模型预检（`worker-preflight.json`，失败则降级复探）与政策门禁（`release-state.json`），全部就绪后轮替保留最近三份发布备份及当前加两级回退镜像（`manifest.json`）。

政策身份变化时工具按常设授权以 `local:deploy` 沿用原参数与前驱激活编号生成激活意图（也可用 `--approval <0600 JSON>` 指定 `identity`、`expected_id`、`request_id`、`reason`；激活回执丢失按原号重提；纯研究实例传 `--policy-not-applicable`）。只读预览政策差异与计划：

```bash
uv run python -m a_share_research.deploy "$release_code" "<新的私有计划目录>" --plan-policy
```

### 回退

同一拓扑用固定发布入口重新发布目标提交镜像；迁移已开始须先核对库版本。新服务启动、就绪或政策门禁失败时，工具停止新服务并保留发布前备份。

### 服务端与宿主客户端同步顺序

先发布服务端，再核对同版本 MCP CLI 与 Hermes 专属 PAT，最后同步宿主脚本（与镜像发布分开执行，见[宿主与 Hermes 手册](ops/README.md#hermes-定时任务与安装)）：

```bash
python3 ops/hermes/install.py --apply
python3 ops/hermes/install.py --check
```
