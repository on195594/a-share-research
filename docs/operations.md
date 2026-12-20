# 接入与运维

先核[授权](../AGENTS.md#授权)、目标实例与 `DATA_DIR`。仓库根目录执行，`umask 077`。生产只用主工作区、干净 shell，不继承[开发环境](../README.md#本地运行)。

## 服务与凭据

`https://stock.keyi.win`：`/health` 查存活，`/ready` 查 schema、WAL 和旧凭据；Host/Origin 错误查 `PUBLIC_BASE_URL`。Nginx 对 `/mcp` 限 28 MiB。

外部 MCP 只接受 `assistant`，每宿主独立 OAuth（所有者在 `/connections` 授权）或 PAT：

```bash
uv run python -m a_share_research.api_keys create CLIENT --output-file /absolute/private/client.pat
```

[api_keys](../a_share_research/api_keys.py) 独占创建 0600 文件。用 `list` 查编号、`revoke ID` 撤销。旧 `research` 凭据未撤销会阻止冷启动。`web-proxy enable/disable` 管网页账户写入的审计主体，`strip-token` 只去外部令牌哈希。轮换或停用前核对网页写入、在途回执和定时去重。

### 宿主客户端

提交 `ops/clients`、`scripts/ashare.py` 和 `skill` 的改动后，生成到已有私有目录下的新路径：

```bash
python3 ops/clients/prepare.py --output /absolute/private/client-bundle --home /home/lin --mcp-url https://stock.keyi.win/mcp
```

按 `manifest.json` 比对哈希，避开[定时窗口](#hermes-定时任务)，先备份，再用同目录临时文件原子替换。装 `bin/ashare` 到 `~/.local/bin/ashare`（0700），合并 Skill 与配置，设 `ASHARE_{HOST}_ASSISTANT_TOKEN`。AGY 用插件变量；pi 可复用 `~/.agents/skills/a-share/`，启用后 `/reload`。

[CLI](../scripts/ashare.py) 默认读 `~/.config/ashare/client.json`（本人 0600，绝对路径无软链），含 HTTPS `url` 和 `token`。Hermes 用 `hermes-assistant.json`，cron 可加 `connect` 指向 `http://127.0.0.1:8621`。用 `ashare tools` 查契约，`ashare call research_card --json '{"code":"600519"}'` 验权，大文件走 `--json - < upload.json`。

| 退出码 | 处理 |
|---|---|
| 0 | 读 `result.data`，`account_research_coverage` 读 `result.rows` |
| 20 | 政策已变，确定未写；交互重读政策，定时失败 |
| 21 | 忙或限流，预算内按原时段或运行编号重试 |
| 22 | 结果未知，保留原身份、原键与内容，先查回执 |
| 23 / 1 | 23 换支持超 64 MiB 回执的客户端；1 核凭据与参数 |

## 账户与政策

- **核账**：遵循 [Skill](../skill/a-share/SKILL.md)、[政策规则](../a_share_research/policy/RULES.md)和实时工具契约。原件 ≤20 MiB，同一内容重复上传返回同一 SHA-256，断连直接重传；入账以 `posted` 为准，更正作废后重提。
- **监控**：取 `policy_current` 的 `activation.id` 作 `expected_activation_id`，新请求用新编号。派生试算指定 `monitor_evaluation_id`，历史查 `policy_evaluation`。
- **激活**：发布不切换政策。线上仅所有者本人用 `/policy` 或 [registry](../a_share_research/policy/registry.py)。目标库须已迁移，参数文件归本人且仅本人可读。CLI 入口 `uv run python -m a_share_research.policy.registry`：`register --parameters` 取完整身份，`current` 核激活号（仅首次为空取 0），`activate` 须指定该身份、`--expected-id`、`--request-id` 和 `--reason`。

## 模型配置

在线 OAuth 用宿主 `PI_AGENT_DIR`（默认 `~/.pi/agent`）和 pi 文件锁。**禁止复制 `auth.json` 后在线运行**，刷新一次性令牌会令宿主失效。独立静态 key 可用空 0700 目录，仅软链 `install`。

**生产默认跟随宿主 Pi。** [worker](../a_share_research/runner_process.py) 在任务启动或预检时单点选定宿主 `install/current-version` 并交由 Node 核实实际加载版本，不再另选；已启动的进程继续使用原版本，中断的研究任务不跨 Pi 版本恢复。显式 `PI_RUNTIME` 会覆盖默认选择，目录不完整或版本不符均直接失败；排查版本不一致时先核对该项。回退业务镜像或模型覆写不会回退宿主 Pi。升级前后分别核对运行时版本；定位问题时区分 Pi、业务代码和模型档的变化。

每次运行均设 `PI_OFFLINE=1`。切换 HEAD 和 CLI 热覆写自动用 [check_profile](../a_share_research/runner_process.py) 在隔离私有临时副本中按模型类型预检生成角色与分类器目录、对应凭据与模型档摘要，不发起推理，不能证明模型效果或全部任务兼容。Web 未挂载 Pi，不做凭据预检。

「设置 → 模型设置」和 CLI 按[用途](../a_share_research/model_profile.json)覆写。`author`、`reviewer`、`capital`、`portfolio` 为四个生成角色；`announcement_label` 用于公告标题标注，未覆写或撤销覆写后跟随生效 `author`。研究中的[引文支持与复核问题分类](research.md#什么能发布)在 `classifiers` 下按 `support`、`issues` 分别配置分类器（仅 `provider` 与 `model`，不套用推理档位和输出上限），撤销后回到各自内置默认分类器。模型不存在或缺少对应凭据在推理前按出错用途报错停止，不走运行中分类兜底。Web 保存时保留未提交用途的既有覆写；保存、单项撤销和全部恢复默认都须带页面打开时的设置版本，版本缺失或配置已变化时不写入、不备份，展示最新设置并要求刷新后再提交。公告即使和作者暂时同款，单独指定仍保留，只有撤销才恢复跟随。CLI 候选文件替换整个 `models.json`，需保留的其他覆写也要一并带上。

候选 JSON 私放在 worker 可读的非生效路径，**先预览**：

```bash
docker compose exec -T worker python -m a_share_research.model_profile --file /data/candidate.json
```

**核准后应用**：

```bash
docker compose exec -T worker python -m a_share_research.runner_process --apply /data/candidate.json
```

Web 与 CLI 共用写锁校验：若有运行中或待恢复的研究、运行中的披露扫描、运行中的快槽任务则一致拒绝切换。否则备份已有覆写至 `models-backup-*.json`（0600），原子替换 `models.json`；普通排队任务（含待认领扫描）在认领执行时读取并固定新档，分批标注不混版。回切用备份走同一入口；与默认档相同则移除覆写。`/usage` 按上海自然月汇总已记账请求。研究、公告、资金与持仓均按每次实际请求的发起时间归月，含失败与重试。缺发起时间的旧记录沿用研究记账月、快槽任务创建月，旧公告按扫描月份估算，不补写原件。回执缺用量时只计已知的请求次数和耗时。

## 快槽接单开关

```bash
docker compose exec -T worker-fast python -m a_share_research.worker --pause portfolio   # 或 capital；--resume 恢复
```

只改已注册类型的受理开关并报告在途数，无需重启。不终止进程、不中断在途、不复活失败任务；停收且无在途即排空。换代码走[发布](#生产发布)。

## 巡检与备份

[integrity](../a_share_research/integrity.py) 查库、业务记录、[共享事实](../a_share_research/facts.py)与引用原件，不查材料快照的业务内容、`runs.replay_of` 或会话轨迹。`sessions/` 不进备份。备份目录须全新；同一文件系统内，备份与线上以硬链接共用按内容命名的原件，数据库仍整份复制。外存时复制整个目录即得到独立副本。

```bash
docker exec a-share-research-worker python -m a_share_research.integrity
uv run python -m a_share_research.backup create /absolute/data/app.db /absolute/private/new-backup
uv run python -m a_share_research.backup verify /absolute/private/new-backup
```

**仅限同 schema、已校验备份、全新私有目录。恢复生产备份须逐次获批。**

```bash
set -e
uv run python -m a_share_research.backup restore /absolute/private/new-backup /absolute/private/new-recovery
uv run python -m a_share_research.db migrate --database /absolute/private/new-recovery/app.db
uv run python -m a_share_research.integrity --db /absolute/private/new-recovery/app.db --pdf-dir /absolute/private/new-recovery/pdf
```

## 生产发布

**启停前**核实 `.git/ashare-deploy.lock` 空闲、最新 `release-state.json`、三容器的 `GIT_COMMIT` 和 `State.Running`。回执 `code` 是目标，不是实际版本。排除发布在途，重启 worker 前查[队列和后台](../AGENTS.md#验证与交付)。日常维护仅限 `docker compose stop/start/restart`；禁止发布器外 `up`。部分存活先全停，转[故障恢复](#故障恢复)。

1. `git fetch origin main` 后用线上完整 SHA 执行 `make release-check BASE=<线上SHA>`，逐笔核对区间与 [ENTRY_PATHS](../a_share_research/deploy.py)。此命令不查线上、不授权、不发布。
2. 改配置先私备 `.env`（0600），获准后发布加 `--allow-config`。配置或入场计价变化遇待入场冻结批次会被拦截；`--allow-frozen-entry` 每次另批。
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

切换 HEAD 前发布器预检 Web 和模型，排空后备份数据库与原件，再迁移、启动。核对成功回执、8620/8621 的 `/ready`、双槽与生效政策。仅留最近 3 份备份和两级回退镜像；长期留存须提前外存已核验的完整 `.bundle`，旧镜像另用仓库名或 `docker save` 归档。

### 只读验收

生产 shell 指定生产 `DATA_DIR` 和站点 `PUBLIC_BASE_URL`，执行 `uv run python scripts/readonly_web_check.py`。不用回环或开发登录。手工验收同样只签发 ≤15 分钟只读会话，不输出状态或 cookie，异常也先吊销再清理；旧普通会话登出或等过期。仅 GET/HEAD，跳过[只读禁区](../a_share_research/web_auth.py)。

## 故障恢复

先做[启停检查](#生产发布)，对照 `manifest.json`、备份和 `PRAGMA user_version`。**全停不得直接推进新提交。**

下表 `deploy` 指 `uv run python -m a_share_research.deploy <目标短SHA> <全新私有回执目录>`。回退限 `origin/main` 历史祖先，按该版本 `succeeded` 回执核完整 SHA、镜像 ID 和短标签。

| 情况 | 恢复 |
|---|---|
| 同 schema 回退 | 在线或全停用 `deploy --rollback`，获准配置变更另加 `--allow-config` |
| 已跟踪 Compose 配置错误 | 推送 `git revert`。全停先用 `--rollback --allow-config` 恢复上一可用版本；在线后正常发布修复后的 HEAD |
| HEAD 的 `.env` 错误且全停 | 仅三容器均属 HEAD 时恢复私有备份，用 `deploy --recover-offline --allow-config`，仍须模型预检 |
| schema 已升级 | 不能只换镜像。还原将丢失备份后写入，先获所有者授权，再按下节操作 |

### 跨版本回退

1. **只用目标旧版**对升级前兼容的 `backup-pre-*.bundle` 执行 `backup verify` 和 `backup restore`，恢复到全新私有目录。禁止用新版校验、恢复或迁移旧库。核实旧镜像标签与 ID，将 `old_image` 设为该镜像。隔离切回 WAL 并巡检：

   ```bash
   set -e
   old=(docker run --rm --network none --user 1000:1000 -v /absolute/private/new-recovery:/data -e DATA_DIR=/data "${old_image:?}" python -m)
   "${old[@]}" a_share_research.db migrate --database /data/app.db
   "${old[@]}" a_share_research.integrity --db /data/app.db --pdf-dir /data/pdf
   ```

2. **排空**：在线时 `docker compose stop -t 65 web` 停接单，现库通过 `deploy.idle` 后 `docker compose stop -t 30 worker worker-fast`，全停再查 `idle`。通过 `SELECT name, seq FROM sqlite_sequence`（或备份 `manifest.json` 的 `sqlite_sequences`）记录现库所有活跃自增表的 `seq` 高水位。确认恢复库包含保留账本引用的报告，新增引用先请所有者确认回退边界。
3. **防编号复用**：恢复库同一事务内对仍存在的各表绑定 `:name` 与现库 `:high_water`（未分配取 0）。核实每表恰一行且不低于原水位才提交，否则回滚。

   ```sql
   UPDATE sqlite_sequence SET seq = max(seq, :high_water) WHERE name = :name;
   INSERT INTO sqlite_sequence(name, seq)
     SELECT :name, :high_water WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = :name);
   ```

4. **切换**：按需复制 `models.json`。`PROD_DATA` 取既有 Web 容器 `/data` 挂载源，`OLD_DATA` 为不存在的同级路径，三目录须同文件系统。先 `mv -T "$PROD_DATA" "$OLD_DATA"`，成功再 `mv -T /absolute/private/new-recovery "$PROD_DATA"`。第二步失败立即 `mv -T "$OLD_DATA" "$PROD_DATA"` 复位，核实后中止。若改挂载路径，先对齐容器挂载并加 `--allow-config`。
5. **重发**：用兼容恢复库的发布器执行目标旧镜像 `deploy --rollback`。不兼容则停，不跳预检。复核三容器版本、双端口 `/ready`、政策与账本。

## Hermes 定时任务

服务端发版、CLI/PAT 验权后，确认 `ops/hermes/` 已提交，无忽略的 Python 或 shell 脚本且任务锁全空闲。执行 `python3 ops/hermes/install.py --apply`，再用 `--check` 核对。

[宿主](../ops/hermes/ashare_schedule.py)按上海时段 `schedule_run(job, slot)` 查回或受理。仅 `ready` 先输出正文（可为空）再 `schedule_ack(run_id)`。失败或过期即使有正文也不确认。宿主超时 600 秒，新增采集避开盘中 5 分钟整点，留足 25 秒。

- 工作日 09–11、13–15 点每 5 分钟止损（触发提醒才存评估回执）；15:37 简报、20:37 披露扫描、21:07 静默受理资金任务。
- 每日 20:00 年度窗口内建批、20:30 异常通知；周日 18:07 研究与换仓复核。
