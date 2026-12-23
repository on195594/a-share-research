# 接入与运维

先核[授权](../AGENTS.md#授权)、目标实例与 `DATA_DIR`。仓库根目录执行，`umask 077`。生产只用主工作区、干净 shell，不继承[开发环境](../README.md#本地运行)。

## 服务与凭据

`https://stock.keyi.win`：`/health` 查存活，`/ready` 查 schema、WAL 和旧凭据；Host/Origin 错误查 `PUBLIC_BASE_URL`。Nginx 对 `/mcp` 限 28 MiB。

外部 MCP 每宿主独立 OAuth（所有者在 `/connections` 授权）或 PAT。用 `list` 查编号、`revoke ID` 撤销，轮换前核对在途回执：

```bash
uv run python -m a_share_research.api_keys create CLIENT --output-file /absolute/private/client.pat
```

### 宿主客户端

提交 `ops/clients`、`scripts/ashare.py` 和 `skill` 的改动后，生成到已有私有目录下的新路径：

```bash
python3 ops/clients/prepare.py --output /absolute/private/client-bundle --home /home/lin --mcp-url https://stock.keyi.win/mcp
```

按 `manifest.json` 比对哈希，避开[定时窗口](#hermes-定时任务)，先备份，再用同目录临时文件原子替换。装 `bin/ashare` 到 `~/.local/bin/ashare`（0700），合并 Skill 与配置，设 `ASHARE_{HOST}_ASSISTANT_TOKEN`；AGY 用插件变量；pi 可复用 `~/.agents/skills/a-share/`，启用后 `/reload`。

[CLI](../scripts/ashare.py) 读 `~/.config/ashare/client.json`（0600，含 HTTPS `url` 和 `token`），Hermes 用 `hermes-assistant.json`，cron 可加 `connect` 指向 `http://127.0.0.1:8621`。验权：`ashare call research_card --json '{"code":"600519"}'`。结果未知（退出码 22）先查回执，只用原身份、原键和原内容重试。

## 账户与政策

- **入账**遵循 [Skill](../skill/a-share/SKILL.md)，以 `posted` 为准，更正用作废后重提。
- **发布不切换政策。** 线上激活仅所有者本人用 `/policy` 或 `uv run python -m a_share_research.policy.registry`：`register --parameters` 取身份，`current` 核激活号（首次为空取 0），`activate` 指定身份、`--expected-id`、`--request-id` 和 `--reason`。参数文件归本人且仅本人可读。

## 模型配置

在线 OAuth 用宿主 `PI_AGENT_DIR`（默认 `~/.pi/agent`）和 pi 文件锁。**禁止复制 `auth.json` 后在线运行**，刷新一次性令牌会令宿主失效。独立静态 key 可用空 0700 目录。

默认[模型档](../a_share_research/model_profile.json)随镜像发布，覆写存 `DATA_DIR/models.json`，由「设置 → 模型设置」或 CLI 修改，撤销即恢复默认。`announcement_label` 未单独指定时跟随 `author`。CLI 候选文件替换整个覆写，须带上要保留的其他项；私放在 worker 可读的非生效路径，先预览，核准后应用：

```bash
docker compose exec -T worker python -m a_share_research.model_profile --file /data/candidate.json
docker compose exec -T worker python -m a_share_research.runner_process --apply /data/candidate.json
```

有运行中或待恢复的研究、运行中的扫描或快槽任务时会拒绝切换。应用前自动备份为 `models-backup-*.json`，回切用备份走同一入口。

**升级 Pi**（版本锁在 [agent-runner/package.json](../agent-runner/package.json)，与宿主无关；但凭据和模型目录缓存与宿主共用，宿主跨大版本升级后要尽快跟上）：

1. 读更新说明，在 `agent-runner/` 用 `npm install --ignore-scripts --save-exact` 把五个 `@earendil-works/pi-*` 包一起改到同一版本。
2. `make check test research`。
3. 没有运行中或待恢复的研究时[发布](#生产发布)，中断的研究不跨版本恢复。

## 快槽接单开关

```bash
docker compose exec -T worker-fast python -m a_share_research.worker --pause portfolio   # 或 capital；--resume 恢复
```

只停新受理和失败重试，不中断在途。停收且无在途即排空。

## 巡检与备份

备份目录须全新。同一文件系统内原件以硬链接共用，任何脚本不得原地改写；外存时复制整个目录。`sessions/` 不进备份。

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

**启停前**核实 `.git/ashare-deploy.lock` 空闲、最新 `release-state.json`、三容器的 `GIT_COMMIT` 和 `State.Running`。回执 `code` 是目标，不是实际版本。重启 worker 前查[队列和后台](../AGENTS.md#验证与交付)。日常维护仅限 `docker compose stop/start/restart`，禁止发布器外 `up`。部分存活先全停，转[故障恢复](#故障恢复)。

1. `git fetch origin main` 后用线上完整 SHA 执行 `make release-check BASE=<线上SHA>`，逐笔核对会一起上线的提交。
2. 改配置先私备 `.env`（0600），获准后发布加 `--allow-config`。待入场冻结批次拦截发布时，`--allow-frozen-entry` 每次另批。
3. 构建与发布须同一 `HEAD == origin/main`。主线前进就重新核对并构建，不用回退绕过预检。

```bash
set -e -o pipefail
revision=$(git rev-parse HEAD)
test "$revision" = "$(git rev-parse origin/main)"
code=$(git rev-parse --short "$revision")
git archive "$revision" | docker build --build-arg GIT_COMMIT="$revision" -t "a-share-research-web:$code" -
git fetch origin main
test "$revision" = "$(git rev-parse HEAD)"
test "$revision" = "$(git rev-parse origin/main)"
uv run python -m a_share_research.deploy "$code" \
  "$HOME/.local/share/a-share-research-evaluations/deploy-$code-$(date +%Y%m%d-%H%M%S)"
```

发布器自行预检、排空、备份、迁移、启动并核对，以 `succeeded` 回执为准。仅留最近 3 份备份和两级回退镜像，要长期留存须提前外存。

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

服务端发版、CLI/PAT 验权后，确认 `ops/hermes/` 已提交且任务锁全空闲，执行 `python3 ops/hermes/install.py --apply`，再用 `--check` 核对。

[宿主](../ops/hermes/ashare_schedule.py)仅在 `ready` 时先输出正文再确认回执；失败或过期即使有正文也不确认。宿主超时 600 秒，新增采集避开盘中 5 分钟整点，留足 25 秒。

- 工作日 09–11、13–15 点每 5 分钟止损；15:37 简报、20:37 披露扫描、21:07 静默受理资金任务。
- 每日 20:00 年度窗口内建批、20:30 异常通知；周日 18:07 研究与换仓复核。
