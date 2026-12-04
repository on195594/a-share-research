# 宿主客户端与 Hermes 调度

Claude Code、Codex、Hermes、AGY 和 pi 通过 Streamable HTTP MCP 连接 `https://stock.keyi.win/mcp`，各宿主持独立 PAT。定时脚本使用标准库客户端 `ashare`。

## 客户端配置包与宿主接入

从仓库根目录运行；输出目录须为宿主自动加载与安装目录之外的新目录。

```sh
python3 ops/clients/prepare.py \
  --output /absolute/private/client-bundle \
  --home /home/lin --mcp-url https://stock.keyi.win/mcp
```

按 `manifest.json` 核对哈希并备份现用配置后，安装 `bin/ashare`、`skill/a-share/SKILL.md` 及对应宿主配置（包内令牌均为空值或变量引用，现有 PAT、`ASHARE_{HOST}_ASSISTANT_TOKEN` 与 `~/.config/ashare/hermes-assistant.json` 可直接沿用）。

| 宿主 | 包内配置与启用位置 | 令牌变量 | Skill 目录 |
|---|---|---|---|
| Claude Code | `configs/claude.mcp.json`（`--mcp-config` 或合入 `~/.claude.json`） | `ASHARE_CLAUDE_ASSISTANT_TOKEN` | `~/.claude/skills/a-share/` |
| Codex | `configs/codex.config.toml` 合入 `~/.codex/config.toml` 启用 `mcp_servers.ashare` | `ASHARE_CODEX_ASSISTANT_TOKEN` | `~/.agents/skills/a-share/` |
| Hermes | `configs/hermes.config.json` 合入 `~/.hermes/config.yaml` | `ASHARE_HERMES_ASSISTANT_TOKEN` | `~/.hermes/skills/a-share/` |
| AGY | `configs/agy/ashare/` 放 `~/.gemini/config/plugins/ashare/`，插件设置填 PAT（与全局同名条目择一） | `ASHARE_AGY_ASSISTANT_TOKEN` | `~/.gemini/config/skills/a-share/`（CLI 同步 `~/.gemini/antigravity-cli/skills/a-share/`） |
| pi 1.8.0 | 将 `configs/pi.mcp.json` 的 `mcpServers.ashare` 合入 `~/.pi/agent/mcp.json`。包内默认停用，配置令牌变量后将 `enabled` 设为 `true`，在会话中执行 `/reload` | `ASHARE_PI_ASSISTANT_TOKEN` | 独立主机同步至 `~/.pi/agent/skills/a-share/SKILL.md`；同机若已安装 Codex `~/.agents/skills/a-share/`，pi 会自动发现，勿重复安装以免撞名 |

重载宿主后列举工具并调用 `research_card` 验权。常驻宿主 0600 配置直接保存授权头（Claude/Hermes 在 `headers`、Codex 在 `http_headers`、AGY 在 `~/.gemini/config/mcp_config.json`）；换发 PAT 时同步更新宿主配置与 `~/.config/ashare/<host>-assistant.json`，避免令牌进入终端与命令历史。

## CLI 与退出码

将 `bin/ashare` 装至 `~/.local/bin/ashare`（0700），按 `credentials.example.json` 写入 `cli_config_destination`（Hermes 用 `~/.config/ashare/hermes-assistant.json`，可用 `ASHARE_HERMES_CONFIG` 覆盖）；文件与无符号链接绝对父目录归当前用户、权限 0600。

```json
{
  "url": "https://stock.keyi.win/mcp",
  "token": ""
}
```

