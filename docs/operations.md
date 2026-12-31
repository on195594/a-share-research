# 接入与运维

先核[授权](../AGENTS.md#授权)、实例和 `DATA_DIR`，仓库根目录设 `umask 077`。生产只用主工作区和干净 shell，不继承[开发环境](../README.md#本地运行)。

## 服务与凭据

生产站点为 `https://stock.keyi.win`。`/health` 查存活，`/ready` 查 schema、WAL 和旧凭据。Host/Origin 错误查 `PUBLIC_BASE_URL`。Nginx 和应用对 `/mcp` 请求体均限 28 MiB。

每个宿主单独使用 OAuth（所有者在 `/connections` 授权）或 PAT。用 `list` 查 PAT 编号，轮换前核对在途回执，用 `revoke ID` 撤销。

```bash
uv run python -m a_share_research.api_keys create CLIENT --output-file /absolute/private/client.pat
```

### 宿主客户端

使用规则随工具描述下发。HTTP 客户端引用 `ASHARE_{HOST}_ASSISTANT_TOKEN`，AGY 用插件变量。工具定义变化后，在 Hermes 执行 `/reload mcp now` 或空闲时 `hermes gateway restart`。

```json
{"mcpServers": {"ashare": {"type": "http", "url": "https://stock.keyi.win/mcp",
  "headers": {"Authorization": "Bearer ${ASHARE_CLAUDE_ASSISTANT_TOKEN}"}}}}
```

- 把 [CLI](../scripts/ashare.py) 装到 `~/.local/bin/ashare`（0700），更新时避开[定时窗口](#hermes-定时任务)原子替换。
- `~/.config/ashare/client.json`（0600）填 HTTPS `url` 和 `token`。Hermes 用 `hermes-assistant.json`，cron 可加 `connect` 指向 `http://127.0.0.1:8621`。
- 用 `ashare call research_card --json '{"code":"600519"}'` 验权。退出码 22 表示结果未知，先查回执，只用原身份、原键和原内容重试。

## 账户与政策

- **入账**按写入工具的说明，以 `posted` 为准，更正用作废后重提。
- **发布不切换政策。** 仅所有者本人可用 `/policy` 或 `uv run python -m a_share_research.policy.registry` 激活。用 `register --parameters` 取身份，`current` 核激活号（首次为空取 0），`activate` 指定身份、`--expected-id`、`--request-id` 和 `--reason`。参数文件归本人且仅本人可读。

## 模型配置

在线 OAuth 共用宿主 `PI_AGENT_DIR`（默认 `~/.pi/agent`）和 Pi 文件锁。**禁止复制 `auth.json` 后联网运行**，刷新一次性令牌会令宿主失效。独立静态 key 可用空 0700 目录。

[默认模型档](../a_share_research/model_profile.json)随镜像发布，`announcement_label` 默认跟随 `author`。网页设置和 CLI 共用 `DATA_DIR/models.json`。**CLI 整份替换**：候选文件须含保留项，置于 worker 可读的私有非生效路径。先预览，核对后应用（会再预检）：

```bash
docker compose exec -T worker python -m a_share_research.model_profile --file /data/candidate.json
docker compose exec -T worker python -m a_share_research.runner_process --apply /data/candidate.json
```

研究运行中或待恢复、扫描或快槽运行中均不能切换。撤销覆写恢复默认。替换、撤销前自动备份已有覆写，回切用 `models-backup-*.json` 走同一入口。

**升级 Pi**：runner 与宿主共用凭据和模型目录缓存，宿主跨大版本后尽快同步。读更新说明，在 `agent-runner/` 用 `npm install --ignore-scripts --save-exact` 将[全部 Pi 包](../agent-runner/package.json)锁到同一版本，按[研究协议](../README.md#本地检查)验证。无运行中或待恢复的研究时[发布](#生产发布)，中断研究不跨版本恢复。

## 快槽接单开关

```bash
docker compose exec -T worker-fast python -m a_share_research.worker --pause portfolio   # 或 capital；--resume 恢复
```

只停新受理和失败重试，不中断在途。停收且无在途即排空。

## 巡检与备份

外部 MCP 同时记录 `mcp_call` 和 `DATA_DIR/mcp-calls/YYYY-MM.jsonl`（上海时间，目录 0700、文件 0600，不自动清理），不记参数、账户数据或凭据。落盘失败只告警，不影响工具回执。按工具和凭据编号统计：

```bash
jq -s 'group_by([.tool, .key_id]) | map({tool: .[0].tool, key_id: .[0].key_id, calls: length, errors: map(select(.code != "ok")) | length, avg_bytes: ((map(.bytes) | add) / length | round)})' "$DATA_DIR"/mcp-calls/*.jsonl
```

备份用全新目录，不含 `sessions/`。同文件系统内原件共用硬链接，**严禁原地改写**；外存复制整个目录。

**机外备份**：`ashare-backup.timer` 每日通过 `~/.config/ashare-backup/backup.sh` 把生产快照、`records/` 和 durable 数据库加密存到另两台机器，失败发 Telegram。用 `restic restore latest` 取回 `research/` 后按下文校验、恢复。

```bash
docker exec a-share-research-worker python -m a_share_research.integrity
uv run python -m a_share_research.backup create /absolute/data/app.db /absolute/private/new-backup
uv run python -m a_share_research.backup verify /absolute/private/new-backup
```

恢复**仅限同 schema、已校验备份、全新私有目录，生产恢复须逐次获批**：

```bash
set -e
uv run python -m a_share_research.backup restore /absolute/private/new-backup /absolute/private/new-recovery
uv run python -m a_share_research.db migrate --database /absolute/private/new-recovery/app.db
uv run python -m a_share_research.integrity --db /absolute/private/new-recovery/app.db --pdf-dir /absolute/private/new-recovery/pdf
```

## 生产发布

**启停前**核实 `.git/ashare-deploy.lock` 空闲、最新 `release-state.json`、三容器的 `GIT_COMMIT` 和 `State.Running`。回执 `code` 是目标，不是实际版本。重启 worker 前查 `deploy.idle` 和后台（`consensus_backfill`、`event_discovery`、`capital_scoring`）。日常维护仅限 `docker compose stop/start/restart`，禁止发布器外 `up`。部分存活先全停，转[故障恢复](#故障恢复)。

1. `git fetch origin main` 后用线上完整 SHA 执行 `make release-check BASE=<线上SHA>`，逐笔核对会一起上线的提交。
2. 改配置先私备 `.env`（0600），获准后发布加 `--allow-config`。待入场冻结批次拦截发布时，`--allow-frozen-entry` 每次另批。
3. 主线前进就重新核对并构建，不用回退绕过预检。

```bash
set -e -o pipefail
revision=$(git rev-parse HEAD)
test "$revision" = "$(git rev-parse origin/main)"
code=$(git rev-parse --short "$revision")
git archive "$revision" | docker build --build-arg GIT_COMMIT="$revision" -t "a-share-research-web:$code" -
git fetch origin main
uv run python -m a_share_research.deploy "$code" \
  "$HOME/a-share-research-data/records/deploy-$code-$(date +%Y%m%d-%H%M%S)"
```

以 `succeeded` 回执为准。[发布器](../a_share_research/deploy.py)保留最近 3 份 `backup-pre-*.bundle` 和两级回退镜像，只清理更旧的镜像标签。长期留存须提前外存。

**验收**：生产 shell 指定生产 `DATA_DIR` 和站点 `PUBLIC_BASE_URL`，执行 `uv run python scripts/readonly_web_check.py`，不用回环或开发登录。手工验收只签发 ≤15 分钟只读会话，不输出状态或 cookie，用完吊销；仅 GET/HEAD。

## 故障恢复

先做[启停检查](#生产发布)，对照 `manifest.json`、备份和 `PRAGMA user_version`。**全停不得直接推进新提交。**

下表 `deploy` 指 `uv run python -m a_share_research.deploy <目标短SHA> <全新私有回执目录>`。回退限 `origin/main` 历史祖先，按该版本 `succeeded` 回执核完整 SHA、镜像 ID 和短标签。

| 情况 | 恢复 |
|---|---|
| 同 schema 回退 | 在线或全停用 `deploy --rollback`，获准配置变更另加 `--allow-config` |
| 已跟踪 Compose 配置错误 | 推送 `git revert`。全停先用 `--rollback --allow-config` 恢复上一可用版本；在线后正常发布修复后的 HEAD |
| HEAD 的 `.env` 错误且全停 | 仅三容器均属 HEAD 时恢复私有备份，用 `deploy --recover-offline --allow-config` |
| schema 已升级 | 不能只换镜像。还原将丢失备份后写入，先获所有者授权，再按下节操作 |

### 跨版本回退

1. **只用目标旧版**对升级前兼容的 `backup-pre-*.bundle` 执行 `backup verify` 和 `backup restore`，恢复到全新私有目录。禁止用新版校验、恢复或迁移旧库。核实旧镜像标签与 ID，将 `old_image` 设为该镜像。隔离切回 WAL 并巡检：

   ```bash
   set -e
   old=(docker run --rm --network none --user 1000:1000 -v /absolute/private/new-recovery:/data -e DATA_DIR=/data "${old_image:?}" python -m)
   "${old[@]}" a_share_research.db migrate --database /data/app.db
   "${old[@]}" a_share_research.integrity --db /data/app.db --pdf-dir /data/pdf
   ```

2. **排空**：在线时 `docker compose stop -t 65 web` 停接单，现库通过 `deploy.idle` 后 `docker compose stop -t 30 worker worker-fast`，全停再查 `idle`。用 `SELECT name, seq FROM sqlite_sequence` 记录现库各自增表的高水位。确认恢复库包含保留账本引用的报告，新增引用先请所有者确认回退边界。
3. **防编号复用**：恢复库同一事务内对仍存在的各表绑定 `:name` 与现库 `:high_water`（未分配取 0）。核实每表恰一行且不低于原水位才提交，否则回滚。

   ```sql
   UPDATE sqlite_sequence SET seq = max(seq, :high_water) WHERE name = :name;
   INSERT INTO sqlite_sequence(name, seq)
     SELECT :name, :high_water WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = :name);
   ```

4. **切换**：按需复制 `models.json`。`PROD_DATA` 取既有 Web 容器 `/data` 挂载源，`OLD_DATA` 为不存在的同级路径，三目录须同文件系统。先 `mv -T "$PROD_DATA" "$OLD_DATA"`，成功再 `mv -T /absolute/private/new-recovery "$PROD_DATA"`。第二步失败立即 `mv -T "$OLD_DATA" "$PROD_DATA"` 复位，核实后中止。
5. **重发**：用兼容恢复库的发布器执行目标旧镜像 `deploy --rollback`。不兼容则停，不跳预检。复核三容器版本、8620/8621 的 `/ready`、政策与账本。

## Hermes 定时任务

服务端发版、CLI/PAT 验权后，确认 `ops/hermes/` 已提交且任务锁全空闲。`python3 ops/hermes/install.py --apply` 安装并核对脚本和执行位，`--check` 只核对。宿主时刻表须另查。

[宿主](../ops/hermes/ashare_schedule.py)只确认已输出的 `ready`；`failed` 可输出已有正文，`expired` 可输出过期说明，`acked` 静默。确认失败可能重发，按原身份、原时段查回执。宿主超时 600 秒，新增采集避开盘中 15 分钟整点，留足 25 秒。

- 工作日 09–11、13–15 点每 15 分钟止损，同一档位未恢复不重发。
- 工作日 19:40 对账（`ledger_check`）：仅交易日提醒。若最新回执为当天且未入账，或当天无已入账成交且往日调仓项仍在期限内，提示补记。**不判断整案能否执行。**
- 工作日 21:00–22:50 每 10 分钟推进[收盘流程](../a_share_research/tools/closing.py)。交易日汇总扫描、持仓评估和自动复核，上次决定的依据有变才做资金决定，超时可先报告缺项；非交易日只报公告更新，无更新则静默。到末次触发仍未完成才报调度失败。
- 每日 20:00 年度窗口内建批、20:30 异常通知；周日 18:07 研究与换仓复核。
