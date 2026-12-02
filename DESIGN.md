---
name: a-share-research · 窗口索引
description: 冷石纸面、深海蓝强调、精确日期与成对解释反证的研究核查界面
colors:
  background: "#F4F6F8"
  surface: "#FFFFFF"
  band: "#EBF0F5"
  ink: "#0F172A"
  muted: "#475569"
  accent: "#124570"
  accent-strong: "#0B2F4F"
  accent-ink: "#FFFFFF"
  accent-tint: "#E6EFF7"
  line: "#D8E1EA"
  control: "#8796A8"
  caution: "#9A4B00"
  caution-bg: "#FDF4E3"
  caution-ink: "#5F2E00"
  placeholder: "#607085"
  chart-1: "#154E84"
  chart-1-dim: "#90B0CA"
  chart-2: "#008B84"
  chart-grid: "#DFE6EE"
  chart-band: "#E2EDF7"
typography:
  display:
    fontFamily: 'ui-sans-serif, -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", "Source Han Sans SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: "clamp(1.75rem, 2.2vw, 2.125rem)"
    fontWeight: 700
  heading:
    fontFamily: 'ui-sans-serif, -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", "Source Han Sans SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 19px
    fontWeight: 700
  body:
    fontFamily: 'ui-sans-serif, -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", "Source Han Sans SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 16px
    fontWeight: 400
    lineHeight: 1.65
  sm:
    fontFamily: 'ui-sans-serif, -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", "Source Han Sans SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 14px
    fontWeight: 400
  compact:
    fontFamily: 'ui-sans-serif, -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", "Source Han Sans SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 13px
    fontWeight: 400
  chart:
    fontFamily: 'ui-sans-serif, -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", "Source Han Sans SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
    fontSize: 12px
    fontWeight: 400
rounded:
  sheet: 12px
  action: 6px
  mark: 2px
  pip: 1.5px
spacing:
  related: 8px
  group: 16px
  inset: 20px
  section: 28px
  footer: 56px
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.accent-ink}"
    rounded: "{rounded.action}"
    padding: 10px 20px
  button-navigation:
    textColor: "{colors.accent}"
    rounded: "{rounded.action}"
    padding: 10px 0
---

# Design System: 窗口索引

## Overview

冷石纸面（`background`）、纯白焦点工作单（`surface`）、深墨文字（`ink`）与深海蓝强调（`accent`）；暖赭石（`caution`）专用于反证、缺口与警示，与冷石底色形成明确冷暖反差。产品目标和文案原则见 [PRODUCT.md](PRODUCT.md)，本文件只维护视觉与交互规范。Token 实现见 [app.css](a_share_research/static/app.css)。

## Colors

| Token | 用途 |
|---|---|
| background / surface / band | 全页冷石纸面 / 纯白工作单、顶栏与焦点卡片 / 表头、提示底与未选刻度槽 |
| ink / muted / placeholder | 正文标题 / 代码日期等辅助信息 / 输入占位文字 |
| accent / accent-strong / accent-tint | 主要动作、链接、当前判断档 / 悬停态 / 次按钮悬停与已完成步骤浅底 |
| line / control | 条目与表格分隔 / 输入框与空心刻度边线 |
| caution / caution-bg / caution-ink | 警示与反证 / 警示横带底 / 横带文字；始终附文字标签 |
| chart-1 / chart-2 / chart-1-dim | 主系列深海蓝 / 第二系列矿石青 / 退后的浅蓝比较系列 |
| chart-grid / chart-band | 图表网格 / 价位区间底 |

文字对实际背景至少 4.5:1。图表 `chart-1` 与 `chart-2` 各自对 `surface` 和 `background` 均满足图形 ≥ 3:1 对比度，且两系列间全色盲色差 ΔE ≥ 20；`chart-1-dim` 用于退后的历史比较柱，图表文字只用 `ink`/`muted`。正负值靠零线方向和带符号数值区分，判断靠位置与文字区分，不用红绿表达涨跌或买卖；也不用铜橙混淆 `caution` 警示。

