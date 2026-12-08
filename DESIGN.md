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
  positive: "#0F6A63"
  placeholder: "#607085"
  chart-1: "#154E84"
  chart-1-dim: "#90B0CA"
  chart-2: "#008B84"
  chart-grid: "#DFE6EE"
  chart-band: "#E2EDF7"
typography:
  fontFamily: 'ui-sans-serif, -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", "Source Han Sans SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
  display:
    fontSize: "clamp(1.75rem, 2.2vw, 2.125rem)"
    fontWeight: 700
  heading:
    fontSize: 19px
    fontWeight: 700
  body:
    fontSize: 16px
    fontWeight: 400
    lineHeight: 1.65
  sm:
    fontSize: 14px
    fontWeight: 400
  compact:
    fontSize: 13px
    fontWeight: 400
  chart:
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

# 产品与界面设计：窗口索引

本文件统一定义产品目标、核心使用路径、体验原则与视觉组件系统。系统边界见 [ARCHITECTURE.md](ARCHITECTURE.md)，开发授权见 [AGENTS.md](AGENTS.md)，样式实现见 [app.css](a_share_research/static/app.css)。

## 产品目标与成功标准

**帮助单一所有者在收盘后决定一笔资金的去向**：从真实账户出发，发现候选、形成有据判断、避开重大亏损，并以客观结果复盘迭代。系统通过两个前瞻问题检验成效：

- **账户真实表现**：剔除外部出入金后，比较账户扣除交易税费后的单位净值走势、区间收益及最大回撤与同期中证 800 全收益基准。
- **建议增量价值**：从同一冻结持仓与现金起算并计入相同后续出入金，对比“采纳冻结建议”与“维持原状”两条模拟路径扣费后的期末资产差额（所有者自行交易影响单列）。

## 核心使用路径

### 收盘后决定资金去向

Web 首屏与 MCP 共用同一账本与建议记录，30 秒内呈现今日改变项，2 分钟内讲清依据：
- **改变与维持**：每项改变列明方向、公司、宿主裁决可执行股数、资金来源与去向、相对维持与仅卖留现的扣费预期对照（含保守情景、±3pp 漂移、已知成本与未知项）、一条可观察的推翻证据及有效期；无更优去向时，“维持现状”及简明理由即为完整答案。存量仓位超限仅作参考，新增买入严格执行冻结政策风控（回撤停买线与止损预算上限）。
- **准现金筹资与重算**：现金不足时可将卖出中证 800 ETF 基准仓（`515800`）与个股买入纳入同一方案试算。所有者自行决定下单，成交后上传凭证对账入账；收盘后若有新入账变动，可在首屏一键按最新账本重算。

### 查证与接续改进

