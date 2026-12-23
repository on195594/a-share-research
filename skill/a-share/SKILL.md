---
name: a-share
description: 通过统一 A 股服务读取研究报告与论点卡、处理账户凭证与对账、计算区间净值、独立分析当前持仓，并按生效政策开展持仓监控与资金去向复核。
---

# A 股服务入口

先用 MCP `tools/list` 或 `ashare --config <私有配置> tools` 查看当前可用的工具和参数，以实时结果为准。令牌由宿主配置管理，不写进输出或命令参数。连接、鉴权或数据有缺口时，按回执错误码说明缺什么、怎么恢复。

## 原则

- **所有权**：服务只做存证、研究、风控测算与模拟记分。真实交易和政策切换由账户所有者本人执行，入账回执只确认已发生的事实。
- **溯源**：引用原始披露与服务回执，分清已证实事实、程序派生值与情景假设。
- **直接**：先给判断、依据、数据时点、行动项和缺口，不写免责套话。

## 研究

- 公司简称先用 `research_company_lookup` 定位代码。最新立场、覆盖期与待核事项看 `research_card`，历史看 `research_reports`，按内容找段落用 `research_search`，再沿链接核对原文。
- `research_report` 先读摘要、立场和复核意见，核对出处时再展开全文。分清已下载、已读和实际引用的页，有分歧时说明影响哪项判断。
- 提交 `research_request` 用新的 `request_id`，立即给出 `run_id` 与 `page_url`，本轮不轮询。`holdings_context=true` 是知仓研究，与盲研隔离。进度查 `research_status`，重试在进度页进行。
- 披露扫描与年度初筛先看摘要状态，缺了再补扫或受理，按需展开明细。

## 持仓与资金

- 全景先读 `account_portfolio_overview` 或 `research_company_overview`。
- **持仓监控**：先调 `policy_current` 确认生效身份，再用 `policy_guide` 加载当前监控指南并照做。
- **收盘资金去向**：`capital_decision_request` 发起，`capital_recommendation` 读取。以宿主裁决的可执行股数、有效期和账本变动提示为准，入账后可再次发起重算。
- **独立分析当前持仓**：直接调 `account_portfolio_analysis`，等待时给出 `page_url`。交付原报告和时点，不用已有判断二次改写。追问不自动重跑，用户明确要求重看才换号；有未入账交易先提示核账。

## 账户

- **成交入账**：先用 `account_evidence` 上传原图或交割单，后续引用返回的 SHA-256。成交要素齐备时，展示拟入账事件与期末快照，用户确认后才调 `account_submit`。券商未单列的佣金按现金差额推算填入 `fees`，注明是推算值。
- **只有资产汇总截图**：核对时序后调 `account_observe`。
- **净值与基准**：`account_nav`，留意 `gaps` 的截至日。
- **论点、L3、预警与 Tier**：先读 `account_cycle_analysis_current`，用户确认后按预期版本与证据调 `account_cycle_analysis_initialize` 或 `account_cycle_analysis_update`。

## 异常恢复

- `invalid_arguments`：按字段路径修正后重提。
- `conflict`：核对原请求与账本状态。
- `busy`、`unavailable`、`auth_unavailable`、`service_failure`：稍后用原凭据和原参数重试。
- 502、超时或断连：结果未知，先查回执。只有真正的新任务才换 `request_id`。
