# a-share-research

单一所有者的 A 股投研与资本配置工具。独立选股估值，收盘后按真实账本和生效政策提案，分开检验建议与实盘。**不自动交易。**

[开发原则与授权](AGENTS.md) · [系统架构](ARCHITECTURE.md) · [产品与界面](DESIGN.md) · [预设判据](docs/judgment-validation.md) · [投资政策](a_share_research/policy/RULES.md) · [接入与运维](docs/operations.md)

## 本地检查

Python ≥3.13：根目录 `uv sync --frozen`。Node ≥24：`agent-runner/` 下 `npm ci --ignore-scripts`。

| 改动 | 验证 |
|---|---|
| 局部 | `make check test TESTS=tests/test_service_delivery.py`，替换测试路径 |
| 跨模块或高影响 | `make check test`，权限变更覆盖拒绝场景 |
| 研究协议或 runner | 追加 `research`，含 TypeScript 编译和跨进程测试 |
| `policy/` | 追加 `policy`，发布前核对 `make release-check` 列出的真实评估差异。规则变化同步 [RULES](a_share_research/policy/RULES.md) 和 [guide](a_share_research/policy/guide/) |
| 迁移 | 只在 [POST_BASELINE_MIGRATIONS](a_share_research/db.py) 末尾追加，在隔离的生产副本预演 `migrate` 与 `integrity` |
| 依赖 | 用 `uv add/remove`，审查镜像影响，提交锁文件 |

[全套检查](Makefile)：`make check test research policy`，串行隔离。`make check` 只查 Ruff、ty 和分层。ty 排除项只减不增。

## 本地运行

用干净 shell。**非生产进程必须单设 `DATA_DIR`，严禁指向 `/home/lin/a-share-research-data`。开发 Web 不得加载生产 `.env`。**

```bash
set -e
umask 077
work=$(mktemp -d)
export UV_NO_ENV_FILE=1 DATA_DIR="$work/data"
export PUBLIC_BASE_URL=http://127.0.0.1:8610 DEV_LOGIN=1 REPORT_RC_DAILY_BUDGET=0
export SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uv run python -m a_share_research.db migrate
uv run uvicorn a_share_research.web:app --host 127.0.0.1 --port 8610
```

- 同组变量另启 [worker](ARCHITECTURE.md)：`uv run python -m a_share_research.worker --lane slow` 或 `--lane fast`。披露取证需 `pdftotext` 和 `poppler-data`。
- 付费前核对[并发上限](AGENTS.md#验证与交付)、[Pi 凭据](docs/operations.md#模型配置)和行情令牌。盘中也可试跑。`TUSHARE_CACHE=0` 不关闭卖方预测预算或冷却。
- 直接研究须指定股票：`nice -n 15 uv run python -m a_share_research.research 600519`。运行中的生产库只用[在线备份](docs/operations.md#巡检与备份)。

## 能力试跑

改指令、工具说明或模型后，用[试跑脚本](scripts/trial.py)在副本实测。来源默认线上库及同目录模型档（只读），可用 `--database`、`--models` 指定。`capital` 另需来源目录的行业映射，备份不含此文件。

```bash
nice -n 15 uv run python scripts/trial.py research 600519
nice -n 15 uv run python scripts/trial.py capital --models /absolute/private/models.json
```

另支持 `portfolio` 和 `announcement`，仅后者无需 `TUSHARE_TOKEN`。按[能力对照](docs/judgment-validation.md#能力对照)验收。试跑目录 `~/.local/share/a-share-research-evaluations/` 可随时清理；长期记录放生产数据目录的 `records/`，纳入机外备份。
