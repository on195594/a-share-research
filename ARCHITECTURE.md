# 系统架构

模块化单体。[Web 和两个 worker](compose.yaml)共用镜像和 SQLite。慢槽负责研究、扫描和初筛，快槽串行处理资金决定、持仓分析和记分。排队数据证明容量不足时才考虑加并发或拆槽。

**Python 负责授权、事实、计算、裁决和发布。TypeScript 通过 Pi 执行模型任务。** 更换模型不改变判断归属。

- [外部 MCP](a_share_research/tools/remote_mcp.py)负责认证、传输和审计。[注册表](a_share_research/tools/registry.py)核对权限、校验输入输出并分派调用。
- [任务 MCP](a_share_research/runner_process.py)不继承外部授权。宿主限定工具和预算，与 [Pi runner](agent-runner/)按同一份冻结模型档选择角色。只有核验通过的结果进入下游。
- [任务调度](a_share_research/worker.py)与执行分开。公告标注由慢槽扫描触发，与资金决定、持仓分析共用[执行入口](agent-runner/fast.ts)。

## 投资决策的判断归属

| 问题 | 判断归属 | 边界 |
|---|---|---|
| 成交、现金、持仓 | [账本](a_share_research/account/ledger.py)、[持仓周期](a_share_research/account/cycle_store.py) | 截图、建议和模拟不能替代账本记录 |
| 监控是否有效 | [account_view](a_share_research/policy/account_view.py) | 最新回执失效时不沿用旧回执 |
| 公司质量与价格立场 | [研究](docs/research.md#估值与立场) | 不用持仓成本或事后收益倒推 |
| 是否提示研究机会 | [research_cards](a_share_research/policy/research_cards.py) | 按评级含义判断，与展示顺序无关 |
| 买卖标的与现金留存 | [资金提案](a_share_research/capital_decide.py) | 分档、门槛价、排序和[双卡互证](docs/judgment-validation.md#近价与独立二检)只供参考 |
| 可执行数量 | [政策裁决](a_share_research/policy/portfolio_scenario.py) | 逐笔裁决申请量 |
| 成效 | [实盘净值](a_share_research/account/nav.py)、[建议增值](docs/judgment-validation.md#资金建议记分与成交匹配) | 按[成功标准](DESIGN.md#产品目标与成功标准)分别核验 |

各入口可按权限裁剪展示，同一时点的事实和行动条件不得因入口而异。

## 不变量

- [分层测试](tests/test_layering.py)保证账本、研究核心、通用 runner 和持仓分析不依赖政策或资金决定。
- **信息隔离。** [研究按模式取材](docs/research.md#谁能看到什么)。[持仓分析](a_share_research/portfolio_analysis.py)只见去标识事实、本次问题和公开证据，不读既有判断，结果不回流到研究、监控、资金决定或记分。
- **保留原件。** [公开材料](a_share_research/facts.py)按内容编号，写入后不改。缺失、合法空值和损坏分开处理，历史缺口留作未知。
- **写锁内不等外部请求。** 提交时在锁内复核权限、账本水位和政策激活，变化则重取或拒绝。
- **避免重复付费。** 扫描和快槽任务中断后标为失败，研究按[恢复条件](docs/research.md#什么能发布)续跑。

## 能力包

[能力目录](a_share_research/prompts/)集中存放指令、判据和说明，由处理器装配，随镜像发布。模型选择归[模型档](docs/operations.md#模型配置)。

- 措辞改动单独[试跑](README.md#能力试跑)和提交。涉及工具参数、必填章节、举证或裁决时，须核对下游判断。
- 证据只记值、口径、约束和缺口。可变材料与预算放在任务中，研究系统指令保持稳定。
- 实际用过什么、能否恢复、结果能否比较，分别核对。缺少实测记录时不拿当前配置补。

## 资金决定回路

- 每个资金范围、每个收盘日一项任务。失败重试原任务，完成后只有新入账或冲销才追加。不派研。
- 模型可见全部已研究公司，只在材料范围内自主取证，可不同意研究结论。**维持始终可选。** 参考近期建议和成交，换案须写明理由，频繁换案留待复盘。
- 试算、主案和备选共用裁决，按当时持仓判断，不假定前一笔获准。行业框架未确认不开仓。
- 重新激活同一政策也会使旧监控失效，单独推进分红核查不影响。失效后仍按账本算风险。
- 当前适用性看最新账本和政策，历史按编号取原件，模拟沿用原建议。新任务失败保留上次建议。

## 行情网关与 TuShare Provider

Python 业务代码经 [market](a_share_research/market.py) 统一取数、限流、缓存和校验，外部请求集中在 [core/providers](a_share_research/core/providers/)。

买卖（含基准仓）须有有效报价并确认未停牌。仅证实全天停牌时可沿用前收估值，状态未知时不推定正常，缺值不补零。

## 何时改架构

跨模块改造须有反复出现的判断错误或可复现的维护障碍。按[铁律](AGENTS.md#铁律)定位源头，用同一批输入核对授权、拒绝条件、历史报告和成绩，无法解释的差异须撤回。
