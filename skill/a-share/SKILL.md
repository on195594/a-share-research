---
name: a-share
description: 通过统一 A 股服务读取研究报告与论点卡、处理账户凭证与对账、计算区间净值，并按生效政策开展持仓监控与资金去向复核。
---

# A 股服务入口

沿用宿主已配置的服务与私有凭据，先通过 MCP `tools/list`（返回 `inputSchema`/`outputSchema`；pi Codemode 宿主直接用 `api({ query, namespace: "mcp__ashare" })` 或 `api("<工具名>")` 按需查询类型签名并读取 `structuredContent`）或 CLI `ashare --config <私有配置> tools`（映射为 `input_schema`/`output_schema`）发现当前授权可见的工具与参数约束，以实时发现结果为准组织调用。凭据令牌由宿主配置管理（原生 MCP 配置通过环境变量引用，CLI 存于私有 JSON 配置文件中），勿在输出或命令参数中明文回显。服务连接、鉴权或数据存在缺口时，直接根据回执错误码说明缺失项与恢复步骤。

## 核心不变量与表达原则

- **所有权边界**：服务负责事实存证、研究分析、风控测算与模拟记分；真实交易指令与政策切换由账户所有者本人执行，账本入账回执代表对已发生事实的记账确认。
- **溯源与工具计算**：引用原始披露与服务回执，清晰区分已证实事实、程序派生值与情景假设。
- **直接结论**：优先呈现核心判断、支撑依据、数据截至时点、具体行动项与待补缺口，省去免责套话与冗余否定句。

## 任务路由

- **研究与跟踪**：
  - 优先用 `research_search`、`research_cards`、`research_card`、`research_report`（需原文证据时传 `compact=false`）查阅已有正式成果，核对报告状态与覆盖期间；公司简称先用 `research_company_lookup` 定位六位代码，历史报告用 `research_reports`，分析方法卡用 `research_methods` / `research_method`。
  - 提交新研究（`research_request`，支持 `holdings_context=true` 发起隔离于盲研的知仓研究）或段落纠错（`research_feedback`）时生成新 `request_id`，返回 `run_id` 与进度页链接（Web 域名拼回执 `path`）；后续用 `research_status` 查询进度，队列与失败重试用 `research_queue` / `research_retry`。
  - 短期量价参考用 `research_price` 读取（核对 `as_of` 与 `expired`），需更新时调 `research_price_request`。
  - 披露扫描与年度初筛先查摘要状态，需明细时在 `research_scan_read`、`research_scan_weekly`、`research_batch`、`research_batch_annual_status` 中传 `compact=false`；批次列表与年度受理由 `research_batch_list`、`research_batch_annual_request`、`research_batch_request` 处理；外部订阅由 `research_subscriptions` / `research_subscriptions_replace` 管理。
- **资金决定、总览与政策监控**：
  - 收盘资金去向用 `capital_decision_request` 与 `capital_recommendation`（历史模拟记分查 `capital_scores`）；以宿主裁决可执行股数、有效期及账本变动提示为准，入账更新后可重调 `capital_decision_request` 追加重算。
  - 组合与公司全景先读 `account_portfolio_overview`、`research_company_overview`。
  - 持仓监控先调 `policy_current` 确认生效身份，再用 `policy_guide` 按需加载对应监控指南，结合 `as_of`、`data_status` 与缺口解读快照。
- **账户凭证、对账与净值**：
  - 账户工具默认作用于唯一绑定账本。先经 `account_evidence` 上传原图或交割单并由 `account_evidence_recent` 取 SHA-256：成交要素齐备时展示拟入账事件与期末快照（券商未单列佣金税费按现金差额推算填入 `fees`，股票卖出印花税按 `2023-08-28`（上海时间）起 0.5‰、此前 1‰ 填 `tax` 并注明推算），获用户确认后调 `account_submit`；仅有资产汇总截图时核对时序后调 `account_observe`。
  - 区间单位净值与基准对比调 `account_nav`（留意 `gaps` 截至日）；持仓周期论点、L3、预警与 Tier 经 `account_cycle_analysis_current/history` 读取，确认后按预期版本与证据调 `account_cycle_analysis_initialize/update`。
- **异常恢复**：`invalid_arguments` 按字段路径修正重提；`conflict` 核对原请求与账本状态；`busy`、`unavailable`、`auth_unavailable`、`service_failure` 稍后按原凭据与原参数重试；502、超时或断连结果未知时先查回执。仅在工具 schema 声明接受 `request_id` 时沿用原 `request_id` 查回或重试（无 `request_id` 参数的工具如 `capital_decision_request`、`research_retry`、`schedule_ack` 勿附加该字段，否则会因禁止额外字段报错；`account_evidence` 为非幂等写入，断连后先用 `account_evidence_recent` 核查，避免直接重传新增重复记录），只有真正新任务才新建 `request_id`。
