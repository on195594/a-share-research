# 实施计划

## 工作包与状态

| 工作包 | 观察节点 | 下一步验证重点 |
|---|---|---|
| 候选发现与年度池 | 2027-05（当年 5 月第 3 个上交所交易日，由交易日历动态确定）首个 `screen-v1.6` 年度批 | 验证 5–11 月年度唯一受理窗口、高基期低 PE 席位跳过、Q20/S10 缺卡自动排入盲研及缺口异常通知；批次 1–3 按原规则跟踪至到期结案（见[初筛与验证](judgment-validation.md)）。 |
| 顾问通知与披露锚点 | 2027-01 年报预告季 | 结合真实通知量校准冷却与日名额；首个真实预告/快报到达后核对 `X.forecast`/`X.express` 锚点匹配、机械判定与报表窗口缺值。 |
| 方法库与契约演进 | 2027-01-01 及后续模型升级 | 契约 24 已解除探索阶段对方法卡与工具检索的抑制并统一 7 张纯文本运行卡关键词；观察生产单股研究的方法卡命中率变化，并在 E 类模型升级后重跑 `{# 样本: … #}` 案例消融冗余提示词脚手架。 |
| 判断验证（V0–V5 / A3） | 2027-01 起新披露及 2026 年报季 | 2026 年报披露后首次结算 V1 预测与 V5 议程状态（抽查 `unable` 占比及已关闭议程终止继承情况）；跟踪 H3 披露响应超额，待 A3 满 60 条 120 日观测后对照 v1 与 v2。 |
| 资金决定三月期复盘 | 2027-03-01（建议 #1 满三个月） | 核查四项指标：AI 自主增值合计（宿主减仓单列）、买入个股对比同批初筛池收益、来源漏斗（按 `event-discovery` 与 `screening-batch` 对比补证 → 通过报告 → 进入建议转化率）、账户相对中证 800 全收益表现。满 6 个到期批次前保持初筛因子稳定。 |
| 立场与等待代价（V4） | 2027-05 首批等价格样本到期 | 对比 ±5% 边界与非边界样本、`add_trigger` 参考检查点区分力及过期未触发等待代价。 |

### 范围边界

金融类公司暂未纳入研究范围（具体按非一般工商企业报表口径与金融行业/名称规则排除，以 [`companies.py`](../a_share_research/companies.py)、[`material.py`](../a_share_research/material.py) 与 [`screening_factors.py`](../a_share_research/screening_factors.py) 为准）；后续若扩展金融行业，先建立专属财务表口径与每细分两家公司的评估子集。

## 已交付里程碑

| 里程碑 | 原定到期 | 提交证据 |
|---|---|---|
| Web 界面体验升级与“夜间案头”暗色主题（P0–P2）：吸顶组合水位、方案并列对照、候选库筛选排序、研究库归并高亮与 `DESIGN.md` 对齐 | 2026-12-08 | `c9bd101..470eccf` |
| P0–P2 全链路验收与契约 24 基线：提醒/界面收口、评估集 10/10 与稳定性 `range_pct=2.9%`、`capital_decide` 回放、Signal A/V1/V5 预演与 V5 议程修复（含 Codex 审查修复 `f38b692`） | 2026-12-07 | `74b0670..f38b692` |
| 契约 24 与全仓文档降熵合并：重构提示词/纯文本方法卡/监控指南并收敛项目文档体系 | 2026-12-07 | `90ba6f5..7543db0` |
| 休市收盘计价、`515800` 准现金筹资、化学制药 C 档止损宽度与契约 23 外需/政策预载 | 2026-12-06 | `72a8611..88738a3` |
| `pi 1.8.0` 五阶段降熵收口：无状态 MCP、单次凭证哈希、网关收口、v30 迁移与契约 22 | 2026-12-04 | `6d9ea49..25c3e39` |
| 资金决定回路 T1–T8（含双路径模拟、试算工具、晚间窗口与同日新入账重算、模拟记分） | 2026-12-18 | `02530fe..60e47a2` |
| 候选发现 P1–P3：年度 Q20/S10 基线、Signal A 盈利拐点发现、双盲研就绪门与候选库上线 | 2026-12-12 | `8bdc758..42adae2` |
| 契约 19–20：同覆盖期续研估值锚定（评估集 10/10 通过）与复核遗漏具名缺口交付 | 2026-12-03 | `7a3887c..1b8d9cd` |
| 架构收敛 S1–S5：单镜像三进程双入口、快慢双槽、显式迁移与本地政策激活 | 2026-12-01 | `daeed2a..e2c9f2f` |

## 当前部署