因子分位用五档深海蓝：`#EEF4F9 / #D6E5F2 / #AFCADF / #7BA7C9 / #124570`，对应分位 `<0.6 / [0.6, 0.75) / [0.75, 0.85) / [0.85, 0.95) / ≥0.95`；前四档墨色字、末档白字。

## Typography

系统无衬线字体栈，不加载外部网页字体（遵守 `default-src 'self'` CSP）；数字统一启用 `tabular-nums`。HTML 文字使用主标题加规范化的正文与紧凑档，全站 HTML 不出现小于 13px 的文字：

- **页面主标题与品牌**：`h1` 与公司档案主标题用 `display`（`28–34px`，字重 `700`，字距 `-0.025em`）；顶栏品牌 `个股研究` 用 `18px`（字重 `700`）配几何台账徽标。
- **正文三阶**：章节标题 `heading`（`19px`，字重 `700`，用于 `h2`、报告结论、摘要卡公司名、组合状态行与政策预算数值）；正文 `body`（`16px`，行高 `1.65`，`h3`、列表、按钮、输入框与关键指标值以字重 `500/700` 与留白区分）；辅助信息 `sm`（`14px`，用于导航、元信息、时间戳、折叠摘要、常规表格与 `<small>`）。
- **紧凑数据档**：`compact`（`13px`）用于数字后的单位、摘要卡与概览及因子明细的指标标签（`.card-keys dt`、`.checkup-label`、`.checkup-prior`、`.factors dt`）、小倍数体征表、因子分位矩阵、内联 `code` 以及 `≤ 480px` 紧凑表格。SVG 图表内部保留 `11px` 轴字与 `12px` 标签数值以匹配 [charts.py](a_share_research/charts.py) 几何避让算法。

公司名与代码分开；标题、结论与反证完整换行，不截断。日期和“研究于 / 资料至 / 基准日”等前缀不拆行。

## Layout

手机单列、左右留白 20px，常规阅读列最大 780px；相关动作同行可换行。间距按 frontmatter 的 `spacing` 使用。条目与图表用 `line` 细线分隔，无装饰卡片或 KPI 大数字墙；多指标用小倍数表。

全站只对四类焦点内容使用纯白工作单面：首页“资金决定”工作单（`decision-sheet`）、投资卡片（`.card` / `.card.full`）、报告档案头（`.stub`）和登录/OAuth 授权单（`.auth-sheet`）。`decision-sheet`、`.stub` 与 `.auth-sheet` 顶部饰以 `3px` `accent` 指示条；首页右栏（研究启动与待处理）、组合与公司子页、初筛批次、图表与表格均直接落在 `background` 纸面上，由发丝线分隔。

首页是唯一宽页：≥1100px 时共用 1160px 内容宽度，顶部左列展示资金决定工作单（`1.85fr`），右列放搜索与待处理（`1fr`），下方为两列等高“值得继续研究”摘要卡；窄屏按资金决定 → 搜索 → 待处理 → 摘要卡单列排列。图表网格手机一列，≥640px 两列。

报告的问题回答、业务与财务清单超过 5 条时先显示 4 条，其余折叠并标条数；报告正文的风险与反证完整展开，摘要卡的折叠规则见下文。

## Elevation & Depth

平面、无阴影。仅上述四类焦点工作单使用纯白 `surface` 与 `1px` `line` 边框。避免卡片套卡片：白色卡片或报告头内部的指标格（`.snapshot`、`.card-keys`、`.checkup`）贴合发丝线分格，不套圆角边框；独立于纸面上的指标格使用 `surface` 底与 `1px` `line` 边。白色卡片或报告头内部展开的出处列表使用 `background` 浅底与左侧 `2px` `accent` 竖线；报告头与正文之间用 `1px` `line` 实线分隔；反证与推翻证据用左侧 `3px` `caution` 竖线，不铺整块底色。

## Shapes

按钮与输入框 `6px` 圆角，四类焦点工作单 `12px` 圆角，独立估值格 `10px` 圆角，判断槽 `8px` 圆角。不出现非交互胶囊徽标或卡片清单圆圈序号；仅任务运行页 `run.html` 的 `.steps` 真实顺序进度步骤保留序号圆圈。

## Components

### 导航、出处与反馈

