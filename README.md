# a-share-research

单一所有者的 A 股收盘决策工具。研究公司，结合账本和生效政策提出资金方案，事后核验结果。**不自动交易。**

[铁律与授权](AGENTS.md) · [系统架构](ARCHITECTURE.md) · [产品与界面](DESIGN.md) · [预设判据](docs/judgment-validation.md) · [投资政策](a_share_research/policy/RULES.md) · [接入与运维](docs/operations.md)

## 本地检查

Python ≥3.13，根目录执行 `uv sync --frozen`。runner 需要 Node ≥24，在 `agent-runner/` 执行 `npm ci --ignore-scripts`。

| 改动 | 验证 |
|---|---|
| 局部 | `make check test TESTS=tests/test_service_delivery.py`，替换测试路径 |
| 跨模块或高影响 | `make check test`，权限变更覆盖拒绝场景 |
| 研究协议或 runner | 追加 `research`，含 TypeScript 编译和跨进程测试 |
| `policy/` | 追加 `policy`，要求真实样本。规则变化同步 [RULES](a_share_research/policy/RULES.md) 和 [guide](a_share_research/policy/guide/) |
| 迁移 | 只在 [POST_BASELINE_MIGRATIONS](a_share_research/db.py) 末尾追加，在隔离的生产副本预演 `migrate` 与 `integrity` |
| 依赖 | 用 `uv add/remove`，审查镜像影响，提交锁文件 |

[检查](Makefile)串行隔离执行，可合并为 `make check test research policy`。ty 排除项只减不增。

## 本地运行

用干净 shell。**非生产进程必须单设 `DATA_DIR`，严禁指向 `/home/lin/a-share-research-data`。开发 Web 不得加载生产 `.env`。**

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

- 另开进程沿用同组变量，按[任务分工](ARCHITECTURE.md)运行 `uv run python -m a_share_research.worker --lane slow` 或改用 `--lane fast`。披露取证需 `pdftotext` 和 `poppler-data`。
- 单股研究用 `uv run python -m a_share_research.research 600519`。**省略代码会跑整个付费评估集。**
- 先查[资源](AGENTS.md#验证与交付)和 [Pi 凭据](docs/operations.md#模型配置)。按需注入行情令牌。实时取数和复制缓存避开盘中及 [Hermes 时段](docs/operations.md#hermes-定时任务)，以免与止损检查争用行情接口和 CPU。例外：盘中可跑单份研究试跑，一次一份，在一次止损检查完成后启动，赶在下一个 15 分钟整点前结束；多份对照仍等午休或收盘后。`TUSHARE_CACHE=0` 不关闭卖方预测预算或冷却。
- 生产库运行中只用[在线备份](docs/operations.md#巡检与备份)。只清本次副本，保留 `~/.local/share/a-share-research-evaluations/` 下的 `deploy-*`、`policy-samples/`、`eval-reports/` 与归档基线。

## 能力试跑

改指令、工具说明或模型后用[试跑脚本](scripts/trial.py)实测。只读来源库，在副本运行。默认沿用生产库及其模型档，可用 `--database` 和 `--models` 指定。

```bash
nice -n 15 uv run python scripts/trial.py research 600519
nice -n 15 uv run python scripts/trial.py capital --models /absolute/private/models.json
```

另支持 `portfolio` 和 `announcement`。除 `announcement` 外须注入 `TUSHARE_TOKEN`。评估效果见[能力对照](docs/judgment-validation.md#能力对照)。
