"""Public sources for one fast task about a fixed set of companies; no database or arbitrary URL/file access."""
from collections.abc import Collection
from dataclasses import replace
from datetime import datetime, timedelta
import re
from typing import Literal

from mcp import types
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from a_share_research import db, industry, market, material, sources
from a_share_research.account.nav import latest_close_day
from a_share_research.core import boards, stock_codes
from a_share_research.core.json_schema import strict_tool_schema
from a_share_research.core.market_data import ProviderTransportError
from a_share_research.prompts import load_texts
from a_share_research.runner_mcp import receipt


class PublicDataArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    topic: Literal['prices', 'benchmark', 'industry', 'financials', 'announcements']
    code: str | None = Field(default=None, pattern=r'^[0-9]{6}$')
    query: str | None = Field(default=None, max_length=40)


class DisclosurePageArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    document: int = Field(ge=1)
    page: int | None = Field(default=None, ge=1)
    count: int | None = Field(default=None, ge=1, le=5)
    query: str | None = Field(default=None, max_length=120)


_DESCRIPTIONS = load_texts("portfolio/tools/descriptions.json", "public_data", "disclosure_page", templates={
    "public_data": {"report_days": sources.DEFAULT_REPORT_DAYS, "recent_days": sources.DEFAULT_ANNOUNCEMENT_DAYS},
})
PUBLIC = types.Tool(
    name='public_data', description=_DESCRIPTIONS['public_data'],
    input_schema=strict_tool_schema(PublicDataArgs, omit_optional_nulls=True),
)
PAGE = types.Tool(
    name='disclosure_page', description=_DESCRIPTIONS['disclosure_page'],
    input_schema=strict_tool_schema(DisclosurePageArgs, omit_optional_nulls=True),
)


