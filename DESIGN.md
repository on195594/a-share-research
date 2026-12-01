---
name: a-share-research · 窗口索引
description: 暖白纸面、深靛蓝强调、精确日期与成对解释反证的研究核查界面
colors:
  background: "#F5F4F0"
  surface: "#FFFFFF"
  band: "#EDEBE5"
  ink: "#1D232B"
  muted: "#5A616B"
  accent: "#2B48B0"
  accent-strong: "#1F3690"
  accent-ink: "#FFFFFF"
  line: "#DCD9D1"
  control: "#9A968D"
  caution: "#8A5300"
  caution-bg: "#FBF1DE"
  caution-ink: "#5E3A00"
  placeholder: "#707780"
  chart-1: "#3A5BC7"
  chart-1-dim: "#9AABE4"
  chart-2: "#00908A"
  chart-grid: "#E3E0D8"
  chart-band: "#E4E9F8"
typography:
  headline:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 26px
    fontWeight: 700
  title:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 19px
    fontWeight: 700
  body:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 16px
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 14px
    fontWeight: 400
  caption:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 13px
    fontWeight: 400
  unit:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 11px
    fontWeight: 400
  chart:
    fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 12px
    fontWeight: 400
rounded:
  action: 6px
  mark: 2px
  pip: 1px
spacing:
  related: 8px
  group: 16px
  inset: 20px
  section: 28px
  footer: 32px
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.surface}"
    rounded: "{rounded.action}"
    padding: 10px 18px
  button-navigation:
    textColor: "{colors.accent}"
    rounded: "{rounded.action}"
    padding: 10px 0
---

# Design System: 窗口索引

## Overview

暖白纸面、纯白内容面、近黑墨色与深靛蓝强调；琥珀专用于反证与警示。产品目标和文案原则见 [PRODUCT.md](PRODUCT.md)，本文件只维护视觉与交互规范。Token 实现见 [app.css](a_share_research/static/app.css)。

## Colors

| Token | 用途 |
|---|---|
| background / surface / band | 全页纸面 / 内容面 / 胶囊、徽标、未选中刻度等中性底 |
| ink / muted / placeholder | 正文标题 / 代码日期等辅助信息 / 输入占位文字 |
| accent / accent-strong | 主要动作、链接、当前判断档 / 悬停态 |
| line / control | 条目分隔 / 输入框与未选刻度边线 |
| caution / caution-bg / caution-ink | 警示与反证 / 警示横带底 / 横带文字；始终附文字标签 |
| chart-1 / chart-2 / chart-1-dim | 主系列靛蓝 / 第二系列青色 / 退后的同色系列 |
| chart-grid / chart-band | 图表网格 / 价位区间底 |

文字对实际背景至少 4.5:1，图形主、次系列至少 3:1；图表文字只用 ink/muted。正负值靠零线方向和带符号数值区分，判断靠位置与文字区分，不用红绿表达涨跌或买卖。双系列须能在色盲视觉下区分，不用铜橙混淆琥珀警示。

因子分位用五档靛蓝：`#F0F2FB / #DCE2F7 / #B9C5EE / #8A9EE2 / #2F49A8`，对应分位 `<0.6 / [0.6, 0.75) / [0.75, 0.85) / [0.85, 0.95) / ≥0.95`；前四档墨色字、末档白字。

## Typography

系统中文字体栈，不加载网页字体；数字用 `tabular-nums`。HTML 文字只用 `app.css` `:root` 的六档字号变量：标题 26px（页面标题、档案卡公司名）、章节 19px（二级标题、品牌、报告结论、摘要卡公司名）、正文 16px（行高 1.6，卡片结论与清单 1.65–1.7）、辅助 14px（导航、折叠摘要、次要说明）、注释 13px（元信息、卡片标签与小字，裸 `<small>` 也取此档）、单位 11px（紧随数字的单位与表头附注）。不新增中间档；层级靠字重（400 / 500 / 600 / 650 / 700）与留白。卡片结论 16px、500 字重；关键数字 16px、650 字重，手机数字格 14px。SVG 图表另用轴字 11px、标签数值 12px。

公司名与代码分开；标题、结论与反证完整换行，不截断。日期和“研究于 / 资料至 / 基准日”等前缀不拆行。

## Layout

手机单列、左右留白 20px，阅读列最大 760px；相关动作同行可换行。间距按 frontmatter 的 spacing 使用。条目与图表用细线分隔，无装饰卡片或 KPI 大数字墙；多指标用小倍数表，仅公司作为独立投资卡片。

首页是唯一宽页：≥1100px 时共用 1120px 内容宽度，顶部左列展示资金决定，右列放搜索与待处理，下方为两列“值得继续研究”摘要卡；窄屏按资金决定 → 搜索 → 待处理 → 摘要卡单列排列。图表网格手机一列，≥640px 两列。

报告的问题回答、业务与财务清单超过 5 条时先显示 4 条，其余折叠并标条数；报告正文的风险与反证完整展开，摘要卡的折叠规则见下文。

