# 系统架构

**Pi Agent 负责智能执行，投资领域程序负责事实、计算和裁决。** 系统保持模块化单体，按能独立验证的投资任务演进，不按模型、提示词文件或进程拆分。见[长期原则](AGENTS.md#长期架构原则)与[演进路线](#演进路线)。

## 一次任务如何运行

1. **入口受理。** [Web](a_share_research/web.py) 是所有者的[主交互界面](DESIGN.md#web-主交互设计)，负责发起任务、呈现状态和核对结果。Pi / Hermes 通过[客户端 Skill](skill/a-share/SKILL.md)与外部 MCP 或 CLI 补充对话、取证和自动化。页面、[外部工具](a_share_research/tools/registry.py)和[定时任务](a_share_research/tools/scheduling.py)按各自身份调用同一业务逻辑，不互借权限。查账、计算、查回执不必启动模型。
2. **宿主划定边界。** Python 处理器按任务意图和阶段选择材料、模型档、预算、工具与完成条件。外部 MCP 面向用户；[研究](a_share_research/research_mcp.py)和[快槽](a_share_research/fast_mcp.py)用任务私有 MCP。外部授权不传给内部 Agent，记录调用等控制工具不交给模型。
3. **Pi 执行。** [父进程](a_share_research/runner_process.py)启动 [Node runner](agent-runner/main.ts)。Pi 提供模型调用、Agent 循环、会话和原生工具；runner 适配协议，限制[工作区](agent-runner/workspace.ts)和调用预算。模型在授权范围内选择证据、提出判断。
4. **宿主验收。** 处理器核对输出、权限与业务版本，决定拒绝、退回或提交。下游只消费对应的正式结果。比如研究作者交稿不等于发布，资金提案不等于可执行股数，持仓分析不参与资金决定。

## 能力与替换边界

一项能力由**要回答的问题、可见材料与工具、交付结果、允许的副作用、评估样本**界定。沿用任务处理器装配，不另建插件注册服务或通用工作流。多个任务可以共用实现，不能因此共用权限。

| 变化 | 归属与现行替换方式 |
|---|---|
| 如何完成任务 | 客户端 Skill 由宿主发现；服务端由处理器明确提供任务指令，不加载个人技能目录。当前有 [Jinja 模板](a_share_research/prompts/)和[持仓分析内嵌指令](a_share_research/portfolio_analysis.py)，随代码发布。Skill 不等同于一种文件格式。 |
| 如何分析一类生意 | [方法卡](method-cards/)按问题检索，不绑定模型。生产随镜像更新，[研究开始时](a_share_research/research.py)固定可检索目录。 |
| 可以调用什么 | 工具实现和契约随代码发布，宿主按任务和阶段授权。工具描述、方法卡、模型输出都不能扩权。 |
| 由谁推理 | [模型档](a_share_research/model_profile.json)按阶段选角色，现按角色[覆写](docs/operations.md#模型配置)。[Pi 适配](agent-runner/runtime.ts)与选用哪个模型分开。 |
| 什么可以生效 | [判断契约](a_share_research/contract.py)标识研究语义版本，不授予买入资格。资格与风控由程序裁决；政策实现随代码发布，线上风险参数调整与[激活](docs/operations.md#账户与政策)仅限所有者本人。 |

**替换在任务之间生效。** 受理时冻结的意图和事实不随配置刷新。执行时选定模型档；中断后按任务类型[核对原身份再恢复](docs/research.md#什么能发布)或[标失败](#快槽执行器)，不混用新旧配置。回退代码、模型覆写或政策都不重算历史。

## 投资决策的判断归属

| 问题 | 从哪里改 | 常见误判 |
|---|---|---|
| 成交、现金和持仓 | [账本](a_share_research/account/ledger.py)与[持仓周期](a_share_research/account/cycle_store.py) | 资产截图、建议、模拟 |
| 当前监控 | [account_view.current_monitor](a_share_research/policy/account_view.py) | 最新回执不一定有效；不得用它替换指定的历史回执 |
| 公司质量与价格 | [研究](docs/research.md#估值与立场)分别给公司分档和价格立场，[stance](a_share_research/stance.py)取单卡门槛 | 持仓成本、事后收益、用现价高低给公司分档 |
| 是否提示研究机会 | [research_cards](a_share_research/policy/research_cards.py)按分档、立场等筛选机会理由 | 没有提示不等于禁止开仓 |
| 个股买入资格 | 新仓看[同期双卡](docs/judgment-validation.md#同期盲研与开仓就绪)，加仓由 [capital_material](a_share_research/capital_material.py) 查当前有效盲研单卡的立场与价格 | 公司分档、排序、近价、二检名额、检查点均不能代替资格判断 |
| 变动理由与执行量 | [模型提案](a_share_research/capital_decide.py)解释为什么，[政策裁决](a_share_research/policy/portfolio_scenario.py)决定能执行多少 | 申请量不是裁决量 |
| 成效 | 分开看[实盘净值](a_share_research/account/nav.py)与[建议增值](docs/judgment-validation.md#资金建议记分与成交匹配) | 未匹配不等于主动放弃 |

## 能力与状态归属

[同一镜像](compose.yaml)：Web、慢槽（研究、扫描、初筛）、[快槽](#快槽执行器)（资金决定、[独立持仓分析](#独立持仓分析)、空闲记分），共用 SQLite WAL。Web、MCP、定时任务和模型工具可裁剪展示，不得另算。

- **单向依赖**：[分层测试](tests/test_layering.py)约束无环和业务隔离。账本、盲研核心和候选发现不依赖政策，盲研核心不依赖账户；政策不反调资金或入口。快照不读展示层。
- **边界校验**：请求、模型输出、存储读回时校验，内部复用已验证对象。缺失、合法空值、损坏分开处理，意外错误不得伪装成无数据。
- **短事务**：行情和模型在写锁外；锁内复核权限和版本，依赖变了就重取或拒绝。[账户凭证](a_share_research/account/evidence.py)按内容哈希存放，入账只查原件在场，备份和完整性检查重算哈希。
- **不存两份状态**：账本、政策回执和建议冻结原文，当前状态从事实推导。旧格式只在读取边界解释，不用今天的政策、行情或模型补写。

## 快槽执行器

单个串行 [Worker](a_share_research/worker.py) 只管顺序与停机：按注册顺序让各处理器领任务，资金决定优先，全部空闲才记分。排队数据证明串行不够之前，不加并发、分槽、常驻服务或队列。

- **处理器持有业务。** 每类任务在 Python 静态登记一次：`run_one` 短事务领取、锁外执行，`recover` 只处理本类中断。取材、授权工具、校验和提交都在处理器；中断标失败，不自动重复付费。
- **每个快槽任务新建一个 Agent。** [fast runner](agent-runner/fast.ts)按处理器提供的工具和完成条件执行，不调度任务。宿主逐次校验工具权限、参数与任务状态；每次模型请求（含重试）计入预算。
- **只有两种完成条件。** 资金决定以宿主接受提交工具为准，之后不再追加调用；持仓分析以正常结束的非空末条正文为准，Python 复核业务条件后原子发布。耗尽、截断、超时或取消都不发布残稿。新任务装不进这两种才扩协议。
- **业务表是任务状态的唯一来源。** 视图 `fast_task_activity` 汇总在途，供发布检查与排空判断，不另存排空状态。[接单开关](docs/operations.md#快槽接单开关)只停新受理和失败重试，不中断在途。

## 独立持仓分析

回答“哪笔持仓最值得重新审视、什么证据会改变判断”，与决策回路隔离。

- **事实由程序算。** [portfolio_facts](a_share_research/portfolio_facts.py) 核绑定账本与版本，未核实即停止；经[行情网关](#行情网关与-tushare-provider)按行情源标注时间取价；过期、超前或跨公司行动的价格拒用，不把新账本与旧价拼接，缺价不报依赖它的合计。逐股当日贡献含清仓与分红，合计须与扣除净入金的账户盈亏核对。空仓或全部缺价不调模型。采价和推理在锁外，提交前复核权限、绑定与版本。
- **模型只见去标识事实。** 标的、每股数据、占比、时点和缺口；不见账户标识、绝对金额、凭证、交易理由与聊天，不读研报、持仓论点、监控、资金建议和上次分析。[按需取证](a_share_research/portfolio_evidence.py)只开公开数据源，限本轮持仓及对照。
- **结果不回流。** 不写账本、研究、监控或资金决定，不影响开仓资格与记分。之后入账即标过期；查回须核当前账户访问权。

## 资金决定回路

1. [受理](a_share_research/service.py)：`request_capital_decision` 按资金范围与收盘日复用任务。失败重试原任务；完成后只有新入账或冲销流水才按新账本版本追加。只读已发布研究，不派研。
2. [冻结](a_share_research/capital_snapshot.py)：采价后复核日期、账户水位和政策激活。最新监控须匹配水位（仅分红核查进度除外）、政策身份和激活号；失配不回捞，风险仍按账本算。
3. **裁决**：试算、主案、备选共用 `adjudicate_plan`。按冻结持仓逐笔绑定框架，未确认行业框架不开仓，不假定前一笔已获准。方向取净量，[费用](a_share_research/core/trading_costs.py)按原腿先卖后买，用 `Decimal` 结算。只重验紧邻前案的可执行腿和原有效期，维持或全拒绝不向前找。
4. [提交](a_share_research/capital_recommendations.py)：`snapshot`（事实）、`proposal`（主张）、`ruling`（裁决）与任务完成原子提交。相同 `request_id` 必须匹配三份规范原文、收盘日和账本版本。

[回归例](tests/test_capital_snapshot.py)：同一政策重新激活后，旧监控在总览、持仓和资金快照中同时失效，按 ID 仍可查。若各处不一致，先查谁绕过了 `current_monitor`，不要再加一个“过期”字段。

## 行情网关与 TuShare Provider

Python 应用的外部网络访问收在 [core/providers](a_share_research/core/providers/)（发布器本机探针除外）。[market](a_share_research/market.py) 统一取数、限流、缓存和校验。

**能估值不等于能交易。** 正常、停牌、未知三态不可合并，同日全天停牌证据优先。持仓缺报价才查不复权日线，仅证实全天停牌可沿用前收；无法估值则快照失败。候选不回查旧价，趋势和宽度缺值不补零。资金买卖含基准仓均须有效报价且 `suspended=false`；止损另核流动性，模拟按成交日核实。

## 演进路线

以下是**待实施**的顺序和完成条件，不是当前接口。每步独立验证、可回退；完成后把生效边界移回上文或所属文档。从第一步就用现有样本做[能力对照](docs/judgment-validation.md#能力对照)。

### Web 主界面改版（可与 P0 并行）

沿用服务端模板与现有查询，不引入模型编排界面或第二份业务状态。

1. **先改现有首页。** 复用[组合总览](a_share_research/overview.py)与[资金决定](a_share_research/templates/_capital_decision.html)，不拆组合页。按[收盘后决策](DESIGN.md#收盘后决策)验收桌面和手机首屏：能分清维持、变动、全拒绝、失效与失败，缺监控不显示为安全，风险和决定都能查到依据。
2. **再收敛[主导航](DESIGN.md#web-主交互设计)。** 复用研究库、研究表单与账户收益页。保留旧书签、任务锚点、JSON、无脚本读取和各入口授权。对照相同身份、时点与版本下的服务结果；刷新、返回和查回任务不重复派单。

### P0 先分清评估对象，再拆模型绑定

1. **第一项改动只做离线对照。** 从 [stability](scripts/stability.py) 和[记分脚本](scripts/judgment_scoring_offline.py)入手，保留整份配置摘要用于审计，另按当时的判断契约、输入模式和研究实际使用的角色配置做对照。用[模型覆写](tests/test_model_profile.py)和[稳定性](tests/test_stability.py)样本验证：只换持仓模型，全档摘要变，研究对照组不变；换研究作者或复核模型能区分。缺少当时配置则标未知，不回填、不改变旧成绩、样本选取或恢复校验。
2. **再支持按任务覆写。** 研究作者、复核、资金决定、持仓分析、公告标注可共享默认值，也能单独更换。把[两类分类](docs/research.md#什么能发布)纳入模型配置，按用途分别验证误报、漏报和失败处置。旧覆写保持原效果，Web、CLI、runner 对同一任务解析一致；换一项不改变其他任务的实际模型。

### P1 从独立持仓分析验证 Skill 边界

先分离[分析指令](a_share_research/portfolio_analysis.py)与事实、授权、发布逻辑。用[同一组持仓样本](tests/test_portfolio_analysis.py)更换并回切指令，验证模型所见事实、工具权限、过期判断和结果去向不变，另评分析质量。再按研究作者、复核、公告标注、资金决定逐项迁移。切换时只选择已验证的指令版本，新任务记录所用版本，旧版本能回切。验证方法卡更新不改变在途研究的目录，不为统一格式改写完成条件。

### P2 跟随宿主 Pi 升级

保持[新进程跟随宿主](docs/operations.md#模型配置)，不另设生产版本锁或第二套发布流程。将版本解析和[非公开接口依赖](agent-runner/runtime.ts)限制在适配层。用[版本切换测试](tests/test_model_profile.py)验证在途进程不换版本、下次启动使用宿主新版；用[runner 测试](agent-runner/tests/runner.test.ts)覆盖模型解析、工具越权拒绝、会话、预算与中断。研究、快槽、公告标注均能运行；不兼容时明确报告版本和失败原因，不发布残稿。

### P3 用结果淘汰无效能力

从一次影响行动的真实误判出发，区分取数、工具、指令、模型和裁决错误，只改责任方。用同一组样本复验并给出保留、删减或回退的依据，再按[产品目标](DESIGN.md#产品目标与成功标准)追踪到期表现。能据此退役冗余引导且不降低事实、权限或裁决保障，才算完成一轮。