class Evidence:
    def __init__(self, codes: Collection[str], captured_at: datetime):
        self.codes = frozenset(codes)
        captured = captured_at.astimezone(db.SHANGHAI)
        self.captured_day = captured.date()
        self.end = latest_close_day(captured)
        self.documents: list[sources.Document] = []
        self._doc_ids: dict[str, int] = {}
        self._cache: dict[tuple, dict] = {}

    def read(self, name, args):
        try:
            if name == PAGE.name:
                parsed = DisclosurePageArgs.model_validate(args)
                try:
                    return receipt(self._page(parsed) | {'retrieved_at': db.now()})
                except (sources.SourceError, ProviderTransportError):
                    return receipt({'error': '该披露原文暂不可用'}, error=True)
            if name != PUBLIC.name:
                return receipt({'error': '未知取证工具'}, error=True)
            parsed = PublicDataArgs.model_validate(args)
        except ValidationError:
            return receipt({'error': '参数不符合本轮工具格式'}, error=True)

        if parsed.topic == 'benchmark':
            if parsed.query is not None or (parsed.code is not None and parsed.code not in self.codes):
                reason = '仅限本轮材料中的公司' if parsed.code is not None and parsed.code not in self.codes else '参数不符合本轮工具格式'
                return receipt({'error': reason}, error=True)
        else:
            if parsed.code is None or (parsed.query is not None and parsed.topic != 'announcements'):
                return receipt({'error': '参数不符合本轮工具格式'}, error=True)
            if parsed.code not in self.codes:
                return receipt({'error': '仅限本轮材料中的公司'}, error=True)

        query = (parsed.query or '').strip()
        key = (parsed.topic, None if parsed.topic == 'benchmark' else parsed.code, query)
        try:
            if key not in self._cache:
                self._cache[key] = self._data(parsed.topic, parsed.code, query)
            return receipt(self._cache[key] | {'retrieved_at': db.now()})
        except (sources.SourceError, ProviderTransportError, market.ScreenError):
            return receipt({'error': '该项公开资料暂不可用'}, error=True)

    def _page(self, args: DisclosurePageArgs) -> dict:
        if args.document > len(self.documents):
            return {'gap': '没有该披露编号'}
        doc = self.documents[args.document - 1]
        if not doc.pages:
            doc = sources.fetch(replace(doc))
            self.documents[args.document - 1] = doc
        start = args.page or 1
        terms = [re.sub(r'\s+', '', term) for term in (args.query or '').split() if term.strip()]
        limit = args.count or (3 if terms else 1)
        if terms:
            hits = [i + 1 for i, text in enumerate(doc.pages)
                    if (squashed := re.sub(r'\s+', '', text)) and all(t in squashed for t in terms)]
            selected = [p for p in hits if p >= start][:limit]
            if not selected:
                return dict(source='巨潮资讯', document=doc.info(), pages=len(doc.pages),
                            matched_pages=hits[:60], gap='未匹配到包含全部关键词的页面', text='')
        else:
            if start > len(doc.pages):
                return {'gap': '页码超出披露范围', 'pages': len(doc.pages)}
            hits = []
            selected = list(range(start, min(start + limit, len(doc.pages) + 1)))
        snippets = {str(n): doc.pages[n - 1][:12000] for n in selected}
        text = snippets[str(selected[0])] if len(selected) == 1 else '\n\n'.join(
            f'[第{n}页]\n{snippets[str(n)]}' for n in selected)
        out: dict = dict(source='巨潮资讯', document=doc.info(), page=selected[0], pages=len(doc.pages),
                         selected_pages=snippets, text=text,
                         truncated=any(len(doc.pages[n - 1]) > 12000 for n in selected))
        if terms:
            out['matched_pages'] = hits[:60]
        return out

    def _data(self, topic: str, code: str | None, query: str) -> dict:
        if topic in ('prices', 'benchmark'):
            provider = market.market_data_provider()
            dates = (str(self.end - timedelta(days=120)), str(self.end))
            if topic == 'benchmark':
                code = market.CSI_800_TOTAL_RETURN
                result = provider.fetch_index_bars(code, *dates)
            else:
                assert code is not None
                result = provider.fetch_daily_bars(code, *dates)
            if result.value is None:
                raise sources.SourceError('缺日线')
            return dict(source=result.source, code=code, as_of=result.source_as_of,
                        rows=market.frame_records(result.value.tail(60)))
        assert code is not None
        if boards.exchange_fund(code):
            return {'gap': 'ETF 不适用个股资料；可用 prices 和 benchmark'}
        try:
            stock_codes.to_tushare_stock_code(code)
        except ValueError:
            return {'gap': '该标的不支持个股资料，仅有适用的行情或基准'}
        if topic == 'announcements':
            if query:
                docs, coverage = sources.announcements(code, query=query, days=sources.DEFAULT_REPORT_DAYS, end=self.captured_day)
            else:
                periodic = sources.reports(code, end=self.captured_day)
                recent, coverage = sources.announcements(code, end=self.captured_day)
                merged: dict[str, sources.Document] = {}
                for doc in (*periodic, *recent):
                    merged.setdefault(doc.url, doc)
                docs = sorted(merged.values(), key=lambda d: (d.announced, d.period), reverse=True)
                coverage = dict(coverage) | {'periodic_since': str(self.captured_day - timedelta(days=sources.DEFAULT_REPORT_DAYS)),
                                             'periodic_count': len(periodic)}
            rows = []
            for doc in docs:
                doc_id = self._doc_ids.get(doc.url)
                if doc_id is None:
                    self.documents.append(doc)
                    doc_id = len(self.documents)
                    self._doc_ids[doc.url] = doc_id
                rows.append(dict(document=doc_id, title=doc.title, period=doc.period or None, announced=doc.announced))
            return dict(source='巨潮资讯', code=code, coverage=coverage, rows=rows)
        if topic == 'industry':
            data = industry.industry_trend(code, end=self.end)
            return dict(source='TuShare 申万二级', code=code, basis=data['basis'],
                        rows=[{k: row[k] for k in ('label', 'unit', 'values')} for row in data['rows']])

        fin = sources.financials(code, end=self.captured_day)
        gaps: list[str] = []
        market_row: dict = {}
        valuation_history: pd.DataFrame | None = None
        try:
            market_row, valuation_history = sources.valuation_with_history(code, end=self.end)
        except (sources.SourceError, ProviderTransportError) as exc:
            gaps.append(f'日估值暂不可用：{exc}')
        if str(fin['income'].sort_values('end_date')['comp_type'].iloc[-1]) != '1':
            out: dict = {'gap': '非普通企业，通用财务口径不适用'}
            if market_row:
                out['trade_date'] = market_row['trade_date']
                out['ratios'] = {k: market_row[k] for k in ('close', 'pe_ttm', 'pb', 'dv_ttm')
                                 if pd.notna(market_row.get(k))}
            return out
        divs = None
        if market_row:
            try:
                divs = sources.dividends(code)
            except (sources.SourceError, ProviderTransportError) as exc:
                gaps.append(f'分红记录未取得：{exc}')
        rows = material.financial_table(fin, market_row, divs)
        if market_row and valuation_history is not None:
            try:
                rows.extend(material.pe_quantile_rows(valuation_history, code, str(market_row['trade_date'])))
            except sources.SourceError as exc:
                gaps.append(str(exc))
            try:
                rows.extend(material.core_pe_quantile_rows(valuation_history, fin['indicator'], code, str(market_row['trade_date']),
                                                           income=fin['income']))
            except sources.SourceError as exc:
                gaps.append(str(exc))
        result: dict = dict(source='TuShare 定期财务报表与日估值' if market_row else 'TuShare 定期财务报表',
                            code=code, rows=rows)
        if market_row:
            result['trade_date'] = market_row['trade_date']
        if gaps:
            result['gaps'] = gaps
        return result
