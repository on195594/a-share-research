# 系统架构

**Pi Agent 负责智能执行，投资领域程序负责事实、计算和裁决。** 系统保持模块化单体，按能独立验证的投资任务演进，不按模型、提示词文件或进程拆分。见[长期原则](AGENTS.md#长期架构原则)与[演进路线](#演进路线)。

## 为什么治理架构

同一份建议，收盘时看能否行动，事后查当时依据，到期再看成效。三者共用原件，不共用“当前有效”标记。换入口不搬规则，换模型不改账本、政策或历史。判断含义变化须沿[判断归属](#投资决策的判断归属)核对下游。

## 一次任务如何运行

1. **受理。** [Web](a_share_research/web.py)、[外部 MCP](a_share_research/tools/registry.py) 与[定时任务](a_share_research/tools/scheduling.py)按各自身份调用同一业务逻辑。Pi / Hermes 经[客户端 Skill](skill/a-share/SKILL.md)接入。查账、计算、查回执无需模型。
2. **授权。** Python 处理器按任务和阶段选择材料、模型档、预算、工具与完成条件。[研究](a_share_research/research_mcp.py)和[快槽](a_share_research/fast_mcp.py)使用任务私有 MCP，不继承外部授权，不向模型开放记录调用等控制工具。
3. **执行。** [父进程](a_share_research/runner_process.py)启动 [Node runner](agent-runner/main.ts)，适配协议并限制[工作区](agent-runner/workspace.ts)和预算。Pi 提供模型调用、Agent 循环、会话和原生工具。
4. **验收。** 处理器按契约拒绝、退回或提交。下游只消费正式结果，作者交稿不等于发布，资金提案不等于可执行股数。

## 能力与替换边界

按问题、可见证据与工具、交付物、副作用和评估样本界定能力。处理器可共用实现，不共用权限。反复把交付当回款时，已有披露就改方法卡，缺材料就补取证工具；需要独立授权、预算或交付物才拆任务。

| 变化 | 归属与现行替换方式 |
|---|---|
| 如何完成任务 | 客户端 Skill 由宿主发现；服务端处理器显式提供[任务指令](#指令事实与程序契约)，不加载个人技能目录。 |
| 如何分析生意 | [方法卡](method-cards/)按问题检索，不绑定模型。[研究开始时](a_share_research/research.py)固定可检索目录。 |
| 可以调用什么 | 宿主按任务和阶段授权。文案、方法卡、模型输出不能扩权。 |
| 由谁推理 | [模型档](a_share_research/model_profile.json)按用途选择生成模型与分类器。[覆写与回切](docs/operations.md#模型配置)不改变权限。 |
| 什么可以生效 | [判断契约](a_share_research/contract.py)标识研究语义版本。买入资格与风控由程序裁决；线上风险参数调整与[激活](docs/operations.md#账户与政策)仅限所有者本人。 |

**Pi 与模型是可换的执行层；账本、事实、估值计算、政策裁决和发布是稳定核心。** 两者之间是能力包：[每项能力一个目录](a_share_research/prompts/)，放它的指令、判据、工具说明和字段说明。能力包只能经处理器向核心提交，不能改核心。

| 能力包 | 处理器 | 交付 |
|---|---|---|
| `research` | [研究 MCP](a_share_research/research_mcp.py) | 公司研究与独立复核 |
| `capital` | [资金决定](a_share_research/capital_decide.py) | 待裁决的调仓提案 |
| `portfolio` | [持仓分析](a_share_research/portfolio_analysis.py) | 去标识的当日解读 |
| `announcement` | [公告标注](a_share_research/announcement_labels.py) | 标题类别 |
| `external` | [外部 MCP](a_share_research/tools/registry.py) | 给外部助手的工具说明 |

- **版本由内容算出。** [`wording_version`](a_share_research/prompts.py) 对整个目录取摘要，随任务记录；不手写版本号。runner 自带文案由代码版本覆盖。
- **单独改、单独试、单独退。** 改动后用[试跑命令](README.md#能力试跑)在隔离副本跑一次，单独提交并发布，退回时只撤该提交。不做运行时热加载。
- **新增能力**：加目录和处理器，在 [Python 模型档](a_share_research/model_profile.py)登记角色、用途和限额。[Node 端](agent-runner/profile.ts)只认自己要用的研究阶段与限额，其余按模型档执行，不另列名单。

指令、方法卡、工具、政策实现和 [Pi](agent-runner/package.json) 随镜像发布。模型档在任务间切换：[写锁](a_share_research/model_profile.py)保护执行中的研究、扫描、快槽和待恢复研究，[扫描](a_share_research/scans.py)认领时选档，分批不重选。每次调用由 Node 记录实际加载的 Pi 版本。

### 指令、事实与程序契约

**解耦验收看替换结果，不看文件后缀。** 固定请求、证据、模型输出和时点，只改措辞再回切；允许指令、工具说明、审计摘要和忠实保存的展示文本变化。若工具参数结构、报告必填章节、数字是否需要举证、疑点分类或裁决随之变化，就是反向依赖。改字段、权限或判断含义不是改措辞，须沿业务契约验证。模型实际会怎样回答另做[能力对照](docs/judgment-validation.md#能力对照)。

- **指令与事实。** [任务指令](a_share_research/prompts/)说明任务、反证与交付；研究系统指令不拼入可变材料和预算。[事实格式](a_share_research/formats/)和工具回执给值、口径、约束与缺口，例如实际冲突的行标识和单位；怎样换算归工具说明。[研究入口](a_share_research/research.py)启动和恢复都使用冻结请求，不把指令写进证据。只有用户原问要求单独回答；续研、公告与初筛使用旧议程、公告处置和结构化触发条件，不生成代用户提问的文案。[数字核验](a_share_research/checking.py)不从问句或任务说明提取豁免。
- **交付与校验。** [解析器](a_share_research/memo.py)提供标题，[处理器](a_share_research/research_mcp.py)向模板传入可选值、时点与限额。模板可以解释选项，不定义或放宽它们。复核疑点存原因代码，对应说明和程序估值只在[复核指令](a_share_research/prompts/research/review.j2)中组装。
- **工具契约与措辞。** Pi 需要字段旁的说明，不代表它应该写在校验类型中。各能力包的 `tools/descriptions.json` 含用途和副作用；同目录 `*.fields.json` 描述参数。研究、[资金](a_share_research/capital_decide.py)和[外部 MCP](a_share_research/tools/registry.py)在导出 Schema 时用 [Pydantic 的生成接口](a_share_research/prompts.py)按本次工具的角色绑定字段，只写入 `description`。同一参数类型可在不同工具中有不同说明。仅显式指定的字段按模板渲染，数量、费率等从程序传入。[估值试算与提交](a_share_research/valuation.py)共用定价输入契约，报告的论据另从正文取得；研究工具不再根据 Schema 形状切换采样方式。外部另有[发现指引](a_share_research/prompts/external/instructions.j2)，回执里的网页 `path` 由 [MCP 边界](a_share_research/tools/remote_mcp.py)补成 `page_url`。
- 方法卡讲分析方法，不是公司证据。分类题干旁的 `*.criteria.json` 只解释选项。[加载器](a_share_research/prompts.py)按程序声明的键检查、排序工具说明和判据，不能靠改文案增加工具或类别。[研究处理器](a_share_research/research_mcp.py)验收答案、判断是否阻断；[公告标注](a_share_research/announcement_labels.py)由模型判标题语义、程序核对完整性并决定严重度。
- [研究](agent-runner/research.ts)和[快槽](agent-runner/fast.ts)用 Pi Schema 核对[运行时文案](agent-runner/prompts/)并限定可替换变量，通过 Pi 的 `prepareNextTurnWithContext` 和 `steer` 按需追加，不改系统指令。触发、计费、权限与结束条件仍由程序控制。[私有 MCP](a_share_research/runner_mcp.py)只负责协议和回执。工作区文件布局只由 [Python](a_share_research/workspace.py) 定义，runner 原样上报作者打开的路径，由宿主判定是否已读原文。

### 三种身份不能互换

| 问题 | 依据 |
|---|---|
| 当时用了什么 | 任务与调用记录关联整档摘要、代码、用途和实际回执。持仓、资金和公告记系统指令来源、能力包版本与实际发送的摘要；研究任务分开记指令包与模型可见工具的摘要，另记作者与复核系统指令摘要、分类问题摘要。缺失的实际模型或 Pi 版本不能拿预期值补齐。失败与重试照计[用量](a_share_research/reading.py)，不为留痕复制私有输入。 |
| 能否接续 | [研究恢复](docs/research.md#什么能发布)须核对原身份、期限、剩余预算及冻结内容，无法核实就停止。扫描和[快槽](#快槽执行器)中断标失败，不自动重复付费。 |
| 哪些结果可比 | [历史观察](scripts/research_cohorts.py)按冻结研究角色及相应契约和输入口径比较，无关换档不拆组、不重选首份。[主动实验](scripts/stability.py)另核单变量和固定条件；缺实测证据或同时变化多项，不作单变量归因。分组相同不授权恢复。 |

## 投资决策的判断归属

| 问题 | 从哪里改 | 常见误判 |
|---|---|---|
| 成交、现金和持仓 | [账本](a_share_research/account/ledger.py)与[持仓周期](a_share_research/account/cycle_store.py) | 资产截图、建议、模拟 |
| 当前监控 | [account_view.is_current_monitor](a_share_research/policy/account_view.py)核回执类型、账户水位、有效政策身份与激活号 | [查当前、查历史、据此试算](#资金决定回路)的取法不同 |
| 公司质量与价格 | [研究](docs/research.md#估值与立场)分别给公司分档和价格立场，[stance](a_share_research/stance.py)取单卡门槛 | 持仓成本、事后收益、用现价高低给公司分档 |
| 是否提示研究机会 | [research_cards](a_share_research/policy/research_cards.py)按分档、立场等筛选机会理由 | 没有提示不等于禁止开仓 |
| 个股买入资格 | 新仓看[同期双卡](docs/judgment-validation.md#同期盲研与开仓就绪)，加仓由 [capital_material](a_share_research/capital_material.py) 查当前有效盲研单卡的立场与价格 | 公司分档、排序、近价、二检名额、检查点均不能代替资格判断 |
| 变动理由与执行量 | [模型提案](a_share_research/capital_decide.py)解释为什么，[政策裁决](a_share_research/policy/portfolio_scenario.py)决定能执行多少 | 申请量不是裁决量 |
| 成效 | 分开看[实盘净值](a_share_research/account/nav.py)与[建议增值](docs/judgment-validation.md#资金建议记分与成交匹配) | 未匹配不等于主动放弃 |

## 能力与状态归属

[同一镜像](compose.yaml)：Web、慢槽（研究、扫描、初筛）、[快槽](#快槽执行器)（资金决定、[独立持仓分析](#独立持仓分析)、空闲记分），共用 SQLite WAL。Web、MCP、定时任务和模型工具可裁剪展示，不得另算。

- **单向依赖**：[分层测试](tests/test_layering.py)检查导入无环。账本、盲研核心、通用 runner 和持仓分析连间接也不得触及政策或资金决定。候选发现只经 [policy/state](a_share_research/policy/state.py) 读板块权限。盲研核心不直接导入账户；政策不反调资金或入口，资金快照不依赖总览。知仓研究的输入由 [holdings_context](a_share_research/holdings_context.py) 冻结，总览只展示同一账本投影。
- **边界校验**：请求、模型输出、存储读回时校验，内部复用已验证对象。缺失、合法空值、损坏分开处理，意外错误不得伪装成无数据。
- **事实只存一份**：财务表、历史序列和公告原文按内容编号存入 [`facts`](a_share_research/facts.py)，写入后不改；报告和已结束任务的材料只留引用，读取时还原，缺失或损坏即报错。运行中的材料整份留在任务行，结束时才分离。
- **短事务**：行情和模型在写锁外；提交在锁内复核所依赖的权限和版本，变化时重取或拒绝。[账户凭证](a_share_research/account/evidence.py)按内容哈希存放，入账只查原件在场，备份和完整性检查重算哈希。
- **历史不补写**：冻结原文，当前状态另算。读旧记录和幂等重试沿用原格式，不补今天的政策、行情或模型判断。

## 快槽执行器

单个串行 [Worker](a_share_research/worker.py) 只管顺序与停机：按注册顺序让各处理器领任务，资金决定优先。[资金任务](a_share_research/capital_decide.py)结束时（包括失败）推进此前建议的记分，全部空闲时再做例行记分；记分失败不推翻裁决。排队数据证明串行不够之前，不加并发、分槽、常驻服务或队列。

- **处理器持有业务。** 每类任务在 Python 静态登记一次：`run_one` 短事务领取、锁外执行，`recover` 只处理本类中断。取材、授权工具、校验和提交都在处理器；中断标失败，不自动重复付费。
- **每个快槽任务新建一个 Agent。** [fast runner](agent-runner/fast.ts)按处理器提供的工具和完成条件执行，不调度任务；慢槽扫描的[公告标注](a_share_research/announcement_labels.py)也用它，每批只许一次请求。宿主逐次校验工具权限、参数与任务状态；每次模型请求（含重试）计入预算。
- **只有两种完成条件。** 资金决定和公告标注以宿主接受提交工具为准，之后不再追加调用；持仓分析以正常结束的非空末条正文为准，Python 复核业务条件后原子发布。耗尽、截断、超时或取消都不发布残稿。新任务装不进这两种才扩协议。
- **业务表是任务状态的唯一来源。** 视图 `fast_task_activity` 汇总在途，供发布检查与排空判断，不另存排空状态。[接单开关](docs/operations.md#快槽接单开关)只停新受理和失败重试，不中断在途。

## 独立持仓分析

回答“哪笔持仓最值得重新审视、什么证据会改变判断”，与决策回路隔离。

- **指令由处理器指定。** [AnalysisSession](a_share_research/portfolio_analysis.py)在任务开始时读取一次，缺失、越界、空白或损坏即失败，不回退到内嵌副本。替换时用[相同事实和公开证据](tests/test_portfolio_analysis.py)核对请求、拒绝行为和结果去向。
- **事实由程序算。** [portfolio_facts](a_share_research/portfolio_facts.py) 核绑定账本与版本，未核实即停止；经[行情网关](#行情网关与-tushare-provider)按行情源标注时间取价；过期、超前或跨公司行动的价格拒用，不把新账本与旧价拼接，缺价不报依赖它的合计。逐股当日贡献含清仓与分红，合计须与扣除净入金的账户盈亏核对。空仓或全部缺价不调模型。采价和推理在锁外，提交前复核权限、绑定与版本。
- **模型只见去标识事实。** [字段说明](a_share_research/prompts/portfolio/facts.fields.json)由持仓分析会话在发送前加入，不进入事实模型或落库快照。模型可见标的、每股数据、占比、时点和缺口；不见账户标识、绝对金额、凭证、交易理由与聊天，不读研报、持仓论点、监控、资金建议和上次分析。[按需取证](a_share_research/portfolio_evidence.py)只开公开数据源，限本轮持仓及对照。
- **结果不回流。** 不写账本、研究、监控或资金决定，不影响开仓资格与记分。之后入账即标过期；查回须核当前账户访问权。

## 资金决定回路

1. [受理](a_share_research/service.py)：`request_capital_decision` 按资金范围与收盘日复用任务。失败重试原任务；完成后只有新入账或冲销流水才按新账本版本追加。只读已发布研究，不派研。
2. [冻结](a_share_research/capital_snapshot.py)：采价后复核日期、账户水位和政策激活。合并当期监控提醒与按收盘价和账本止损线判定的价格止损，[提案](a_share_research/capital_decide.py)须逐项回应。缺当期监控仍按账本算风险。持仓论点只取生效版本。紧邻前案的可执行目标、当时理由和推翻条件随[成交匹配](a_share_research/capital_execution.py)冻结，按本轮时点和账本批次截断。换仓后仍看执行历史，但不把旧委托套在新仓位上。
3. **裁决**：试算、主案、备选共用 `adjudicate_plan`。按冻结持仓逐笔绑定框架，未确认行业框架不开仓，不假定前一笔已获准。方向取净量，[费用](a_share_research/core/trading_costs.py)按原腿先卖后买，用 `Decimal` 结算。只重验紧邻前案的可执行腿和原有效期，维持或全拒绝不向前找。宿主以扣费后预期差和 ±3pp 漂移划分取舍类别，代价超过误差的主案须引用[冻结依据](a_share_research/capital_material.py)（原样延续已核验的前案除外）；账本未变而改变前案（含维持）的可执行净股数，须引用宿主标定的新依据。两条要求由[同一函数](a_share_research/capital_recommendations.py)算出，试算返回可满足的编号，提交时据此核对。结论和预期未实质变化的重跑报告、重复的复查项（第二档止损除外）不算，避免同样的事实反复推翻决定。维持始终可选。
4. [提交](a_share_research/capital_decide.py)：事务内复核任务仍在执行、账户水位与有效政策激活未变，将[建议](a_share_research/capital_recommendations.py)与任务完成一起提交。相同 `request_id` 须匹配事实快照、提案、裁决三份规范原文及收盘日、账本版本。

[资金材料](a_share_research/capital_material.py)按同期限、同名情景展示相对维持的扣费后差额。试算按裁决后的逐股净变动衡量仓位，费税和含滑点成本率按原腿总成交额计算。小额偏好和证据方向交给[决策者](a_share_research/prompts/capital/system.j2)权衡，不作为下单下限或估值资格。

**监控回执怎么取**（[跨入口回归](tests/test_capital_snapshot.py)）：仅推进分红核查不改变水位，同一政策重新激活则使旧回执失效。

- 资金快照和知仓快照用 `current_monitor`，只验最新一份，失配不回捞。[总览](a_share_research/overview.py)保留最新原件，按[同一判据](#投资决策的判断归属)展示失效原因。
- 历史详情按编号取原件，不要求现在有效。[定仓和情景试算](a_share_research/policy/service.py)新请求也按指定编号取，但须通过当前判据，且原风险参数与生效版本一致。

## 行情网关与 TuShare Provider

Python 应用的外部网络访问收在 [core/providers](a_share_research/core/providers/)（发布器本机探针除外）。[market](a_share_research/market.py) 统一取数、限流、缓存和校验。

**能估值不等于能交易。** 正常、停牌、未知三态不可合并，同日全天停牌证据优先。持仓缺报价才查不复权日线，仅证实全天停牌可沿用前收；无法估值则快照失败。候选不回查旧价，趋势和宽度缺值不补零。资金买卖含基准仓均须有效报价且 `suspended=false`；止损另核流动性，模拟按成交日核实。

## 从一次决定到下一次改进

[首页、建议详情和复盘](a_share_research/overview.py)分别回答三个问题。Web、MCP 与定时摘要可以按权限裁剪，同一时点的事实和行动条件不能因入口而异。

- **现在能用吗？** 最新任务失败不抹掉上次建议。快照后有入账或冲销、改变全部过期、政策身份或激活号不符或无法核实时，建议不再适用。入账以批次号为界，旧快照缺批次号才按时间比较。部分到期逐项标明，不重新裁决或回捞。
- **当时为什么？** 按建议编号取原裁决及其引用，不拿新报告补缺。新研究单独受理，私有上下文不进盲研。
- **结果怎样？** [模拟](a_share_research/capital_scoring.py)按原建议推进；[成交匹配与增值](docs/judgment-validation.md#资金建议记分与成交匹配)跨建议计算，查单笔也沿用全组匹配结果。

## 演进路线

**从会改变行动的错例出发。** 先定位事实、方法、指令、模型适配还是程序裁决，只改权威来源。独立替换是能单独改动、验证和撤回，不要求另建服务或支持热加载。下一项跨模块改造须有反复出现的判断错误或可复现的维护障碍；没有证据不扩展框架。

1. **先验证能否替换。** 按[能力对照](docs/judgment-validation.md#能力对照)固定样本、证据库存、其他用途及运行时，分别验证原版、候选、回切。等价迁移先比实际请求和行为，再另行改进判断。改语义须核对下游和契约版本。
2. **检查维护成本与退化。** 无关任务不应被迫联改；不得改变授权、拒绝条件、历史报告、原裁决、选样或成绩。新增共享层须说清替掉的重复路径。无法解释差异或无法独立撤回时，按[发布与恢复](docs/operations.md#生产发布)回切；移除对照验证不再需要的引导和兼容路径，不留双轨。
3. **用正式样本判断价值。** 按[本地复盘](README.md#本地复盘)核对收盘建议是否回应复查、换案有无依据、合理调仓是否被误拦，再跟踪执行和到期成绩。结构验证、预检和分段模型对照不能代替[投资效果](DESIGN.md#产品目标与成功标准)；历史缺材料时保留未知。
