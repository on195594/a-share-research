---
title: 国内政策定价与外部敞口
type: concept
sources: [https://www.nhsa.gov.cn/, https://ustr.gov/issue-areas/enforcement/section-301-investigations, https://www.ifrs.org/issued-standards/list-of-standards/ias-21-the-effects-of-changes-in-foreign-exchange-rates/, https://www.ifrs.org/issued-standards/list-of-standards/ias-20-accounting-for-government-grants-and-disclosure-of-government-assistance/, https://www.ifrs.org/issued-standards/list-of-standards/ias-38-intangible-assets/]
status: stable
verified_at: 2026-12-05
---

# 国内政策定价与外部敞口

关键词：政策、集采、医保谈判、国谈、上网电价、配额、产能、关税、反倾销、出口管制、制裁、地缘、出海、外销、境外收入、海外产能、央企、国企、民企、质押、城投、ToG、化债、汇率、汇兑损益、政府补助、其他收益、开发支出。

预载分地区主营构成（`fina_mainbz` 原表）由研究员对照定期报告归类计算境外占比与境内外毛利率并写明口径；结合 `T.other_income`、`T.fin_exp_other`、`T.interest_income`、`T.rd_capitalized` 与宏观序列 `us_treasury`、`usdcnh` 交叉核验（首行实控人性质仅反映取数日登记）。

1. **行政定价与配额**：锁定核心品种专利到期、集采续约、核准电价或产能配额调整节点，终值利润基于调价后稳态单价与份额测算；开发支出增速快于费用化研发时，核对资本化率、临床或商业化进度及潜在减值敞口。
2. **关税与供应链路径**：境外收入达 20% 或核心设备物料依赖进口时，拆解国内直出、转口组装与海外本土制造比例，以境内外毛利率差评估关税转嫁能力，并在保守情景用 `calculate` 单独量化税率分担、订单流失或断供影响。
3. **治理激励与财政账期**：央国企关注分红率与 ROE 考核对资本开支的约束，民企关注股权质押、减持与关联交易；ToG 及城投客户占比较高时，结合应收账龄、票据结构与经营现金流检验回款真实性。
4. **汇兑与补助还原**：出口制造与美元计价资源企业在当期与基期同步剥离汇兑净损益（核对财务费用附注，`T.fin_exp_other` 作初筛近似）及非经常性补助，还原内生主业趋势；账面现金充裕而利息收益率偏低时，核查受限资金与存贷结构。
