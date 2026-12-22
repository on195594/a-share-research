# a-share-research

单一所有者的 A 股收盘决策工具：用公开证据研究公司，结合账本和生效政策提出资金方案，事后核对结果。**不自动交易。**

- 开发：[铁律与授权](AGENTS.md) · [系统架构](ARCHITECTURE.md) · [演进路线](ARCHITECTURE.md#演进路线) · [产品目标](DESIGN.md) · [Web 主交互设计](DESIGN.md#web-主交互设计)
- 业务：[研究与披露](docs/research.md) · [候选、开仓与记分](docs/judgment-validation.md) · [投资政策](a_share_research/policy/RULES.md)
- 使用：[客户端 Skill](skill/a-share/SKILL.md) · [接入、发布与恢复](docs/operations.md)

## 本地检查

Python ≥3.13，根目录执行 `uv sync --frozen`。[Makefile](Makefile) 串行、隔离测试数据，首次由 uvx 获取固定版本工具。

| 改动 | 验证 |
|---|---|
| 局部 | `make check test TESTS=tests/test_service_delivery.py`，替换为受影响测试。含 Ruff、ty、分层检查；ty 排除项只减不增。 |
| 跨模块或高影响 | `make check test` 跑全量 Python 测试。权限变更测拒绝。 |
| 研究协议或 runner | 加 `make research`（含 Node 24 与 `tsc`，先装 `agent-runner/` 依赖），按需做隔离真实回归。 |
| 二检准入 | 加 `make test TESTS='tests/test_capital_decide.py -k zijin_confirmation'`。 |
| `policy/` | 加 `make policy`，确认真实样本未跳过（`POLICY_SAMPLES`）。规则变化同步 [RULES](a_share_research/policy/RULES.md) 和 [guide](a_share_research/policy/guide/)。 |
| 迁移或依赖 | 只在 [POST_BASELINE_MIGRATIONS](a_share_research/db.py) 末尾追加迁移，不改基线 schema；在隔离生产副本预演 `migrate` 与 `integrity`。依赖用 `uv add/remove`，审查生产和镜像影响，提交锁文件。 |

## 本地运行

用干净的独立 shell。**非生产进程必须显式隔离 `DATA_DIR`，严禁指向 `/home/lin/a-share-research-data` 或给开发 Web 加载生产 `.env`。** [配置示例](.env.example)。

```bash
set -e
umask 077
work=$(mktemp -d)
export UV_NO_ENV_FILE=1 DATA_DIR="$work/data" EVAL_REPORT_DIR="$work/eval"
export PUBLIC_BASE_URL=http://127.0.0.1:8610 DEV_LOGIN=1 REPORT_RC_DAILY_BUDGET=0
export SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uv run python -m a_share_research.db migrate
uv run uvicorn a_share_research.web:app --host 127.0.0.1 --port 8610
```

- Web 受理异步任务。另开进程沿用同组变量：`uv run python -m a_share_research.worker --lane slow`（研究）或 `--lane fast`（资金与[持仓分析](ARCHITECTURE.md#独立持仓分析)）。模型与披露取证另需 pi 登录、Node 24（先在 `agent-runner/` 跑 `npm ci --ignore-scripts`）、`pdftotext`、`poppler-data`。单股用 `uv run python -m a_share_research.research 600519`，省略代码会跑整个付费评估集。
- 先查[资源](AGENTS.md#验证与交付)和 [pi 凭据隔离](docs/operations.md#模型配置)。行情令牌按需单独注入。实时行情或复制行情缓存避开盘中与 [Hermes 时段](docs/operations.md#hermes-定时任务)。非专测关闭卖方预测预算；`TUSHARE_CACHE=0` 不关闭预算或冷却。
- 运行中生产库只用[在线备份](docs/operations.md#巡检与备份)，禁止直接复制。非归档报告留在会话目录。停机后只清本次副本，保留 `~/.local/share/a-share-research-evaluations/` 下的 `deploy-*`、`policy-samples/`、`eval-reports/` 与归档基线。

## 能力试跑

改了某项能力的指令、工具说明或模型，先在隔离副本里真实跑一次：

```bash
nice -n 15 uv run python scripts/trial.py research 600519
nice -n 15 uv run python scripts/trial.py capital --models /absolute/private/models.json
```

另有 `portfolio` 与 `announcement`。[脚本](scripts/trial.py)自行在线备份来源库、建全新目录并沿用线上模型档，只读来源；资金任务会先移除副本里当日已有的决定。`research`、`capital`、`portfolio` 需单独注入 `TUSHARE_TOKEN`。结果、用量和能力包版本写入 `trial.json`。先按上节查资源。这是冒烟，不是[能力对照](docs/judgment-validation.md#能力对照)。

## 本地复盘

沿用上述私有目录和同版本隔离库。下列命令不取行情；其他[记分模式](docs/judgment-validation.md#判断记分与稳定性)可能联网。

```bash
uv run python scripts/judgment_scoring_offline.py --database "$DATA_DIR/app.db" --forecasts --frozen --html "$work/review.html"
uv run python scripts/stability.py --db "$DATA_DIR/app.db"
uv run python scripts/judgment_scoring_offline.py --database "$DATA_DIR/app.db" --capital-review --json "$work/close.json"
```
