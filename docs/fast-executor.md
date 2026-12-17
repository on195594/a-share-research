# 快槽通用执行器

[资金决定](../a_share_research/capital_decide.py)和[持仓分析](portfolio-analysis.md)共用执行器，各自持有业务判断。保留单个串行 Worker，每个需要推理的任务启动一个 runner 子进程，不增加常驻服务或队列。

## 执行器与业务的边界

Web 和 MCP 经同一业务服务鉴权、去重和入队。Worker 只调度处理器，不持有业务事实。处理器从自己的任务表领取任务，按需通过私有 stdio MCP 驱动 runner。

- **Worker 管顺序和停机。** [快槽](../a_share_research/worker.py)按注册顺序询问各处理器，全部未领到任务才做空闲记分。资金决定优先，每轮最多领一件，不抢占正在执行的任务。保留单槽锁；进程收到 SIGTERM 时停止领取并通知子进程退出。
- **任务处理器管业务。** 每类任务在 Python 中按优先顺序静态登记一次，只需两个函数。`run_one(conn)` 在短事务中原子领取，再在锁外执行，只有没领到才返回 `False`；`recover(conn)` 只处理本类中断。准备事实、授权工具、校验和提交结果都留在处理器。资金任务结束后的强制记分及失败隔离不变。无需推理可直接结束。
- **runner 管一次 Agent 运行，可多次请求模型。** [Python 启动函数](../a_share_research/runner_process.py)和 [Node 入口](../agent-runner/main.ts)共用 `fast --task-id`。保留慢槽研究、公告标注和 `check`。不在两种语言各维护一份任务名单。

## 热插拔只控制接单

**静态注册，动态启停。** 本机管理命令只改变 SQLite 中已注册类型的接单开关，不保存模块路径。迁移后两种任务默认启用。未知类型、缺失配置拒绝受理。启停无需重启 Web 或 Worker，换代码走[正常发布](operations.md#生产发布)。

本机沿用[隔离环境](../README.md#本地运行)执行 `uv run python -m a_share_research.worker --pause portfolio`；恢复用 `--resume portfolio`，资金决定用 `capital`。命令报告开关及当前在途数，不终止进程。

| 操作 | 生效规则 |
|---|---|
| 停收 | 在同一写事务内检查开关并入队，与停收互斥。禁止新建和[失败任务重新入队](../a_share_research/service.py)，不影响鉴权后的只读查回。 |
| 排空 | Worker 不按开关过滤已受理任务。排队的继续执行，运行中的不因停收中断，原有撤权检查始终生效。重启仍恢复全部已注册类型；中断标失败，不自动重复付费。 |
| 恢复接单 | 开关提交后下一次受理生效。不重放历史请求，不复活失败任务。 |

业务表是任务状态的唯一来源。在[迁移](../a_share_research/db.py)中用只读视图 `fast_task_activity` 汇集各表的排队、运行记录。停收且无在途记录即排空，不另存排空状态。新业务建表时扩展视图，不让模型配置模块反向导入业务处理器。

- [发布检查](../a_share_research/deploy.py)遇排队或运行都阻断。它先于迁移执行：仅对引入视图前的旧库按原资金表检查；新库视图缺失应报错，不能当作空闲。
- [模型热切换](../a_share_research/model_profile.py)对快槽只阻断运行中任务，保留原研究任务保护。领取后、取材前冻结模型档；资金任务仍在取材完成后起算推理时限。

## 让 Pi 负责循环

依据 Pi **v1.10.0** 的 [Agent](https://github.com/earendil-works/pi/blob/v1.10.0/packages/agent/README.md#agent-options) 和 [MCP](https://github.com/earendil-works/pi/blob/v1.10.0/packages/mcp/README.md#tools-for-an-llm)。复用现有 [ModelRuntime](../agent-runner/runtime.ts)、`PipeTransport` 和[调用审计](../agent-runner/calls.ts)。不需要 [AgentSession 默认的会话持久化与资源发现](https://github.com/earendil-works/pi/blob/v1.10.0/packages/coding-agent/docs/sdk.md#configuring-a-session)，也不用 [扩展重载](https://github.com/earendil-works/pi/blob/v1.10.0/packages/coding-agent/docs/extensions.md#ctxreload) 管理服务端任务。

1. **先读任务，再解析模型。** 从本轮私有 MCP 读取上下文，核对任务身份、模型档哈希、角色与预算，只解析所需角色。资金决定沿用原角色映射和调用上限；持仓分析复用 `author` 角色，不继承研究提示词或工具，不新增业务阶段枚举。任务预算不得超过冻结模型档的上限。每次实际请求（含重试）都计入预算，审计失败立即停止。
2. **每次新建 `pi.core.Agent`。** 宿主声明模型可见工具，runner 从本轮 MCP 目录按允许名单构造 `initialState.tools`。审计和内部回传永不暴露。Python 每次调用仍校验权限、参数与任务状态。Agent 自主决定是否取证及何时回答，不重写工具循环。
3. **只区分两种完成条件。** 交付方式由宿主指定，不由模型或客户端选择。

| 交付 | 何时算成功 |
|---|---|
| 工具提交（资金决定） | 宿主接受指定提交工具，原子冻结结果与任务状态。拒绝后允许在预算内修正。提交成功后即使回执丢失也不重复写入，文字回复不算成功。 |
| 最终文本（持仓分析） | `await agent.prompt()` 结束，末条为正常 `stop` 的非空助手正文。正文通过私有 MCP 暂存于父进程内存，Python 确认 runner 正常退出、复核业务条件后原子发布。不从事件、工具结果或审计日志拼报告。 |

保留[通用 runner](../agent-runner/fast.ts)的串行提交保护。Pi 的 [`terminate` 只有同批全部结果都要求终止才生效](https://github.com/earendil-works/pi/blob/v1.10.0/packages/agent/README.md#with-tool-calls)。提交成功后用 `beforeToolCall` 拦截同批后续调用，`finishTurn` 结束本轮。普通取证沿用默认调度。仅在还需继续且只剩一次调用时提示直接交付；耗尽、截断、超时或取消不能发布残稿。

## 验收与演进

1. **先验证资金决定行为不变。** 对照[原有任务](../tests/test_capital_decide.py)、[恢复隔离](../tests/test_worker_recovery.py)、[模型冻结](../tests/test_model_profile.py)与[混合工具调用](../agent-runner/tests/runner.test.ts)。固定事实、时点、政策和模型响应，回放后提案、裁决、调用记账与历史读回不变。验证停收与失败重试竞态、停收中重启、迁移前后发布检查。
2. **再用测试任务证明可扩展。** 同一 Worker 进程内启用、执行、停收、排空、恢复接单。任务在空闲记分前执行。逐类验证排队时阻断发布、运行时还阻断换模。无工具和多轮取证均可结束；审计失败不执行工具，提交一次后无追加调用，正文回传后进程异常不发布。
3. **接入新任务。** 参考[持仓分析](../a_share_research/portfolio_analysis.py)，补业务入口、处理器、存储迁移及一次静态注册。若仍须增加业务专用 runner 命令或修改调度循环，先修执行器边界。

Pi 升级时先跑离线协议回归和现有发布预检。只有出现不能用两种完成条件表达的真实任务，才扩展协议。只有排队数据证明串行快槽不足，才讨论并发或分槽。多角色续研和单次标注不为形式统一而迁移。
