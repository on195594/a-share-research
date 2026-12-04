# 测试目录

## 组织

`test_*.py` 按能力组织。`data/` 保存真实采集的财务、行情、报告、公告等回归输入。`support/` 提供共享构造器和装载器，覆盖报告、立场、接续与跨页数字引文核验（`reports.py`、`stance.py`、`continuation.py`、`delivery.py`、`split_numbers.py`），财务、估值、行情、初筛与扫描（`financials.py`、`valuation.py`、`market_replay.py`、`scans.py`），账户与持仓（`accounts.py`、`positions.py`、`account_analysis.py`），政策与监控评估（`policy.py`、`policy_replay.py`、`evaluations.py`），完整性与备份（`backup.py`），以及 Web、MCP、Hermes 与模板渲染（`web.py`、`mcp.py`、`hermes.py`、`templates.py`）。修改用例输入前先复制公共样本。

`conftest.py` 隔离数据与缓存，提供本地 Web、HTTP 服务及 pi 环境 fixture；需要新库的用例先显式迁移再打开。政策 v0 用例都隔离本进程与子进程的数据库路径，`isolated_cache_database` 按需提供已迁移的临时库路径，写结构样本用 `policy_conn`；生产采集连接只读。HTTP 用例在同一 Web 应用上覆盖网页和 `/mcp`（Compose 验收同时核对 8620/8621 映射与 `/ready`）。依赖真实 pi 的用例在缺少环境时跳过；付费模型用例另需 `PI_LIVE_TEST=1`。

披露扫描回放默认走生产的 `scans.scan_scope`。需要限定公司时，从已迁移的空库 `scan_db` 开始，只加载该场景所需的订阅、报告、持仓或批次；不要全局替换扫描范围。

## 验证范围

在仓库根目录按受影响入口靶向运行（例如 `nice -n 15 uv run pytest -x -q tests/test_account_ledger.py`）：

| 能力 | 代表入口 |
|---|---|
| 模块分层、行情网关与导入边界 | `test_layering.py` |
| 数据源、公告、行情与财务 | `core/`、`test_announcements.py`、`test_financial_series.py`、`test_price.py` |
| 研究工具、引文、成文与复核 | `test_research_tools.py`、`test_research_mcp.py`、`test_check.py`、`test_report.py`、`test_review_evidence.py`、`test_continuation.py` |
| 初筛、年度批次与判断记分 | `test_screening.py`、`test_annual_batch.py`、`test_scheduled_annual.py`、`test_event_discovery.py`、`test_backtest.py`、`test_validation.py`、`test_judgment_contract.py`、`test_stability.py` |
| 资金决定、账户与政策 | `test_capital_snapshot.py`、`test_capital_recommendations.py`、`test_capital_decide.py`、`test_capital_simulation.py`、`test_overview.py`、`test_account_evidence.py`、`test_account_ledger.py`、`test_account_reconciliation.py`、`test_account_nav.py`、`test_policy_ledger_monitor.py`、`policy_v0/` |
| Web、MCP 与客户端 | `test_web_reading.py`、`test_web_candidates.py`、`test_web_account_forms.py`、`test_web_oauth.py`、`test_api_keys.py`、`test_service_http.py`、`test_tools_service.py`、`test_tools_remote_mcp.py`、`test_tools_cli.py` |
| 数据库、完整性、发布与宿主 | `test_db.py`、`test_model_profile.py`、`test_worker_recovery.py`、`test_sources.py`、`test_integrity.py`、`test_deploy.py`、`test_deploy_tools.py`、`test_deploy_policy.py`、`test_policy_registry.py`、`test_ops_hermes.py` |

`test_policy_samples.py` 重放真实政策评估，只在改动 `a_share_research/policy/` 时运行；样本含真实持仓，存放在私有证据目录 `~/.local/share/a-share-research-evaluations/policy-samples/`（可用 `POLICY_SAMPLES` 指定），不进仓库。

跨模块离线回归运行 `nice -n 15 uv run pytest -x -q tests`（已有环境可加 `--no-sync --offline`）；`agent-runner` 用 `node --test 'agent-runner/tests/*.test.ts'`。各类变更验证与交付标准见[验证与交付](../AGENTS.md#验证与交付)。

## 清理边界

可清理 `__pycache__/`、`.pytest_cache/`、`.ruff_cache/`。保留 `tests/data/` 真实样本、运行数据库、环境文件与仓库外评估证据。