历史报告有更新的正式研究时提示日期与复核状态，保持原文不跳转。风险与检查点可带入追问草稿，保留原报告关联；不自动提交、不覆盖已有输入。研究库修改关键词保留明确选择的历史/全库范围，清空时重置。

- 登录后通栏纯白顶栏依次提供我的组合、候选初筛、研究库、投资政策和授权管理，与“退出”同为不加下划线的导航链接；当前页以底部 `2px` `accent` 指示条标出（`forced-colors` 模式下保留下划线），桌面与手机触控高度均至少 44px；主要动作至少 48px。正文、清单与卡片中的链接上下各留 0.3em 点击余量，不改变行距。顶栏不吸顶，为章节导航让出移动端纵向空间。“记住此设备”在授权管理页，不占各页首屏。勾选框 20px、标签至少 44px。
- 公司档案首屏提供完整报告入口，章节导航直达判断与风险、财务走势、研究记录及价格参考。研究库提交与分页定位结果标题，无脚本时也可用；返回时保留原滚动位置。
- 报告与批次页用吸顶半透明章节导航，只列实际章节及条目数，随滚动高亮；≥760px 换行完整显示，手机单行横滑，右侧仍有内容时末端渐隐，高亮项滚入可见区；条目数以内联等宽数字只在导航出现一次，不套胶囊底框，报告头不另设计数条。报告头只放判断、结论、与上一份关联报告的判断对照（链到前后变化，原报告未就绪时不链接）、立场与核对状态；行情估值格放在“财务与走势”章首，格标签用短名，长口径（如每股分红的税前、除权日与股本折算）写进格下注释。
- 出处用 `<details>`，摘要以 middot 排版显示“原文 N · 计算 N · 表值 N”，不用胶囊底框，章节支持统一展开/收起；折角指示开合，悬停加下划线。风险与检查点的“追问”与出处同行，同为悬停才加下划线。整段链接（卡片清单条目、研究库公司名）平时不加下划线，悬停变 `accent` 加下划线。
- 正常状态不占行：卖方预测全覆盖、报告状态有效、盲研究模式、未附研究问题等默认情况不写出，只在不足或异常时说明；内部编号与哈希只放详情页。修订或变动指标用对照小格。同一数字在一页只出现一次：报告有立场价格格时，行情格与立场行不再重复收盘价和门槛价；近 5 年 PE 分位合为一格。
- 判断刻度三档同色：暂不值得 / 需要谨慎 / 值得继续研究，置于 `band` 槽内，仅当前档填 `accent`；列表用三格 `10×6px` 空心/实心刻度配纯文字判断标签（不用胶囊底框），未选格为 `control` 空心框。
- 批次明细中的“选定 / 机械前五”属性标签用左侧 `2px` 竖线排版，不用实心胶囊底框。
- 我的组合首屏依次为监控状态、状态原因、评估时间，再以辅助字号列持仓家数、账户来源与最近对账，最后是上传凭证、记成交与账户收益。持仓级待复核项决定组合状态但列在各持仓下，状态行后点名涉及的持仓与项数并链到其待补证据；账本已晚于评估版本时不点名，改由版本提示紧随状态。
- 资金决定先列方向、公司和裁决后的可执行股数，调整或拒绝写明原因，再列资金来源与去向、相对维持的理由、推翻证据及有效期。维持的持仓按只数折叠，能从代码查看公司总览；整份建议为维持时只展示维持理由。

### 投资卡片

实现见 [_card.html](a_share_research/templates/_card.html)。

顺序统一为身份与判断 → 一句话结论 → 数字 → 反证与检查点。身份含公司名、代码、研究/资料日期和过期提示；结论去掉重复判断前缀。**摘要卡与完整卡在结论之后、数字之前完整展示报告时点的边界警示与 `open_questions`，不折叠、不补造，也不改变排序或通过状态**。

| 形态 | 数字 | 反证与后续 |
|---|---|---|
| 首页摘要卡 | 营收同比、扣非同比、市盈率、股息率四格，注明累计期与估值收盘日 | 首条反证全文与结论同等醒目、不加序号，其余风险与检查点合并折叠并标条数，折叠内反证以等宽数字从 `2.` 续编；卡脚进入报告或档案 |
| 公司档案完整卡 | 财务概览按成长、盈利、现金、健康、估值五维，每行三格；最新保存值附上年同期值与单位，不推导变化或评分 | 风险与检查点以等宽数字 `1.` / `2.` 全部展开；下方“财务体征”默认折叠，注明来源报告与单季/历年口径，与累计概览区分 |