本机 cron 可设 `"connect": "http://127.0.0.1:8621"`（或 `http://[::1]:<端口>`）直连映射至 Web 8620 的回环端口（拓扑见[部署手册](../README.md#部署)），Host 头仍取自 `url`。上传大文件可用 `ashare call account_evidence --json - < upload.json` 从标准输入传含 Base64 的 JSON（≤28 MiB）。

```sh
ashare --config /home/lin/.config/ashare/hermes-assistant.json tools
ashare --config /home/lin/.config/ashare/hermes-assistant.json call research_card --json '{"code":"600938"}'
```

CLI 业务数据写 stdout `result.data`，错误写 stderr。下表同时列示 Hermes 定时脚本的处理：

| `ashare` 退出码 | CLI 含义与恢复 | Hermes 定时脚本 |
|---|---|---|
| 0 | 已取得回执。 | 检查运行状态、处理正文并确认。 |
| 21 | 限流、满槽、认证暂不可用或连接被拒，未受理。 | 在剩余预算内按原时段或运行编号重试。 |
| 22 | 公网 502、超时、断连或回执损坏，结果未知；按原身份与请求查回。 | 与子进程超时或信号中断相同，按原时段或运行编号查回。 |
| 20 | 生效政策已变，原请求确定未写；交互调用应读现行政策后再定。 | 按普通失败结束。 |
| 23 | 回执超 CLI 64 MiB 上限；换更大 MCP 客户端按原身份与请求查回。 | 按普通失败结束。 |
| 1 及其他非零 | 按 stderr 核对凭据、权限与参数。 | 按普通失败结束。 |

## Hermes 定时任务与安装

Hermes 以 `no_agent` 模式按上海时间运行 `~/.hermes/scripts/cron/` 脚本并投递输出。因 2 核宿主同时拉起采集子进程易触发 25 秒采集超时（日报与止损并跑曾拉长至 22 秒），新增采集类任务须避开 09–15 点 5 分钟整点。

| 任务 | Hermes 任务 ID | 脚本入口 | 调度 |
|---|---|---|---|
| 止损提醒 | `ca568f56d9ef` | `a-stock-stop-alert.sh` | 周一至周五 09–15 点每 5 分钟，服务判交易时段 |
| 持仓日报 | `7ab0ded3121c` | `a-stock-daily-brief.sh` | 周一至周五 15:37 |
| 账本月度对比 | `93c4f5a4d0fc` | `a-stock-benchmark-monthly.sh` | 每月 1 日 09:02 |
| 披露扫描 | `fbb0cbf6ee60` | `a-share-advisor.sh` | 周一至周五 20:37 |
| 收盘资金决定 | `a4330a913b63` | `a-share-capital-decide.sh` | 周一至周五 21:07（本地静默受理，无正文投递） |
| 顾问周报 | `7845e96f4184` | `a-share-advisor-weekly.sh` | 周日 18:07 |
| 年度初筛发起 | `3d8b860808e4` | `a-share-annual-submit.sh` | 每日 20:00，在年度窗口内受理 |
| 年度初筛状态 | `112633a18054` | `a-share-annual-status.sh` | 每日 20:30 |
| 判断记分 | `2c0e2f798501` | `a-share-scoring.sh` | 周日 19:07 |

切换年度初筛时，按表内任务 ID 更新宿主的脚本入口和调度。先部署服务再同步同版本 CLI；提交 `ops/hermes/` 脚本改动后安装（与镜像发布分开，可用 `--target` 指定目录）：

```sh
python3 ops/hermes/install.py --apply   # 校验 ops/hermes 无未提交或被忽略脚本与任务锁，复制脚本
python3 ops/hermes/install.py --check   # 只读比对内容与可执行位
```

## 定时运行、确认与记分预算

定时脚本按上海时间算时段并调 [`schedule_run`](../a_share_research/tools/README.md#定时运行与确认) 受理或查回，服务端按 `(principal_key_id, job, slot)` 保存结果与正文（`evaluation_id` 可查当时政策与证据）。脚本将非空 `text` 写 stdout 后用 `schedule_ack(run_id)` 确认 `ready` 行（重查已确认行静默结束；未确认的止损档位、机会或初筛异常可能重推）。研究链接使用 `PUBLIC_BASE_URL`；停用年度初筛用 `hermes cron pause` 分别暂停发起与状态任务。

| 任务 | 查回与输出语义 |
|---|---|
| 止损 `stop_alert` | 同上海日按标的继承已确认最高档位；超 15 分钟时段静默过期。 |
| 日报 `daily_brief` | 输出持仓与分红核查（失败见 `dividends.failures`）；跨日未就绪返回 `expired` 与说明。 |
| 月度对比 `benchmark` | 截止日取首次受理日与请求月末较早者，比较两个全收益基准。 |
| 扫描 `advisor_scan` | 按 `scan_id` 跟踪；跨日先补待送披露（失败存部分披露与原因），再评当日扫描与建仓机会。 |
| 资金决定 `capital_decide` | 记录快槽 `task_id` 并静默确认；同账户范围与收盘日复用（快照后账本有新入账时追加重算任务），跨日未受理过期。 |
| 周报 `advisor_weekly` | 汇总研究状态、披露缺口与换仓复核，重试复用本周摘要；扫描与周报按最近确认机会去重。 |
| 年度初筛发起 `annual_submit` | 在[年度受理窗口](../docs/judgment-validation.md#年度批次受理)内静默建批，已有未失败批次时复用，只有失败批次时可再次受理。 |
| 年度初筛状态 `annual_status` | 初筛失败、带缺口完成（含冻结后的盲研提交缺口）或超过 48 小时仍未完成时提示，已确认的同一批次同一类异常只推送一次。 |

已输出正文后遇错则在末尾追加说明并以 0 退出送出全文，尚未输出正文即失败则以 1 退出触发失败摘要；`acked` 表示脚本已收执，最终送达查 Hermes 记录。退出码 21/22、超时或信号中断时按原时段或编号重试查回；止损任务另按当前 5 分钟时段裁剪并留出释放锁时间（重试间隔、单次调用与整轮预算见[调度封装](hermes/ashare_schedule.py)）。宿主 `cron.script_timeout_seconds=600`（排查提前超时核对 `HERMES_CRON_SCRIPT_TIMEOUT`）。

`a-share-scoring.py` 在慢槽容器 `a-share-research-worker` 内并行运行 V0、V1、H1/H3、A3 四组记分并由容器内监督进程控时（预算与并发见[记分脚本](hermes/a-share-scoring.py)）；同目录任务锁保护缓存与 `~/.local/state/a-share-scoring/state.json`，四组均成功且成熟样本数变化才更新状态并输出摘要。
