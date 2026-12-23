# a-share-research

单一所有者的 A 股收盘决策工具：用公开证据研究公司，结合账本和生效政策提出资金方案，事后核对结果。**不自动交易。**

- 开发：[铁律与授权](AGENTS.md) · [系统架构](ARCHITECTURE.md) · [产品与界面](DESIGN.md)
- 业务：[研究与披露](docs/research.md) · [候选、开仓与记分](docs/judgment-validation.md) · [投资政策](a_share_research/policy/RULES.md)
- 使用：[客户端 Skill](skill/a-share/SKILL.md) · [接入、发布与恢复](docs/operations.md)

## 本地检查

Python ≥3.13，根目录执行 `uv sync --frozen`。[Makefile](Makefile) 串行运行并隔离测试数据。

| 改动 | 验证 |
|---|---|
| 局部 | `make check test TESTS=tests/test_service_delivery.py`，换成受影响的测试 |
| 跨模块或高影响 | `make check test` 全量；权限变更测拒绝 |
| 研究协议或 runner | 加 `make research`，需 Node 24，先在 `agent-runner/` 跑 `npm ci --ignore-scripts` |
| `policy/` | 加 `make policy`，确认真实样本未跳过；规则变化同步 [RULES](a_share_research/policy/RULES.md) 和 [guide](a_share_research/policy/guide/) |
| 迁移 | 只在 [POST_BASELINE_MIGRATIONS](a_share_research/db.py) 末尾追加，在隔离的生产副本预演 `migrate` 与 `integrity` |
| 依赖 | 用 `uv add/remove`，审查镜像影响，提交锁文件 |

ty 排除项只减不增。

## 本地运行

用干净的独立 shell。**非生产进程必须显式隔离 `DATA_DIR`，严禁指向 `/home/lin/a-share-research-data` 或给开发 Web 加载生产 `.env`。**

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

- 异步任务另开进程，沿用同组变量：`uv run python -m a_share_research.worker --lane slow`（研究）或 `--lane fast`（资金与持仓分析）。模型与披露取证另需 pi 登录、Node 24、`pdftotext`、`poppler-data`。
- 单股研究用 `uv run python -m a_share_research.research 600519`。**省略代码会跑整个付费评估集。**
- 先查[资源](AGENTS.md#验证与交付)和 [pi 凭据](docs/operations.md#模型配置)。行情令牌按需单独注入。实时行情或复制行情缓存避开盘中与 [Hermes 时段](docs/operations.md#hermes-定时任务)。`TUSHARE_CACHE=0` 不关闭卖方预测预算或冷却。
- 运行中的生产库只用[在线备份](docs/operations.md#巡检与备份)，禁止直接复制。用完只清本次副本，保留 `~/.local/share/a-share-research-evaluations/` 下的 `deploy-*`、`policy-samples/`、`eval-reports/` 与归档基线。

## 能力试跑

改了某项能力的指令、工具说明或模型，先在隔离副本里真实跑一次。[脚本](scripts/trial.py)自行备份来源库并沿用线上模型档，来源只读：

```bash
nice -n 15 uv run python scripts/trial.py research 600519
nice -n 15 uv run python scripts/trial.py capital --models /absolute/private/models.json
```

另有 `portfolio` 与 `announcement`。除 `announcement` 外需单独注入 `TUSHARE_TOKEN`。这是冒烟，不是[能力对照](docs/judgment-validation.md#能力对照)。

复盘用[离线记分](scripts/judgment_scoring_offline.py)和[稳定性](scripts/stability.py)，用法见各自 `--help`，在隔离副本上运行。