## Elevation & Depth

平面、无阴影。数字组用发丝线分格，不为每格添加底色或边框。报告头与正文之间仅一处 2px line 色虚线；反证用左侧 3px 琥珀竖线，不铺整块底色。

## Shapes

按钮与输入框 6px 圆角，投资卡片与估值格 10px，判断胶囊全圆角，普通徽标 6px 圆角；投资卡片白底、1px line 边。

## Components

### 导航、出处与反馈

历史报告有更新的正式研究时提示日期与复核状态，保持原文不跳转。风险与检查点可带入追问草稿，保留原报告关联；不自动提交、不覆盖已有输入。研究库修改关键词保留明确选择的历史/全库范围，清空时重置。

- 登录后顶栏依次提供我的组合、候选初筛、研究库、投资政策和授权管理，与“退出”同为不加下划线的导航链接，仅当前页加下划线，触控高度至少 44px；主要动作至少 48px。正文、清单与卡片中的链接上下各留 0.3em 点击余量，不改变行距。“记住此设备”在授权管理页，不占各页首屏。勾选框 20px、标签至少 44px。
- 公司档案首屏提供完整报告入口，章节导航直达判断与风险、财务走势、研究记录及价格参考。研究库提交与分页定位结果标题，无脚本时也可用；返回时保留原滚动位置。
- 报告与批次页用吸顶章节导航，只列实际章节及条目数，随滚动高亮；≥760px 换行完整显示，手机单行横滑，右侧仍有内容时末端渐隐，高亮项滚入可见区；条目数只在导航出现一次，报告头不另设计数条。报告头只放判断、结论、与上一份关联报告的判断对照（链到前后变化，原报告未就绪时不链接）、立场与核对状态；行情估值格放在“财务与走势”章首，格标签用短名，长口径（如每股分红的税前、除权日与股本折算）写进格下注释。
- 出处用 `<details>`，摘要显示“原文 N · 计算 N · 表值 N”，章节支持统一展开/收起；折角指示开合，悬停加下划线。风险与检查点的“追问”与出处同行，同为悬停才加下划线。整段链接（卡片清单条目、研究库公司名）平时不加下划线，悬停变 accent 加下划线。
- 正常状态不占行：卖方预测全覆盖、报告状态有效、盲研究模式、未附研究问题等默认情况不写出，只在不足或异常时说明；内部编号与哈希只放详情页。修订或变动指标用对照小格。同一数字在一页只出现一次：报告有立场价格格时，行情格与立场行不再重复收盘价和门槛价；近 5 年 PE 分位合为一格。
- 判断刻度三档同色：暂不值得 / 需要谨慎 / 值得继续研究，仅当前档填 accent；列表用三格小刻度配文字，未选格为 control 空心框。
- 我的组合首屏依次为监控状态、状态原因、评估时间，再以辅助字号列持仓家数、账户来源与最近对账，最后是上传凭证、记成交与账户收益。持仓级待复核项决定组合状态但列在各持仓下，状态行后点名涉及的持仓与项数并链到其待补证据；账本已晚于评估版本时不点名，改由版本提示紧随状态。
- 资金决定先列方向、公司和裁决后的可执行股数，调整或拒绝写明原因，再列资金来源与去向、相对维持的理由、推翻证据及有效期。维持的持仓按只数折叠，能从代码查看公司总览；整份建议为维持时只展示维持理由。

### 投资卡片

实现见 [_card.html](a_share_research/templates/_card.html)。

顺序统一为身份与判断 → 一句话结论 → 数字 → 反证与检查点。身份含公司名、代码、研究/资料日期和过期提示；结论去掉重复判断前缀。**摘要卡与完整卡在结论之后、数字之前完整展示报告时点的边界警示与 `open_questions`，不折叠、不补造，也不改变排序或通过状态**。

| 形态 | 数字 | 反证与后续 |
|---|---|---|
| 首页摘要卡 | 营收同比、扣非同比、市盈率、股息率四格，注明累计期与估值收盘日 | 首条反证全文与结论同等醒目、不加序号，其余风险与检查点合并折叠并标条数，折叠内反证从 2 续编；卡脚进入报告或档案 |
| 公司档案完整卡 | 财务概览按成长、盈利、现金、健康、估值五维，每行三格；最新保存值附上年同期值与单位，不推导变化或评分 | 风险与检查点全部展开；下方“财务体征”默认折叠，注明来源报告与单季/历年口径，与累计概览区分 |

首页常驻搜索、研究问题选填折叠；待处理按进行中任务 → 待核查追问 → 资料过期汇总排列，全部为空时整块不显示。资料过期按法定披露截止日汇总为一行，展开列公司，卡片不再逐张提示。公司区只放“值得继续研究”摘要卡，组标题已写明判断，卡内不再重复判断徽标（复核未通过仍标出），组内最新在前，其余判断经研究库查看；同行卡片等高、数字格对齐。

