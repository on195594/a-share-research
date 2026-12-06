# TuShare Provider 接口

从 `a_share_research.core.providers` 导入下列 Provider，返回统一的 `MarketDataResult`（值、状态、来源、抓取时间、来源日期、请求指纹与行数）。凭据按构造参数、`TUSHARE_TOKEN`、显式 `env_path` 顺序读取；显式空 Token 禁用访问，缺凭据返回 `AUTH_MISSING`。

## 行情与行业

`TushareFundamentalsProvider.fetch_industry_map()` 从 `stock_basic` 返回六位代码到行业的映射（`source_as_of` 为空）。缓存默认位于 `~/.cache/a_stock_lib/tushare_industry_map.json`（TTL 30 天，按 `fetched_at` 计，支持 `cache_path`/`ttl_seconds`）；容器内因 HOME 不可写，政策采集与资金快照固定使用 `paths.industry_cache_path(DATA_DIR)`（数据库目录下 `.cache/a_stock_lib/tushare_industry_map.json`）。`read_cached_industry_map()` 只读缓存（过期 `CACHE_STALE`、缺损或未来时间 `CACHE_MISSING`）；`fetch_industry_map()` 默认先读有效缓存，`force_refresh=True` 强制回源，写缓存失败仍返回 `degraded`（`CACHE_WRITE_FAILED`）。

股票交易所后缀由 [stock_codes.to_tushare_stock_code](../stock_codes.py) 统一处理，指数代码由 `to_tushare_index_code` 规范化。`TushareMarketDataProvider` 的 `source_as_of` 取最后观察日，`freshness_days` 相对请求截止日。

价格参考的交易日历、日线、复权因子、指数及申万同行成分统一经[行情网关](../market.py)查询。成分缓存按查询参数与上海日期区分，历史行情按接口与原始参数区分，当日和未来截止的行情查询实时取数。行情及估值 Provider 接入网关时，缓存命中与回源均经同一个端点解码器；命中不合格时按原键回源，仅合格响应写入，缓存保留 TuShare 原始列与单位。显式注入客户端的回放直接使用指定客户端。

- `fetch_index_bars(symbol, start_date, end_date)`：闭区间升序 `date/close`，支持 SH、SZ、CSI（含 `H00300.CSI` 等全收益指数）；非法参数、缺列、非正/非有限值、重复日期或越界均失败。
- `fetch_daily_bars(code, start_date, end_date)`：闭区间不复权日线，停牌日无行。
- `fetch_suspended_days(code, start_date, end_date)`：仅返回 `suspend_d` 满足 `suspend_type=S` 且 `suspend_timing` 为空的全天停牌；日内暂停不作旧价补齐依据。
- `fetch_trading_calendar(start_date, end_date)`：读 `trade_cal` 上交所开闭市日历并核对日期连续性（净值以日历核对基准缺口，不用缺失指数序列反推交易日）。
- `fetch_close_price(code, target_date)`：取目标日及此前 10 个自然日内最近有效收盘价；命中当日为 `ok`，较早交易日为 `degraded`（`NEAREST_AVAILABLE_PRICE`），无则失败。

## 估值、财务与分红

- **估值**：`TushareValuationProvider().fetch_valuation_history(code, start_date, end_date)` 的 `.value` 为 DataFrame，含 `ts_code`、`trade_date`、`close`、`pe`、`pe_ttm`、`pb`、`ps`、`ps_ttm`、`dv_ratio`、`dv_ttm`、`total_mv`、`circ_mv`（股息率单位 `%`，市值万元，亏损股 PE 可空；[TuShare 每日指标](https://tushare.pro/document/2?doc_id=32)）。
- **财务**：`TushareFinancialProvider` 的 `fetch_indicator_history`、`fetch_income_history`、`fetch_balance_history`、`fetch_cashflow_history` 接受 `YYYYMMDD` 或 ISO 日期并统一转为 `YYYYMMDD`。保留 `ts_code`、`endpoint`、`ann_date`、`f_ann_date`、`end_date`、`report_type`、`comp_type`、`end_type`、`update_flag`；三大报表 `source_as_of` 优先取有效 `f_ann_date`（缺则 `ann_date`），指标缺 `f_ann_date` 及报表分类字段时以 `ann_date` 为准，其中 `or_yoy`、`dt_netprofit_yoy` 分别为营收与扣非净利同比（[财务指标](https://tushare.pro/document/2?doc_id=79) · [利润表](https://tushare.pro/document/2?doc_id=33) · [资产负债表](https://tushare.pro/document/2?doc_id=36) · [现金流量表](https://tushare.pro/document/2?doc_id=44)）。
  利润表按显式列清单取数（[`INCOME_FIELDS`](providers/tushare_financials.py)，含默认不返回的 `oth_income`、`credit_impa_loss`）；工业企业 `forex_gain` 实测恒空，故不接，汇兑近似由财务费用明细派生。`fetch_region_mix_history` 取 `fina_mainbz` 的地区口径（`type='D'`），该接口无公告日，只按 `end_date` 归期，无记录返回空表；已公告期、人民币与重复行清洗规则见[材料口径](../material.py)（原表呈现，不做境内外归类，境外占比由研究员自行归类计算并写明口径）。
- **所有制**：`sources.ownership` 取 `stock_basic` 的 `act_name`、`act_ent_type`，为取数日静态登记，非唯一时报错，性质为空不展示。
- **外部利率与汇率**：宏观序列在[`conditions.MACRO`](../conditions.py)，2026-12-05 实测 `us_tycr`、`fx_daily`（仅 `USDCNH.FXCM`，`USDCNY.FXCM` 无数据，周五为重复周四收盘的单笔报价残行，按 `tick_qty` 剔除）可用，按月末最后一个观测日采样；`yc_cb` 返回“没有接口访问权限”，未接入。
- **分红**：`TushareDividendProvider().fetch_dividend_history(code)` 中 `cash_div` 为税后、`cash_div_tax` 为税前；生效日优先取 `imp_ann_date`（缺则 `ann_date`），无记录返回 `status="ok"` 与空 DataFrame（[TuShare 分红送股](https://tushare.pro/document/2?doc_id=103)）。

## 限流、重试、错误与测试

默认共用进程级 180 次/分钟限流器，仅对超时或连接类异常重试一次；错误信息已脱敏移除已知 Token，常见错误码：`PERMISSION_DENIED`、`RATE_LIMITED`、`TIMEOUT`、`REMOTE_DISCONNECTED`、`INVALID_ARGUMENT`、`EMPTY_RESPONSE`、`MISSING_COLUMNS`、`SCHEMA_CHANGED`、`SOURCE_STALE`（定义见[结果类型与错误码](market_data.py)）。离线单测位于 `tests/core/`，其他测试入口见[测试说明](../../tests/README.md)。
