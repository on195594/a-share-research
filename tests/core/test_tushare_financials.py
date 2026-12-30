from __future__ import annotations

import pandas as pd
import pytest

from a_share_research.core.providers.tushare_financials import (
    BALANCE_SHEET_SOURCE,
    CASHFLOW_SOURCE,
    DIVIDEND_SOURCE,
    FINA_INDICATOR_SOURCE,
    INCOME_SOURCE,
    TushareDividendProvider,
    TushareFinancialProvider,
)


class _FakeFinancialClient:
    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames
        self.calls: list[tuple[str, dict[str, object]]] = []

    def _response(self, endpoint: str, kwargs: dict[str, object]) -> pd.DataFrame:
        self.calls.append((endpoint, kwargs))
        return self.frames[endpoint].copy()

    def fina_indicator(self, **kwargs: object) -> pd.DataFrame:
        return self._response("fina_indicator", kwargs)

    def income(self, **kwargs: object) -> pd.DataFrame:
        return self._response("income", kwargs)

    def balancesheet(self, **kwargs: object) -> pd.DataFrame:
        return self._response("balancesheet", kwargs)

    def cashflow(self, **kwargs: object) -> pd.DataFrame:
        return self._response("cashflow", kwargs)

    def dividend(self, **kwargs: object) -> pd.DataFrame:
        return self._response("dividend", kwargs)

    def fund_div(self, **kwargs: object) -> pd.DataFrame:
        return self._response("fund_div", kwargs)


def _statement_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts_code": ["600036.SH"],
            "ann_date": ["20260425"],
            "f_ann_date": ["20260426"],
            "end_date": ["20251231"],
            "report_type": ["1"],
            "comp_type": ["2"],
            "end_type": ["4"],
            "update_flag": ["1"],
            "n_income_attr_p": ["148000000000"],
        }
    )


def _frames() -> dict[str, pd.DataFrame]:
    statement = _statement_frame()
    return {
        "fina_indicator": pd.DataFrame(
            {
                "ts_code": ["600036.SH"],
                "ann_date": ["20260425"],
                "end_date": ["20251231"],
                "update_flag": ["1"],
                "roe_waa": ["15.2"],
                "bps": ["42.1"],
            }
        ),
        "income": statement,
        "balancesheet": statement.rename(columns={"n_income_attr_p": "total_assets"}),
        "cashflow": statement.rename(columns={"n_income_attr_p": "n_cashflow_act"}),
        "dividend": pd.DataFrame(
            {
                "ts_code": ["600036.SH"],
                "end_date": ["20251231"],
                "ann_date": ["20260320"],
                "div_proc": ["实施"],
                "cash_div": ["1.80"],
                "cash_div_tax": ["2.00"],
                "record_date": ["20260710"],
                "ex_date": ["20260713"],
                "imp_ann_date": ["20260701"],
            }
        ),
    }


def test_indicator_history_keeps_unavailable_common_keys_null() -> None:
    client = _FakeFinancialClient(_frames())
    provider = TushareFinancialProvider(token="fake-token", client=client)

    result = provider.fetch_indicator_history("600036", "2025-01-01", "2026-07-20")

    assert result.status == "ok"
    assert result.source == FINA_INDICATOR_SOURCE
    assert result.source_as_of == "2026-04-25"
    assert result.value is not None
    row = result.value.iloc[0]
    assert row["endpoint"] == "fina_indicator"
    for column in ("f_ann_date", "report_type", "comp_type", "end_type"):
        assert pd.isna(row[column])
    assert client.calls[0] == (
        "fina_indicator",
        {
            "ts_code": "600036.SH",
            "start_date": "20250101",
            "end_date": "20260720",
            "fields": (
                "ts_code,ann_date,end_date,update_flag,roe_waa,netprofit_yoy,"
                "debt_to_assets,grossprofit_margin,bps,or_yoy,dt_netprofit_yoy,profit_dedt"
            ),
        },
    )


