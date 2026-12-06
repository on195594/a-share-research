---
title: 国内政策定价与外部敞口
type: concept
sources: [https://www.nhsa.gov.cn/, https://ustr.gov/issue-areas/enforcement/section-301-investigations, https://www.ifrs.org/issued-standards/list-of-standards/ias-21-the-effects-of-changes-in-foreign-exchange-rates/, https://www.ifrs.org/issued-standards/list-of-standards/ias-20-accounting-for-government-grants-and-disclosure-of-government-assistance/, https://www.ifrs.org/issued-standards/list-of-standards/ias-38-intangible-assets/]
status: stable
verified_at: 2026-12-05
---

关键词：政策、集采、医保谈判、国谈、上网电价、配额、产能、关税、出口管制、制裁、地缘、外销、境外收入、海外产能、央企、国企、民企、质押、城投、ToG、化债、汇率、汇兑损益、政府补助、其他收益、研发资本化、开发支出。

方法卡是分析线索，不是任何具体公司的事实。材料给出分地区主营构成原表（`fina_mainbz`，不做境内外归类，境外占比与境内外毛利率由研究员自行归类计算并在报告中写明口径），财务表已有 `T.other_income`、`T.fin_exp_other`、`T.interest_income`、`T.rd_capitalized`，宏观工具有 `us_treasury`、`usdcnh`；实控人性质只是取数日登记，不代表历史。

1. 行政定价与配额（集采与医保谈判、核准电价、能耗与产能配额）：先找核心品种的专利到期、续约和调价节点，终值利润按调整后的价格和份额估算，不把降价前的高毛利外推。开发支出余额增长快于费用化研发时，核对资本化比例和项目进度，失败或降价项目可能形成减值。
2. 关税与供应链管制：境外收入占比达到 20%，或核心设备、物料依赖境外时，区分国内直接出口、简单转口组装和海外本土产能，用境内外毛利率差判断谁承担关税。保守情景用 calculate 测算关税分担、订单损失或断供，单列，不混进普通景气波动。
3. 所有制与财政账期：央企、国企看分红和 ROE 考核对资本配置的约束；民企看质押、减持和关联交易。ToG 或城投客户占比高时，对照应收账款、票据周转和经营现金流，核查长账龄拖欠。
4. 汇兑与补助：出口制造和以美元计价的资源股，先剔除当期汇兑净损益（`T.fin_exp_other` 只是近似）和非经常性政府补助，再判断主业利润趋势；剔除要在当期和基期同时做。货币资金多但利息收入少时，核对受限资金或存贷双高。
