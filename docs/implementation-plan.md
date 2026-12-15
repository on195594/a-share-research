# 实施计划

## 投资决策架构减熵方案

基线 `2bbf87c`（2026-12-15）。长期规则见[投资决策的判断归属](../ARCHITECTURE.md#投资决策的判断归属)，实盘和模拟的评价见[记分规范](judgment-validation.md#资金建议记分与成交匹配)。本节只安排需要改变的路径，不要求先重排目录、引入框架或改数据库。

### 交付状态

| 包 | 基线缺口 | 状态及验收依据 |
|---|---|---|
| M1 | `overview.current_attention` 核对账本水位，`capital_snapshot.freeze` 选回执时核对政策身份与激活编号，未比对回执的账户水位 | 已完成；`make test`（3356 passed, 4 skipped）、`make check`（ruff/ty/layering 5 passed）、`make policy`（含真实样本 497 passed）、prod 备份只读核验 3 条监控与 `registry.inspect` 0 异常 |
| M2 | `overview._origin` 按单腿而非同标的累计卖出量分类 | 已完成；定向 5 组测试（187 passed）、`make test`（3363 passed, 4 skipped）、`make check`（ruff/ty/layering 5 passed）、prod 备份混读 11 条历史合计零漂移并验证新增拆单写入与 `integrity` 0 异常 |
| M3 | `validation.opportunity_samples` 从末轮调用消息还原候选证据 | 已完成；定向 4 组测试（213 passed）、`make test`（3367 passed, 4 skipped）、`make check`（ruff/ty/layering 5 passed）、prod 备份隔离核验 15 条历史样本零漂移及无 `calls` 新格式复盘与 `integrity` 0 异常 |
| M4 | `previous_change` 传入收盘日、净股数和有效期，未提供旧方案按今日条件的重估 | 已完成；定向 6 组测试（179 passed）、`make test`（3372 passed, 4 skipped）、`make check`（ruff/ty/layering 5 passed）、prod 备份核验 `#1`–`#12`（`ledger_status='unknown'` 且 `integrity._check_capital` 0 异常）及隔离真实模型回放（`#11` 调用 3→2、费用 62.96→12.70 元，按 `expired`/`ineligible` 标出 `#10` 不可行；`#5` 同步暴露 `#4` 缺 `original_day` 估值与 `002468` `ineligible`，`keep.vs_previous.comparable=False`） |
| M1–M4 审查整改 | Codex 审查发现的 M1–M4 10 项边界与不变量问题（`P1-1..5`、`P2-1..5`；`P1-6` 既有同键成交匹配问题不属本次范围） | 已完成；补齐政策窗口失效一致性、`integrity` `origin` 语义与 `CandidateEvidence` 门槛张数校验、同秒回退与执行腿识别、`None` 门槛槽位、统一 `as_of` 截止线、逐股公告覆盖与 `vs_previous` 单次裁决及首页展示；定向 8 组（319 passed）、`make policy`（含真实私密样本 499 passed）、`make check`（ruff/ty/layering 5 passed）、`make test`（3377 passed, 4 skipped）与 prod 备份只读核验（`integrity` 0 异常、`#1`–`#12` / `capital_scores` 11 行 / `opportunity_samples` 15 样本 0 异常）全数通过 |
| M4 瘦身与性能优化 | 删除冗余旧方案上下文构建与重复裁决/复利计算、合并 N+1 证据查询、评估无需引入新生产依赖 | 已完成；未新增生产依赖；删 `prior_plan_context` 与 `include_vs_previous` 开关；`postings_since`/`previous_change*` 直接接收 `Snapshot` 并下推 SQL 上界裁剪；`_prior_evidence_changes` 按需拉取 `reports` body 并批量查 `scan_events`/`disclosure_checks` 且单趟计算 `_scan_covered_codes`；`_compare_against_previous` 直算 `_compound_portfolio` 并复用 `prev_eval_cache`、`current_adj` 与 `found['legs']`，不可行时省略备选方案 `vs_previous`；定向 8 组（308 passed, 2 skipped）、`make policy`（499 passed）、`make check`（5 passed）、`make test`（3377 passed, 4 skipped）与 prod 备份只读核验（`integrity` 0 异常、`#1`–`#12` 建议、`capital_scores` 11 行、`opportunity_samples` 15 样本及既有旧格式 `#1`–`#5` missing）通过 |

先交付 M1、M2，分别验证、分别可回退；再按实际收益复审 M3、M4。下文是各包规格，**待实施不等于已支持**。每包按[实施与验证原则](#实施与验证原则)在本表记录实际测试或回放结果。历史阶段和待观察项不是第二份排期。

### 要解决的两个已复现问题

| 隔离实验 | 基线结果 | 必须成立的业务规则 |
|---|---|---|
| 在 `test_freeze_reprices_after_concurrent_purchase` 中观察同一监控回执；采价中入账，账本 v1 → v2 | 首页弃用 v1，资金快照仍引用 v1，模型材料仍含 1 条旧预警 | 同一账本水位和政策下，所有当前入口对同一回执的适用性判断一致；历史详情仍可查 |
| 持有 500 股、收盘 10 元、止损线 8 元、现金 5,000 元、账内资产 10,000 元、单股/组合上限 9%/20%、滑点 10bp、账外现金 0。按当前裁决得参考减仓 100 股 | 卖 200 股归 `ai`；同一建议拆成 100 + 100 股归 `host` | 同一裁决卖出总量不因拆单改变归因；分笔费用可以不同 |

两例是隔离验证，不代表已发生线上损失。现有测试通过并不覆盖这两个跨模块结果。实施时先增加业务断言，确认旧代码因上述差异失败，再改实现。

### M1：统一当前监控的适用性（P0）

1. 在 `policy/account_view.py` 下沉并统一当前监控适用性判断函数（`mode == 'service_monitor_capture'`、`capture_context.source == account_watermarks`、且 `identity` 与 `activation_id` 匹配生效政策；复用现有水位对分红核查进度的豁免，不另设时间阈值或 `is_current` 存储列）。区分三种场景：**按 ID 读历史**、**按显式 `parent_id` 校验父回执**、**取当前最新可用监控**。`overview._saved_monitor` 改用共享查询/判断（无生效政策时只读总览返回空引用，不抛出 500）；`policy/service.py._derived` 复用该适用性判断，同时**保留**鉴权、幂等短路、按显式 `parent_id` 读取（不替换为“取最新回执”）及 `parent['input'].get('risk_policy') == manifest['parameters']` 参数校验。
2. `capital_snapshot.freeze` 在采价后复核账户与政策的同一读事务中选监控，传入已核实的水位与激活记录。没有适用回执时冻结空引用，资金材料 `monitor=null`；本次止损预算仍按当前账本裁决，不能把无回执说成无风险。不得回捞更早回执，损坏回执沿用原错误语义。
3. 首页 `portfolio_alerts`、组合 `current_attention`、公司及知仓摘要（含 `overview.holdings_snapshot` 传入知仓研究的 `monitor`，免升 `JUDGMENT_CONTRACT` 并补过期监控对照测试）以及模板 [`_overview.html`](../a_share_research/templates/_overview.html) / [`overview.html`](../a_share_research/templates/overview.html) 中表示**当前**的内容改读同一判断；保留带版本和日期的历史引用及详情。删除 `capital_snapshot → overview._saved_monitor` 依赖和展示层的独立水位比较。政策层不反向依赖资金或页面。

**验收**：正常时两个入口引用同一 ID；并发入账后均不采用旧提醒，`evidence_refs.monitor_evaluation_ids=[]`；对同一政策重新激活、持仓论点修订、观察水位变化分别验证失效，仅分红核查进度变化不失效。补充 `_derived` 派生评估负例（`parent_id` 过期、政策参数不一致或非监控回执均拒绝）。旧详情仍可读，损坏回执不能静默通过。扩展 `tests/test_capital_snapshot.py`、`tests/test_policy_ledger_monitor.py`、`tests/test_overview.py`；同步 [设计](../DESIGN.md) 和 [架构](../ARCHITECTURE.md)。

### M2：按经济变动归因，按交易腿结算（P0；不依赖 M1）

1. 在 `capital_recommendations.py` 从主提案**全部变动**的裁决腿按代码、方向汇总正的 `executed_shares`。复用这份汇总派生 `net_trades` 和可执行持仓方向，申请方向仍取申请量。原腿的顺序、索引、整手调整、税费、有效期、筹资及止损不变，不把汇总后的腿送回结算。
2. 沿用整份建议二分类：有可执行腿、全部为卖出、每只股票都有非空 `required_shares` 且累计卖出不超该量，才是 `host`；否则有可执行交易的改变归 `ai`。混合买卖不得净额抵消后冒充宿主减仓。纯维持、全拒绝不贡献增值。不拆分收益，不把参考减仓改成强制卖出。
3. `decision='change'` 的新建议（含全拒绝变动，沿用当前 `ai` 标签且不计增值）由宿主在 `save` 落库前强制覆写/拒绝外部传入并派生写 `ruling.origin`（`keep` 维持建议省略该字段），随原内容哈希冻结，模型不得填写。`overview.capital_scores` 优先读冻结分类，不再运行 `_origin`。旧记录缺字段时仅由资金记录读取入口保留原逐腿分类；不能因读历史改变已公布合计。对已存在的 `request_id` 按原冻结格式校验重试，不重写旧哈希。
4. 区分三个用途：展示变化用净股数；本金去重仍用 `(origin, book_key)`；实际成交匹配保留原方向、标的、持股及有效期语义（同一建议拆腿 vs 单腿时 `overview.py` 成交重复匹配键保持区分）。**不把三者合成一个万能决策 ID。** 本包不调匹配窗口、不重算历史模拟。

**验收**：通过真实 `validate_legs → adjudicate_plan → save → capital_scores` 验证上表两案均归 `ai`；卖 100 股归 `host`。覆盖跨 `changes` 拆单、腿顺序、部分拒绝、全拒绝变动（标为 `ai` 且不计增值）、买卖并存、多标的中一只超额。原逐笔费用与模拟成交不变；保留 `tests/test_overview.py::test_capital_scores_book_dedup_independent_of_trade_repeat_key` 的合计、匹配和冻结池断言；新旧记录读取可在同一次发布前于隔离库一次性验证。同步[资金建议记分与成交匹配](judgment-validation.md#资金建议记分与成交匹配)和收益页口径。

### M3：未选机会从决策记录复盘（P1；与 M2 分开交付）

- **写入**：区分宿主必填快照表 `snapshot.candidate_closes`（保存 `capital_material.prepare` 选入候选收盘价）与 `capital_material.for_model` 裁出的模型实际可见子集。以最终成功会话实际可见的候选和宿主预计算为准，在 `CapitalSession._freeze` 将最小结构化候选证据作为 `snapshot` 的新增可选字段冻结，包含维持建议。按模型可见候选保存当时名称、门槛与对应立场、确认状态、试算结论或阻碍码，并按模型可见候选核对收盘价（对照 `snapshot.candidate_closes`）、就绪状态（`ready_codes`）和主裁决腿；在 `capital_recommendations.save` 中参照 `posted_batch_id`，仅当该新增证据字段为 `None` 时通过 `SNAPSHOT.dump_python(..., exclude=...)` 显式排除键名，以区分“旧记录缺键”与“新记录空集合”，保证旧记录原序列化与哈希不变。拒绝缺字段、重复代码及与快照矛盾的新记录，不复制提示词或整份卡片。
- **读取**：`validation.opportunity_samples` 直接读校验过的冻结证据。新格式空集合表示当时无候选；旧格式无此字段才按原末轮调用读取，缺材料仍列缺失。新字段损坏必须报错，不能退回消息或查最新研究。移除新记录对 `calls[*].messages[1]` 的依赖，旧格式解析只留一个入口。
- **验收**：扩展 `tests/test_capital_decide.py::test_near_miss_is_not_an_opening_or_a_new_research_assignment`。仅在隔离副本移除或重排调用消息，验证新记录的候选、阻碍、入场日完全一致；失败重试不得串入首次材料。旧样本逐条对照 `validation --opportunities`，保持同日末份、公司/月/阻碍去重和 20/60/120 日口径。同步[判断验证](judgment-validation.md#收盘未选机会复盘)和 `integrity.py` 的新记录校验。

### M4：让模型比较同一时点的可行方案（P1；依赖 M2）

- `previous_change` 保持从紧邻上一份决定出发、遇维持或全拒绝即停止的语义（不越过维持向前补捞），并统一 Web/MCP 与模型材料的同日被替代过滤（显式传入 `close_day` 限制）。完整账本相同不证明未执行；扩展 `postings_since` 支持“上份快照水位 → 本次冻结水位”的上下界区间及截至本次冻结水位的有效冲销视图，防止未来冲销倒灌历史建议页；有新增、冲销或证据不足时不下“尚未执行”结论，同步更新 [`overview.capital_recommendation`](../a_share_research/overview.py) 与模板 [`home.html`](../a_share_research/templates/home.html) 中“上次未执行”的表述。
- 从上一份裁决按索引取实际可执行腿及数量，并通过将 `ruling.legs[*].index` 与展平后的 `proposal.changes[*].legs` 及 `snapshot.holdings[*].framework` 关联来还原原框架（复用 `capital_simulation.start` 同一解析逻辑，不用净股数反推交易）。按 `validate_proposal` 检查原交易腿 `valid_until`（相对今日是否过期），再用今天的研究资格、政策、价格和费用重走 `validate_legs → capital_material.rule` 复核原数量与资格，只做只读对照，不延长旧有效期。旧方案若不再可行，返回具体阻碍，不把被拒后的残余腿当原方案。
- 在 `evaluate_legs` 和宿主备选中给出“本次方案 − 旧方案今日重估”的同期限扣费期望差、保守差及现有漂移参考。对“本次方案”和“旧方案今日重估”强制传入同一个 `horizon_override` 使用同期限折算（避免各自调用 `compare_plan` 各取不同期限）；缺必要估值、不可比或无旧方案明确留空。原建议当日数值单列，不跨日期直接相减。证据变化只引用可核实的报告、披露和门槛变化；未知不等于未变。
- 删除 `prompts/capital_decide_system.j2` 要求模型自行推断未执行、复原原腿和跨期算差的指令。模型只解释是否值得改变及推翻条件。保持最终提交的硬裁决、调用预算和认知隔离，不增加模型阶段。

**验收**：同一方案同一时点差额为零；覆盖“中间有维持”“历史页之后才冲销”“混合有效期”“两方案原估值期限不同”以及换价未换卡、换卡未换价、今日失去资格、筹资腿失效、重新入账后持仓恰好相同、缺旧估值，分别给出可复算结果或明确缺口。隔离回放一次真实连续建议和一次正常维持，对比调用轮次、已知费用和不可比原因，不用模型措辞相同作为通过标准。

### 两项只在证据充分时扩展

- **行情与执行**：先用真实缺报价日及确认全天停牌日对照 `market.holding_quote`、`capital_snapshot.freeze` 与 `capital_quotes.Session`。若无停牌证据却对外断言停牌，改由行情边界分别给出估值价及日期、可交易性和原因；缺证仍禁交易，无可信估值仍失败。另用涨跌停、筹资卖出失败、开盘跳空核对模拟与原裁决差异，区分已约定的模拟假设和未授权的方案变化，不强行合并事前与事后引擎。
- **投资反馈（M2、M3 后）**：在[原复盘窗口](#复盘时如何决定是否继续投入)用现有查询按渠道列出首卡 → 双卡就绪 → 有可执行方案 → 建议买入 → 账本匹配的数量、分母和缺失。分开统计未试算、被政策阻止、未选、未匹配及部分执行；没有采纳凭据不推断动机。研究对机械池、建议对维持、账户对中证 800 全收益分别评价，不把三种超额相加。共同风险暴露先复盘真实集中事件，不增硬门槛或新仪表盘。

### 实施与验证原则

1. 建议按 M1 → M2 分步推进（优先先写失败用例定位跨模块差异，再改实现），每包跑通受影响定向 pytest（如 M1 跑 `test_capital_snapshot.py`、`test_policy_ledger_monitor.py`、`test_overview.py`；M2 跑 `test_capital_recommendations.py`、`test_overview.py`、`test_capital_simulation.py`）与 `make check`（涉及 `policy/` 时加 `make policy` 确认真实样本非跳过）。
2. 新口径只作用于新冻结记录，旧记录在隔离库核对混读兼容、幂等重试与历史合计零漂移；允许随业务探索在隔离副本快速试错，不强求保留多份静态归档、另起独立审查或额外工作树。
3. 发布前如已有同库混合测试与冻结读回归验证，即可按[运行手册](../README.md#部署政策校验与回退)走标准发布；发布前自动备份全量 SQLite 与 `.bundle`，足以支撑同 Schema 回退。

## 既有四阶段架构减熵计划（第四阶段按实际收益取舍）

以下为基线 `20fe32e` 起的历史决策与取舍。旧阶段编号及 P0/P1/P2 不表示当前顺序；重启延期任务须重新指出具体反例和可删除的重复路径。

### 第一阶段：已由 `fca5827` 完成

4 类业务冲突已在 `fca5827`（2026-12-12）中修复，验收样本由测试固定：
- P3 到期复核：原线 7.50、现线 7.901、现价 7.80，正文不建议执行，见 `tests/policy/test_monitor_engine.py::test_due_review_uses_original_stop_for_advice`。
- 冻结监控：冻结线 8、报价 7.90，拒绝替换基线的自洽结果，见 `test_read_snapshot_rejects_internally_consistent_substituted_basis`。
- 资金动作：提案方向按申请腿推导、可执行方向按裁决腿推导，见 `tests/test_capital_recommendations.py::test_holding_actions_follow_requested_and_executed_quantities`。
- 停牌记分：仅 13:00–13:30 停牌且缺日线时按行情缺失处理，见 `tests/test_screening_entry.py`。

### 第二、三阶段：已由 P1/P2 取代

审查基线 `f6a55ff` 的减熵复审改从根因处理重复校验和字符串编解码，原第二、三阶段任务不再单列：

- **P1 报告正文类型化**（`e877d3a`）：`save_report()` 落库前严格校验正文，`report.load_report_body()` 为唯一读取入口并升级历史形状；下游删除逐字段 `isinstance`/默认值防御。生产副本 244 份报告的冻结正文、页面、卡片、报告接口、政策卡及冻结记分输入零漂移。
- **P2 资金任务键列化**（`bd24a2d`）：迁移 v33 把 `scope`、`close_day`、`ledger_version` 存为列并从旧键回填，运行时不再解析 `request_id`；`request_id` 仍是格式不变的幂等键。

### 第四阶段：只调整有明确收益的职责边界

**减熵目标：每项获准迁移至少消除一条具体绕行或一份重复实现，旧路径不再保留；不设搬迁数量指标。**

- 对照[架构约束](../ARCHITECTURE.md#能力与状态归属)核实账户与政策的依赖方向，纠正文档与实际允许范围的差异。查询层允许读取政策身份，不为目录整齐强制迁走。
- 按实际调用链评估定时任务状态流转（资金任务键编解码已由 P2 取代）。能证明收益才迁移，并用迁移前后调用清单与入口回归验收；不重排全仓目录。
- **延期**：不把重写 `tests/test_layering.py` 作为交付项。只有替代方案更简单且能拦截原有违规反例时，才考虑替换现有检查。

### 反熵增复审（2026-12-13，基线 `01b9d0d`）

判据：一个事实只存一处，输入只在边界校验一次，一类约束只由一种机制执行。

- **已做**：工具模型已约束的分页参数和研究工具参数，不再在 `ledger.events`、`cycle_store.history`、`conditions.macro`、`sources.announcements` 内部复查；`cycle_store` 版本 CAS 只比较值（`Version` 为 `StrictInt`）；`Gate` 不再校验内部常量。边界负例见 `test_tools_account.py`、`test_research_tools.py`。保留 `policy/service._request` 与 `registry._check_expected_id`：传 `None` 会跳过 `_active` 的 CAS，且属于 F 档。
- **已做（续）**：提示还原只保留 `db.resolve_prompt` 一份实现，`call_prompt` 与 `integrity` 的 O(N) 巡检共用；删除 `integrity._resolve_call_prompt`。
- **已做（所有者 2026-12-13 确认）**：独立二检准入从逐版本白名单改为最低版本 26 加撤销集合。升契约漏改白名单曾会静默关闭独立二检；现在新契约默认继承准入，不兼容版本须显式撤销。
- **评估后不做**：
  - 提示词改为逐条压缩全文：以 `explore-call-chain.json.gz` 的 3 轮实测，全文 zlib 共 113 KB，增量链 124 KB。全文每轮都包含前序消息，长工具循环下逐条压缩近乎平方增长，增量链线性增长，因此保留增量链格式。
  - `reports.coverage`、`runs.replay_of` 改生成列：coverage 依赖 `json_each` 子查询，SQLite 生成列不支持；replay_of 已由触发器维护，改生成列要重建 `runs` 表，收益只是删两个触发器和一条巡检。
  - 读取时兼容垫片集中化：复核确认已分别收在各记录的唯一读取入口（`load_report_body`、`stored_run_request`、`Capture` 的 `BeforeValidator`），`legacy` 合同态是向用户展示的业务状态，不是垫片。
  - 用 import-linter 取代 `test_layering.py`：平铺包的分层仍需同样的模块清单，子域规则是逐边特例，改写后并不更简单。
  - 研究工具改用 Pydantic 直接校验：导出的 JSON Schema 本身就是对模型公开的单源契约，直接用 Pydantic 校验会改变 null 处理与回传给模型的错误文本。
  - `ty` 全包检查：现有 539 条诊断，且无基线机制。
  - 精简 ARCHITECTURE 数值细节：抽查限流、采集超时、表数与回溯天数均与代码一致，未见漂移。

### 按任务验收

- 按[分层验证与发布](../AGENTS.md#分级验证与发布)推进，上述样本不替代回归测试。出现无法解释的历史漂移、权限或隔离退化时，暂停受影响任务，不阻塞无依赖任务。

## 资金决定 P0 校正（2026-12-14，基线 `09d5ff9`）

从用户与投资视角复审线上资金决定（建议 #4–#11、记分与组合总览）后，两项按 D2 交付，不升判断契约、不改 policy/。
- **加仓门禁**（`7c52b63`）。目标：存量加仓与新开仓采用同一估值标尺，消除“新开仓要双卡达门槛、加仓零门槛”的绕行。样本：12-04 至 12-11 六份建议连续加仓 002050，卡片等价格门槛 33.37、收盘 33.41 起。里程碑：材料 `add_ready` → 快照 `addable_codes` → `validate_legs` 拒绝 → 宿主备选不生成，见 `tests/test_capital_snapshot.py::test_adds_to_a_holding_need_its_blind_card_buy_threshold`。周期论点里自由文本写的“冻结加仓”（如 002050 的 ROE 门禁）仍未结构化，留待所有者决定是否进入周期基线。
- **增值去重**（`cd729dd`）。目标：合计只反映可被同时采纳的资金。同一冻结账本（归因、持股、账内现金）只计首份已模拟且有可执行腿的建议；`repeat_of` 在成交匹配中仍串联全部可执行重复建议。样本：12-01 至 12-11 AI 合计 1,529.61 元由约七份同向换仓相加，见 `tests/test_overview.py::test_capital_scores_sum_each_unexecuted_book_once`。冻结检查点与逐条差额不变，只改汇总口径。
- **审查顺带项（当时验收手段）**：每日简报持仓列表改用 `stop_phrase`（F 档，私有政策样本须在主机补跑 `make policy`）；止损行按偏离幅度分行属 `6d392ab` 预期，由测试固定；当时由 `SECOND_CHECK_REVIEWS` 记录二检结论、由结构测试约束分页调用方（现已下沉至 `account/ledger.py` 与 `account/cycle_store.py` 校验 `MAX_PAGE_LIMIT = 1000` 并精简契约测试）。
- **P1/P2 跟进**：建议回差（`5c4b24f`）按相同持仓股数和现金推定上份可执行改变未执行，把收盘日、净股数、有效期放进材料，提示词要求在期望差不超过重跑漂移且无新披露或价格越过门槛时沿用上份交易腿、不做股数微调，首页与 MCP `versus_previous` 仅在上份存在同持仓、同现金的可执行改变时列出“上次 → 本次”的逐股变化；属 D2 展示与材料，不改裁决。公告扫描 300750 的 “Response ended prematurely” 来自 12-11 前的 requests 通道，httpx 通道已有有界重试，测试固定截断响应体的恢复与耗尽后的脱敏报错。`/usage` 按上海自然月汇总研究、初筛、资金决定和诊断的任务数、模型调用、耗时与 token（模型档登记单价时另列费用），报告页底部给出本次用量。

## 待真实事件的观察

- P1（基线 `267cea0`，A+D2）：首个同日既有就绪也有观察候选的资金理由，核对买入与等待优先级；满 20/60/120 交易日再看未选机会的同窗超额，单次上涨不改门槛。
- P0（基线 `4885b57`，B+D2）：跟踪首个新覆盖期普通续研后独立二检的真实受理、去重、确认与价格门禁；核对指数和宽度背离日的敞口解释。不回填旧多卡，不从短期盈亏推导门槛。
- 资金材料减负（基线 `b57e777`，D2）：首个收盘复核基准 5/20 日涨跌与理由、近门槛候选未就绪原因、普通补证是否重复。沿用原采纳对维持记分；不凭短期涨跌倒推开仓阈值，不倒填历史二检。
- 资金决定 P0/P1 发布后：只读核对 `/usage` 当月研究与资金决定调用数是否与队列一致、`cost` 是否为 0（决定是否给模型档登记单价），以及 `capital_scores` 新合计与逐条“持仓同某日”标注、首个收盘建议的 `holding_cards[*].add_ready` 与 `addable_codes`，以及是否出现因加仓被拒而多耗的模型轮次。
- 日常：核对多宿主入账后净值与券商资产、止损提醒、20:37 扫描与 21:07 决定送达，观察首次行业集中、外需敞口提示和真实独立二检。关注严格解码、方法卡召回、复核和跨五页单位识别。
- 缓存优化：单独采集 `8398607+` 的 600519/603606 同材料对照，勿与 `c53ea6e` 混组（有 profile 哈希时稳定性不按提交分组）；观察多项 sum。换模型后重跑模板标注样本，移除已无必要的提示。
- 2027 年报季：观察 Signal A 漏斗、预告和快报锚点、缺值、冷却与名额；结算 V1/V5，抽查无法判断与关闭议程，跟踪 H3。A3 满 60 条 120 日观测再比较 v1/v2。
- 2027-03-01 计划复盘建议 #1（以模拟首笔成交满三个月首个交易日为准）：分列自主增值与宿主减仓、冻结初筛池对照、事件/年度来源从盲研到建议的转化（资金补证单列）及相对中证 800 全收益表现。满六个到期批次前不调初筛因子。
- 2027-05：按[判断验证](judgment-validation.md)核对首个 screen-v1.6 年度窗口、跳过席位、Q20/S10 补卡和通知，旧批次按原规则结案；比较 V4 ±5% 边界、触发区分力和等待代价。纳入金融业前须有专属报表口径和每细分两家评估样本。

### 复盘时如何决定是否继续投入

沿用上述窗口。2027-03-01 首检只核口径、执行偏差与成本；年报季、年度窗口及 6/12 个月到期后再看效果。下列是复盘条件，不是交易规则。样本不足时不删功能、不调阈值。

| 问题 | 看什么 | 何时暂停扩展并复核 |
|---|---|---|
| 账户是否跑赢基准 | `account/nav.py` 扣费净值（修正 Dietz）对中证 800 全收益，分查自主成交、漏记出入金和行情缺口 | 6/12 个月持续落后且可归因于系统时，先查费用、回撤与执行偏差，暂停扩策略 |
| 建议是否比维持好 | `capital_scores` 按完整账本去重，分列宿主与 AI，以采纳减维持的 6 个月金额、本金加权均值为主；对照冻结初筛池及未选机会 | 多个到期账本跨年报季仍为负，排除单笔主导后，暂停给资金决定叠加规则；重叠窗口不作年化 |
| 研究是否赢过朴素预测 | V1 约 100 条首份预测兑现后比较绝对误差、无失真子集胜率和把握档校准；交叉看 V0 研究后超额与左尾 | 若总体及无失真子集胜率均不高于一半或高把握档持续失准，先查基线与口径，暂停扩提示词与覆盖面 |
| 哪些研究值得成本 | 按期将 `/usage` 调用、耗时、token 和已定价费用除以新增双卡就绪公司数、去重可执行改变数，另查实际成交 | 2027-05 跨淡旺季后若单位成本持续上升或渠道长期占用主要配额却几乎无产出，暂停扩名额与高价模型；未定价、零分母不算零成本 |

待补统计：费用拖累和回撤恢复期、去重样本数与单笔分布、预测误差方向、分渠道失败成本与从成卡到成交的跨月转化。先按窗口复核，不建新仪表盘。发布后核对首个带检查点的建议，确保后续披露不改写决策时证据；真实释放 515800 的方案出现后复算盈亏平衡年化。

### 工程取舍

- 共用 HTTPX 重试与退避；连接关闭、截断后重读和非幂等开关仍须自己管理，Tenacity 不能替代行情额度、缓存及冷却，暂不引入。
- 复用 pandas 的唯一索引、`reindex` 和一对一合并校验行情，不将账本和成交金额转成浮点。FTS5 trigram 无法覆盖“分红”等二字检索，暂无替换依据。
- 暂不引入 Pygal。常规柱线图只是局部，仍须保留缺口、财务语义、可读数据表、主题及现有 CSP 下的交互，无法整体替换服务端 SVG。

## 可复查的基线

历史明细见 `git show 6e86261:docs/implementation-plan.md`；下列记录不是线上实时状态。
- v32 切库 `ab4e4e8`，政策身份 v4。旧镜像 `a-share-research-v31-archive:4861290` 与外置冷备按[恢复规程](../README.md#故障恢复与跨版本回退)使用。核对三个容器 GIT_COMMIT、/ready、发布回执及 policy_current、account_state，研究以 runs.identity 为准。
- 契约 27（`c53ea6e`，2026-12-11）：范围内 10/10 通过且命中 7/7 方法卡，600036 预期排除。同材料 0 翻转、中位极差 3.3%；跟踪 603606 极差 5.2% 和 600519 结论分化。归档在评估目录 `contract27-{eval,stability}-20261211/`。缓存优化 `8398607` 两股通过，均未自然触发多项合计。
- 双卡兼容回放：历史 65 组无显式独立二检，21 组 134 个可比观测中旧门禁就绪 2 组、新门禁 0，不能推断恢复时长或真实成交。见私有 `20261208-dual-card-audit/`。同覆盖期须所有者逐股授权无问题独立二检，或等新期自然触发；不追补、不倒填，仍须通过公告、状态、立场与价格门禁。