@pytest.mark.parametrize(
    ("method_name", "endpoint", "source"),
    [
        ("fetch_income_history", "income", INCOME_SOURCE),
        ("fetch_balance_history", "balancesheet", BALANCE_SHEET_SOURCE),
        ("fetch_cashflow_history", "cashflow", CASHFLOW_SOURCE),
    ],
)
def test_statement_history_preserves_point_in_time_keys(
    method_name: str,
    endpoint: str,
    source: str,
) -> None:
    client = _FakeFinancialClient(_frames())
    provider = TushareFinancialProvider(token="fake-token", client=client)

    result = getattr(provider, method_name)("600036", "2025-01-01", "2026-07-20")

    assert result.status == "ok"
    assert result.source == source
    assert result.source_as_of == "2026-04-26"
    assert result.value is not None
    row = result.value.iloc[0]
    assert row["endpoint"] == endpoint
    assert row["ann_date"] == "2026-04-25"
    assert row["f_ann_date"] == "2026-04-26"
    assert row["end_date"] == "2025-12-31"
    assert row["report_type"] == "1"
    assert row["comp_type"] == "2"
    assert row["update_flag"] == "1"
    assert result.fetched_at
    numeric = {"income": "n_income_attr_p", "balancesheet": "total_assets", "cashflow": "n_cashflow_act"}[endpoint]
    assert row[numeric] == "148000000000"  # statement payloads retain source units/types
    assert client.calls[0][0] == endpoint
    assert client.calls[0][1]["start_date"] == "20250101"
    assert client.calls[0][1]["end_date"] == "20260720"


@pytest.mark.parametrize(('code', 'symbol', 'endpoint', 'announced'), [
    ('002620', '002620.SZ', 'dividend', 'imp_ann_date'),
    ('515220', '515220.SH', 'fund_div', 'imp_anndate'),
])
def test_order_calendar_uses_the_securitys_implementation_notice(code, symbol, endpoint, announced):
    # Actual 2026-12-31 ex-dates: stock distribution and exchange-traded fund payout.
    day = '20261226' if endpoint == 'dividend' else '20261228'
    frame = pd.DataFrame([{'ts_code': symbol, 'div_proc': '实施', announced: day, 'ex_date': '20261231'},
                          {'ts_code': symbol, 'div_proc': '预案', announced: None, 'ex_date': None}])
    client = _FakeFinancialClient({endpoint: frame})
    provider = TushareDividendProvider(token='fixture', client=client)
    result = provider.fetch_ex_dates(code)
    assert result.status == 'ok' and result.source == f'tushare.{endpoint}'
    assert result.value.to_dict('records') == [{'imp_ann_date': f'2026-12-{day[-2:]}', 'ex_date': '2026-12-31'}]
    assert client.calls[0][1]['ts_code'] == symbol

    client.frames[endpoint] = frame.iloc[:0]
    assert provider.fetch_ex_dates(code).value.empty
    for bad in (frame.drop(columns=[announced]), frame.assign(ts_code='601899.SH'),
                frame.assign(ex_date=None), frame.assign(ex_date='20260231'), frame.assign(div_proc=None)):
        client.frames[endpoint] = bad
        assert provider.fetch_ex_dates(code).status == 'failed'


def test_dividend_history_preserves_tax_semantics_and_dates() -> None:
    client = _FakeFinancialClient(_frames())
    provider = TushareDividendProvider(token="fake-token", client=client)

    result = provider.fetch_dividend_history("600036")

    assert result.status == "ok"
    assert result.source == DIVIDEND_SOURCE
    assert result.source_as_of == "2026-07-01"
    assert result.value is not None
    row = result.value.iloc[0]
    assert row["cash_div"] == pytest.approx(1.8)  # official field: after tax
    assert row["cash_div_tax"] == pytest.approx(2.0)  # official field: before tax
    assert row["record_date"] == "2026-07-10"
    assert row["ex_date"] == "2026-07-13"
    assert client.calls == [("dividend", {"ts_code": "600036.SH"})]


def test_empty_dividend_history_is_valid_no_event_result() -> None:
    frames = _frames()
    frames["dividend"] = frames["dividend"].iloc[0:0]
    provider = TushareDividendProvider(
        token="fake-token", client=_FakeFinancialClient(frames)
    )

    result = provider.fetch_dividend_history("600036")

    assert result.status == "ok"
    assert result.value is not None
    assert result.value.empty