清单条目链接到报告原位置。复核未通过的卡只显示失败状态和上次通过报告的判断与日期，不展示本次判断、结论、数字与清单。

公司档案的行动立场取自所展示报告，附报告日期、行情日与原有效期，明确未按现价更新；研究价值判断、行动立场与技术价格参考分开。情景区分别标示 v1 保守/中性边界与 v2 概率加权期望回报，价格与区域名称不混用；三情景表在手机宽度不横滚，年份列只写年份、口径与单位在表上方说明，数值去尾零。立场快照允许文字换行。

### 图表与候选展示

绘制见 [_charts.html](a_share_research/templates/_charts.html)，几何由 [charts.py](a_share_research/charts.py) 纯函数计算；服务端内联 SVG，横向随列宽伸缩、纵向保持字号。遵守 CSP，只用 SVG 属性与 CSS 类。

只展示报告、批次或价格参考的保存值；报告沿用保存的显示字符串，批次格式化原值，选定公司收益复用组合收益计算。缺失或更正待核对的值不画柱并注明原因；零值保持零高度，最新期缺失不用旧值替代，指标名称不扩大来源口径。

| 形式 | 展示规则 |
|---|---|
| 财务体征（小倍数表） | 上半近 8 个单季流量，无经营序列时回退到保存财务表的历年与最新期；下半期末余额。流量为零线柱，最新期突出；余额按日历间距连线、缺值断线、孤立值画点。各行独立缩放，只比方向；右侧分别显示最新值与同比、最新期末与一年前同期期末值，不另算差值 |
| 盈利与现金流转化（阶梯瀑布） | 同期间、同水平刻度，归母净利 → 扣非归母净利 → 经营现金流 → 购建长期资产支付的现金 → 经营现金流减购建长期资产现金；购建项为空心跨段、最终差额为 chart-2，相邻步骤虚线连接 |
| 资金营运 / 同行对照（双横条） | 共用零线与刻度，对比上年同期与最新期，或本公司与同行同名可比指标；资金营运缺上年同期不生成 |
| 年度 / TTM 柱图 | 从零线生长，柱宽为槽宽 42%、圆角 2px，只标末柱值；TTM 空心，双系列并排 |
| 时点线图 | 2px 线、日历间距，缺值断线；图例注明最新期值或缺失 |
| 同比 / 收益 / 行业 / 漏斗横条 | 共用零线、数值右对齐；突出一项时其余用 chart-1-dim |
| 同期哑铃图 | 毛利率、加权 ROE、资产负债率共用百分比轴；本期实心、上年同期空心、连接段淡色。列两期保存值，不另算差值；同期缺失只画本期并注明 |
| 价位刻度 | 失效线、MA60、MA20、收盘、观察线共轴；失效至观察区间用 chart-band，标签分行、引线避让 |
| 判断轨迹 | 按时间连接已复核判断，点可进入报告；读数含问题摘要，提示各次研究范围可能不同 |
| 因子矩阵 / 板块分段条 | 矩阵格写因子原值、底色表达行业内分位，表头附色阶图例；选定行左侧 accent 竖条，行尾判断刻度。限制以琥珀文字链接至公司明细；板块占比用等比分段条 |

财务体征有任一可读项即展示；不足两期的行保留并说明，无期间的组略去。分开标明单季/历年与期末口径，逐期读数独立成行。有财务体征时，省去独立的单季利润柱，默认另列现金流转化和同期对比，其余折叠为“更多走势”；无体征时默认前 4 张图。

候选页先展示因子矩阵、行业分布与初筛前表现，逐家明细默认折叠。明细含公司名与代码、选定/机械排名徽标、因子原值与分位细条、近 4 年扣非净利迷你柱；筛选规则见[候选实验方案](docs/screening-experiment.md)，单组明细见 [batch.html](a_share_research/templates/batch.html)，双组明细见 [_batch_pool.html](a_share_research/templates/_batch_pool.html)。

每图都有标题、默认最新值读数、口径与来源，以及“本图数值”折叠列表作为完整 HTML 等价物，键盘与读屏可达。双系列必有图例，单系列不额外加图例。

### 动效与渐进增强

实现见 [app.js](a_share_research/static/app.js)。仅保留控件反馈：按钮按下下沉 1px、折角 120ms 转向；减少动效偏好下关闭，无图表入场动画。

进度与运行中批次后台更新，仅内容变化时替换正文，保留滚动、折叠状态与键盘焦点，隐藏标签页暂停。连接正常时本地计时继续走，不显示也不播报连接状态；轮询失败或超时显示连接状态与最后同步时间，暂停本地计时，恢复后提示一次并用服务端进度校准；脚本成功加载后才取消普通 meta refresh，无脚本或加载失败仍能刷新。提交按钮以 `aria-busy` 防连点并超时恢复。

图表悬停、点按或可聚焦标记获焦时更新精确读数；鼠标离开恢复摘要，触屏保留末次读数，无脚本用 SVG `<title>`。链接进入折叠条目时展开目标；带 `claim` 的链接由服务端展开。