- **候选与档案**：年度初筛与事件发现提供候选，满足[同期双盲研就绪条件](docs/judgment-validation.md#同期盲研与开仓就绪)后进入开仓池；所有者也可输入非金融股代码或简称发起研究（同日无附加问题已有报告时优先给出阅读入口）。公司档案并列报告日冻结估值与最新收盘滚动估值，清晰区分累计、单季与期末口径。
- **报告、纠错与续研**：报告以核心判断、回报来源、最强反证与改判条件开篇，再展开业务、同业、财务与情景估值；通过机械核验与独立复核方可作为正式结论展示，具名缺口显著标出（见[研究规范](docs/research.md#成文机械核验与跨轮复核)）。追问与纠错关联原报告具体位置，通过复核后闭环；接续研究逐条核销旧风险与检查点，按各自冻结契约接受事后记分。

## 体验原则与产品边界

- **坦诚客观**：忠实呈现一手反证、口径差异、数据缺口与核查失败，独立于持仓盈亏与管理层叙事。
- **首屏克制、正文深入**：首屏仅展示直接影响所有者行动的信息，每新增一项待处理或确认须同步精简等量负担；摘要简明直述，正文论证深度充分展开，仅写影响判断的事实、时点与条件，省略免责套话。
- **专注单用户研究与账本**：真实下单与政策切换归属所有者；保持冷静克制的视觉语义，支持键盘与触控无障碍访问。

## 色彩、字体与版式

- **色彩语义**：冷石纸面 `background` 搭配纯白焦点工作单 `surface`、深墨文字 `ink` 与深海蓝强调 `accent`；暖赭石 `caution` 专用于反证、缺口与风险提示（始终配文字标签），低饱和松石绿 `positive` 克制用于正超额、正增值与已达买入门槛提示；支持跟随系统及设置页手动切换的“夜间案头”暗色主题（手动选择由 `<head>` 内同步 [theme.js](a_share_research/static/theme.js) 在首帧前应用，避免主题闪烁）。正负值以零线方向与正负号表达，判断档位以刻度位置与文字表达。正文对比度 ≥4.5:1，图表双系列 `chart-1`/`chart-2` 图形对比度 ≥3:1 且色盲色差 ΔE ≥20（`chart-1-dim` 用于次要对照柱）；因子分位采用五档深海蓝（`#EEF4F9 / #D6E5F2 / #AFCADF / #7BA7C9 / #124570`，对应 `<0.6 / [0.6,0.75) / [0.75,0.85) / [0.85,0.95) / ≥0.95`）。
- **字体层级**：采用本地系统无衬线字体栈（遵守 `default-src 'self'` CSP），数字启用 `tabular-nums`，HTML 最小字号 `13px`：主标题 `display`（`28–34px/700`，顶栏品牌 `18px/700`）、章节与结论 `heading`（`19px/700`）、正文与控件 `body`（`16px/1.65`）、辅助元信息 `sm`（`14px`）、单位与紧凑指标标签 `compact`（`13px`）；SVG 内部轴字 `11px`、数值标签 `12px` 配合 [charts.py](a_share_research/charts.py) 避让布局。公司名与代码分列，标题结论与日期前缀保持完整换行。
- **版式与平面层级**：移动端单列留白 `20px`，顶栏统一 `1160px` 对齐避免切页跳动；研报长文阅读列宽上限 `780px`，我的组合、候选库与研究库宽屏放宽至 `920px`；首页宽屏（`≥1100px`）采用 `1160px` 双栏（左 `1.85fr` 资金决定单含并列方案对照、右 `1fr` 吸顶栏含研究入口、组合水位与提醒，超出视口时栏内独立滚动，下方双列 3 行齐整“值得继续研究”摘要卡）。全站仅四类焦点区域采用纯白 `surface` 工作单（`12px` 圆角、`1px line` 边框、平面零阴影）：首页 `decision-sheet`、投资卡 `.card`、报告档案头 `.stub` 与授权单 `.auth-sheet`（其中三类工作单顶边饰 `3px accent` 条），其余模块直接铺设于 `background` 纸面并以细线分隔；内部出处用 `background` 底配左侧 `2px accent` 竖线，反证用左侧 `3px caution` 竖线，按钮输入框 `6px` 圆角、独立估值格 `10px` 圆角，运行页 `.steps` 展示顺序进度序号。

## 组件、卡片与图表

### 导航、出处与页面结构

- **顶栏与章节导航**：顶栏提供我的组合、候选库、研究库、设置与退出（当前页底标 `2px accent`，触控高度 `≥44px`、主动作 `≥48px`）。报告与批次页设单行吸顶半透明章节导航，基于滚动位置高亮并内联显示章节条数。默认正常态（如盲研模式、卖方全覆盖）静默省略，同一数值单页单次展示。
- **出处、刻度与追问**：出处采用 `<details>` 折叠（摘要显示“原文 N · 计算 N · 表值 N”，支持整章展开）；风险与检查点支持一键带入关联原报告的追问草稿。判断刻度为三格只读指示（暂不值得 / 需要谨慎 / 值得继续研究，当前格填 `accent`）。
- **核心业务页信息序**：
  - **我的组合**（进入政策与评估）：① 总资产、现金占比、组合止损风险三格（直接复用最新监控评估）及快捷操作行；② 待处理区（未入账回执、待核对项，再按评估页同一分级列出止损/超限与复核项，仅观察项另起小字且不计数；账本新于评估时只提示评估版本、不列提醒；首页右栏同步展示紧急与复核项）；③ 按仓位降序排列的持仓行；④ 账本来源与最近回执页脚。
  - **监控评估与账户收益**：评估页置顶时点、状态与三格指标，按紧急度排列止损/超限、复核项、换仓比较与距止损线距离，元数据收于页尾折叠区；对账回执页以入账前后对照列出现金与持仓股数变动。两页完整记录经 `?format=json` 链接查看，不内联原文。收益页首屏展示开户以来账户、基准与超额三格及宿主减仓/AI 自主建议增值合计卡，逐日净值、逐条建议与初筛池对比按需展开（逻辑见 [capital_scoring.py](a_share_research/capital_scoring.py)）。
  - **资金决定单**：展示改变方向、可执行股数及裁决说明、方案四格指标（扣费预期、保守情景、±3pp 漂移、已知成本），维持持仓与备选方案 `alternatives` 默认折叠。

### 投资卡片

实现见 [_card.html](a_share_research/templates/_card.html)，统一按**身份与判断 → 一句话结论 → 边界警示与 `open_questions`（完整展开） → 核心数字 → 反证与检查点**排列；复核未通过的卡片仅展示失败状态及上次通过报告信息。首页摘要卡展示营收同比、扣非同比、PE 与股息率并共用风险/检查点折叠区；公司档案完整卡按成长、盈利、现金、健康、估值五维展示最新值与上年同期值，风险与检查点全展开，下方折叠单季/历年“财务体征”，并区分 v1 保守/中性边界与 v2 期望回报区间。

### 图表与候选展示

几何由 [charts.py](a_share_research/charts.py) 纯函数生成并经 [_charts.html](a_share_research/templates/_charts.html) 输出服务端内联 SVG，仅绘制已保存核实值（缺值断线或留空注明原因），每图附标题、最新读数、口径来源及“本图数值”无障碍折叠表：
- **核心图形**：财务体征小倍数表（近 8 单季流量柱 + 期末余额折线）、盈利与现金流转化阶梯瀑布、资金营运/同行双横条、年度/TTM 柱图、时点线图、同比/收益/漏斗横条、同期百分比哑铃图、短期价位刻度、历史判断轨迹及初筛因子分位矩阵（见 [report.html](a_share_research/templates/report.html)、[batch.html](a_share_research/templates/batch.html)）。
- **候选库与年度基线**：候选库默认展开全部持仓及可交易近门槛公司，其余有效候选、延后复核卡与受限板块公司收于“其余候选”折叠区；年度基线展示 Q20/S10 周期席位数、因子矩阵与行业分布，逐家明细默认折叠并链接对应方法卡。

### 动效与渐进增强

实现见 [app.js](a_share_research/static/app.js)。仅对按钮按压（`1px`）、折叠箭头（`140ms`）与显式颜色边框属性启用轻量过渡（`prefers-reduced-motion` 下关闭）。运行中任务与批次后台轮询仅在正文变化时增量替换并保留滚动与焦点，断连时显示同步状态；页面始终携带服务端 `meta refresh`，脚本在 `load` 后以 `window.stop()` 取消它并接管增量轮询，脚本禁用或加载失败时仍按时刷新（图表退回 SVG `<title>`）。