生产拓扑与固定发布命令见 [README 部署章节](../README.md#部署政策激活与回退)，生效政策通过 `ashare call policy_current` 查询，角色模型通过 `DATA_DIR/models.json` 热覆写（研究记录以 `runs.identity` 为准）。

- **数据库与契约基线**：生产数据库为 **v30**（`5a7050c` 起移除退役表 `progress_calls` 与 `research_progress` 并核验全库外键；库内含 `holdings_context=1` 记录，知仓隔离门禁常驻保留）。生产提交为 `e825622`（回退标签保护、`model_profile`/`runner_process` 预检与覆盖守卫、`api_keys`/`login_token` CLI 边界修复及 Compose 恢复手册对齐，无 schema、政策或判断契约变更）。前驱 `2b016a7` 为运维入口与验收会话收口，`57532f0` 在 `1042b9f` 基础上收敛契约 **26**：`ready:*` 独立盲研二检通过 `context=[]` 彻底跳过反馈/纠错上下文、`retry_run` 增加 `web-retry:{run_id}` 幂等预查、`_queue_ready` 在写锁内复检资质与并发去重、补充 `ready_set.py` 注释并收敛单源文档。当前仍运行判断契约 **26**。政策激活编号为 **51**（身份 `policy:05fc560e091f84b6314cea65c330835000d85a22a9552ed30408f09580df27c6`，沿用所有者将单一持仓参考风险预算从 6 调至 10 的参数），发布回执见 `~/.local/share/a-share-research-evaluations/deploy-e825622-20261208-184310/release-state.json`（双端口 ready、三容器同提交、schema 30、激活 51 不变）。契约 26 验收通过全量测试（3613 passed, 4 skipped）与生产副本带反馈 `600519` 真样本成对对照（已有前报 191 及跨期反馈报告 12：`independent=True` run 305/report 235 通过、8 calls/357.5s、无前报与纠错上下文且初始提示词 0 泄漏、门槛 1378.14；续研对照 `independent=False` 通过、9 calls/416.6s、锚定前报 191 与反馈上下文 `[12]`、门槛 1347.18）。契约 24 基准已于 2026-12-07 完成固定 11 股评估集（10/10 范围内标的通过、`600036` 按金融边界排除；`research_methods` 10/10 命中且覆盖全部 7 张方法卡；0 次 strict/schema 报错；`000858`/`000333`/`600309` 触发修复轮次，全量均耗时 309.5s/11.7 calls；结果见 `contract24-eval-20261207/eval-summary.json`）与同材料稳定性验证（`600519` 3 次门槛价中位 `1360.57`、`range_pct=2.8%`，`603606` 中位 `30.43`、`range_pct=3.0%`，0 立场翻转、`median_range_pct=2.9%`；`scripts/stability.py` 后续同步记录逐次 `verdict`；见 `contract24-stability-20261207/stability-summary.json`）；`capital_decide` 生产副本回放（常规与 `515800` 窄现金场景；后者备选方案覆盖基准仓卖出，最小整手现金硬约束已由确定性测试覆盖）、账户 `ledger_state v9` 与券商实盘快照一致、`consensus_backfill` `59/59` 完整、SW 二级行业四股探针及 Signal A / V1 / V5 结算预演均已通过。前驱基线提交 `1042b9f` 为契约 **25**、`8c0a43b` 为契约 **24**、`88738a3` 为契约 **23**；历次契约变更见 [`contract.py`](../a_share_research/contract.py)。同属 v30 的历史镜像回退经固定入口显式加 `--rollback`，不需恢复旧库。
- **跨数据库版本回退（v30 → v29）**：恢复旧备份会回退备份后的新写入，须经所有者确认影响范围后依次执行：
  1. 选用升级前备份包恢复至全新私有目录：`uv run python -m a_share_research.backup restore <backup-pre-*.bundle> /absolute/private/new-recovery`。
  2. 使用保留的 v29 镜像（替换 `<v29_short>`）将恢复库从 DELETE 切回 WAL 并完成完整性巡检（避免在 v30 工作区直接运行 `migrate` 升回 v30）：
     ```bash
     docker run --rm --network none --user 1000:1000 -v /absolute/private/new-recovery:/data -e DATA_DIR=/data a-share-research-web:<v29_short> python -m a_share_research.db migrate --database /data/app.db
     docker run --rm --network none --user 1000:1000 -v /absolute/private/new-recovery:/data -e DATA_DIR=/data a-share-research-web:<v29_short> python -m a_share_research.integrity --db /data/app.db --pdf-dir /data/pdf
     ```
  3. 排空并停止三容器，按[数据层治理](../ARCHITECTURE.md#数据层与迁移治理)抬齐 `runs`/`reports` 序列高水位并核实账本报告引用，按需复制 `models.json` 后原子切换生产 `DATA_DIR`（注：`deploy()` 从已有 `a-share-research-web` 容器的 `/data` 挂载源确定预检、备份与迁移目录，并非从新 Compose 配置读取；因此建议将恢复目录原地切回原生产 `DATA_DIR` 路径后再重发目标 v29 镜像，若更改了 Compose 绑定路径则须同步加 `--allow-config` 且先确保挂载路径一致）。
  4. 按[固定发布入口](../README.md#部署政策激活与回退)重发目标 v29 镜像并验收就绪。

## 待真实事件的观察

- **账户、晚间调度与集中度**：观察多宿主账户读写、成交入账后 `/account/nav` 与券商资产一致性、止损提醒送达、20:37 扫描与 21:07 收盘资金决定的日常运行，以及首次触发行业集中（`account.concentration`）与外需敞口提示的表现。
- **契约 26、PDF 跨页与严格解码**：观察上线后真实 `ready:*` 独立盲研二检与首卡的分歧/一致表现，并按 D 类规范在一周内对契约 26 补跑固定评估集与稳定性对照；同时继续观察自然重跑稳定性、方法卡检索率、复核通过率、跨页超 5 页表格单位与 strict 解码表现。
- **外部行情与数据额度**：上游一致预期（`59/59`）与申万二级行业背景已回补就绪；预告与年报季观察 Signal A 真实入队漏斗、首次真实 `X.forecast`/`X.express` 机械核对与冷却阈值。
