# 系统架构

**一个判断只有一个出处。** Web、MCP、定时任务和模型工具可以裁剪展示，不得另算。历史读当时裁决，当前查此刻是否适用。

## 投资决策的判断归属

| 问题 | 从哪里改 | 常见误判 |
|---|---|---|
| 成交、现金和持仓 | [账本](a_share_research/account/ledger.py)与[持仓周期](a_share_research/account/cycle_store.py) | 资产截图、建议、模拟 |
| 当前监控 | [account_view.current_monitor](a_share_research/policy/account_view.py) | 最新回执不一定有效；不得用它替换指定的历史回执 |
| 企业价值与反证 | [研究](docs/research.md)给立场，[stance](a_share_research/stance.py)算单卡门槛 | 持仓成本、事后收益 |
| 个股买入资格 | 新仓看[同期双卡](docs/judgment-validation.md#同期盲研与开仓就绪)，加仓由 [capital_material](a_share_research/capital_material.py) 查当前有效盲研单卡的立场与价格 | 排序、近价、二检名额、检查点 |
| 变动理由与执行量 | [模型提案](a_share_research/capital_decide.py)解释为什么，[政策裁决](a_share_research/policy/portfolio_scenario.py)决定能执行多少 | 申请量不是裁决量 |
| 成效 | 分开看[实盘净值](a_share_research/account/nav.py)与[建议增值](docs/judgment-validation.md#资金建议记分与成交匹配) | 未匹配不等于主动放弃 |

## 能力与状态归属

[同一镜像](compose.yaml)：Web、慢槽（研究、扫描、初筛）、[快槽](docs/fast-executor.md)（资金决定、独立持仓分析、空闲记分），共用 SQLite WAL。入口管身份、权限和输入；[工具契约](a_share_research/tools/registry.py)和[定时去重](a_share_research/tools/scheduling.py)由服务端持有。

- **单向依赖**：[分层测试](tests/test_layering.py)约束无环和业务隔离。账本、盲研核心和候选发现不依赖政策，盲研核心不依赖账户；政策不反调资金或入口。快照不读展示层。
- **边界校验**：请求、模型输出、存储读回时校验，内部复用已验证对象。缺失、合法空值、损坏分开处理，意外错误不得伪装成无数据。
- **短事务**：行情、模型、[原件哈希](a_share_research/account/evidence.py)在写锁外；锁内复核权限、文件身份和版本。依赖变了就重取或拒绝。
- **不存两份状态**：账本、政策回执和建议冻结原文，当前状态从事实推导。旧格式只在读取边界解释，不用今天的政策、行情或模型补写。

[独立持仓分析](docs/portfolio-analysis.md)只从已核实的经济账本和公开资料取证，不读取研报、持仓论点、监控或历次建议，不写入决策回路。

## 资金决定回路

1. [受理](a_share_research/service.py)：`request_capital_decision` 按资金范围与收盘日复用任务。失败重试原任务；完成后只有新入账或冲销流水才按新账本版本追加。只读已发布研究，不派研。
2. [冻结](a_share_research/capital_snapshot.py)：采价后复核日期、账户水位和政策激活。最新监控须匹配水位（仅分红核查进度除外）、政策身份和激活号；失配不回捞，风险仍按账本算。
3. **裁决**：试算、主案、备选共用 `adjudicate_plan`。按冻结持仓逐笔绑定框架，未确认行业框架不开仓，不假定前一笔已获准。方向取净量，[费用](a_share_research/core/trading_costs.py)按原腿先卖后买，用 `Decimal` 结算。只重验紧邻前案的可执行腿和原有效期，维持或全拒绝不向前找。
4. [提交](a_share_research/capital_recommendations.py)：`snapshot`（事实）、`proposal`（主张）、`ruling`（裁决）与任务完成原子提交。相同 `request_id` 必须匹配三份规范原文、收盘日和账本版本。

[回归例](tests/test_capital_snapshot.py)：同一政策重新激活后，旧监控在总览、持仓和资金快照中同时失效，按 ID 仍可查。若各处不一致，先查谁绕过了 `current_monitor`，不要再加一个“过期”字段。

## 行情网关与 TuShare Provider

外部网络收在 [core/providers](a_share_research/core/providers/)（发布器本机探针除外）。[market](a_share_research/market.py) 统一取数、限流、缓存和校验。

**能估值不等于能交易。** 正常、停牌、未知三态不可合并，同日全天停牌证据优先。持仓缺报价才查不复权日线，仅证实全天停牌可沿用前收；无法估值则快照失败。候选不回查旧价，趋势和宽度缺值不补零。资金买卖含基准仓均须有效报价且 `suspended=false`；止损另核流动性，模拟按成交日核实。