首页常驻搜索、研究问题选填折叠；待处理按进行中任务 → 待核查追问 → 资料过期汇总排列，全部为空时整块不显示。资料过期按法定披露截止日汇总为一行，展开列公司，卡片不再逐张提示。公司区只放“值得继续研究”摘要卡，组标题已写明判断，卡内不再重复判断徽标（复核未通过仍标出），组内最新在前，其余判断经研究库查看；同行卡片等高、数字格对齐。

清单条目链接到报告原位置。复核未通过的卡只显示失败状态和上次通过报告的判断与日期，不展示本次判断、结论、数字与清单。

公司档案的行动立场取自所展示报告，附报告日期、行情日与原有效期，明确未按现价更新；研究价值判断、行动立场与技术价格参考分开。情景区分别标示 v1 保守/中性边界与 v2 概率加权期望回报，价格与区域名称不混用；三情景表在手机宽度不横滚，年份列只写年份、口径与单位在表上方说明，数值去尾零。立场快照允许文字换行。

### 图表与候选展示

绘制见 [_charts.html](a_share_research/templates/_charts.html)，几何由 [charts.py](a_share_research/charts.py) 纯函数计算；服务端内联 SVG，横向随列宽伸缩、纵向保持字号。遵守 CSP，只用 SVG 属性与 CSS 类。图表直接落在纸面以保证手机宽度下的绘图空间，不包外框。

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
| 因子矩阵 / 板块分段条 | 矩阵格写因子原值、底色表达冻结的评分分位，表头附色阶图例；选定行左侧 accent 竖条，行尾判断刻度。限制以 caution 文字链接至公司明细；板块占比用等比分段条 |

财务体征有任一可读项即展示；不足两期的行保留并说明，无期间的组略去。分开标明单季/历年与期末口径，逐期读数独立成行。有财务体征时，省去独立的单季利润柱，默认另列现金流转化和同期对比，其余折叠为“更多走势”；无体征时默认前 4 张图。

候选页在 Q20、S10 名单上方各列周期行业席位数，随后展示因子矩阵、行业分布与初筛前表现；逐家明细默认折叠，标明小行业采用的分位口径，并从阅读提示链接至相应方法卡。明细含公司名与代码、选定/机械排名标签、因子原值与分位细条、近 4 年扣非净利迷你柱；筛选规则见[候选实验方案](docs/screening-experiment.md)，批次框架见 [batch.html](a_share_research/templates/batch.html)，候选池明细见 [_batch_pool.html](a_share_research/templates/_batch_pool.html)。

每图都有标题、默认最新值读数、口径与来源，以及“本图数值”折叠列表作为完整 HTML 等价物，键盘与读屏可达。双系列必有图例，单系列不额外加图例。

### 动效与渐进增强

实现见 [app.js](a_share_research/static/app.js)。仅保留控件反馈：按钮按下下沉 1px、折角 140ms 转向，以及明确属性名的颜色与边框过渡（`160ms cubic-bezier(0.22, 1, 0.36, 1)`，不使用 `transition: all`）；减少动效偏好下全部关闭，无图表入场动画。

进度与运行中批次后台更新，仅内容变化时替换正文，保留滚动、折叠状态与键盘焦点，隐藏标签页暂停。连接正常时本地计时继续走，不显示也不播报连接状态；轮询失败或超时显示连接状态与最后同步时间，暂停本地计时，恢复后提示一次并用服务端进度校准；脚本成功加载后才取消普通 meta refresh，无脚本或加载失败仍能刷新。提交按钮以 `aria-busy` 防连点并超时恢复。

图表悬停、点按或可聚焦标记获焦时更新精确读数；鼠标离开恢复摘要，触屏保留末次读数，无脚本用 SVG `<title>`。链接进入折叠条目时展开目标；带 `claim` 的链接由服务端展开。
