"""Stock-code parsing examples and explicitly invalid format variants."""

import pytest

from a_share_research.core import boards
from a_share_research.core.stock_codes import (
    infer_ts_code, normalize_key, parse_code, to_tushare_security_code, to_tushare_stock_code,
)


@pytest.mark.parametrize("key,suffix", [
    ("603606", "SH"),
    ("000333", "SZ"),
    ("831001", "BJ"),
    ("300750", "SZ"),
])
@pytest.mark.parametrize("explicit_suffix", [False, True])
@pytest.mark.parametrize("padding", ["", " \t\n"])
def test_valid_codes(key, suffix, explicit_suffix, padding):
    code = f"{key}.{suffix}" if explicit_suffix else key
    code = f"{padding}{code}{padding}"
    assert parse_code(code) == (key, suffix if explicit_suffix else None)
    assert normalize_key(code) == key
    assert infer_ts_code(code) == f"{key}.{suffix}"


@pytest.mark.parametrize("code", [
    "603606.SS",
    "abc",
    "60360",
    "6036060",
    "\u0660\u0661\u0662\u0663\u0664\u0665",
    "６０３６０６.SH",
    "603606.sh",
    "603606. SH",
    "603 606",
    "603606\n.SH",
    "603606.SH.extra",
    None,
    "",
    " \t\n",
    603606,
    b"603606",
])
@pytest.mark.parametrize("parse", [parse_code, normalize_key, infer_ts_code])
def test_invalid_codes(code, parse):
    with pytest.raises(ValueError) as error:
        parse(code)
    assert str(error.value) == "股票代码必须为6位数字或带.SH/.SZ/.BJ后缀"


def test_explicit_suffix_is_preserved():
    # Deliberately mismatched exchange: explicit suffixes are not inferred again.
    assert infer_ts_code("603606.SZ") == "603606.SZ"


def test_tushare_stock_code_supports_beijing_exchange() -> None:
    assert to_tushare_stock_code("920000") == "920000.BJ"
    assert to_tushare_stock_code("430047.BJ") == "430047.BJ"


def test_exchange_funds_map_to_their_exchange_and_stay_out_of_stock_codes() -> None:
    # Shanghai ETFs are 51/56/58xxxx, Shenzhen ETFs 159xxx; no A-share stock uses these prefixes.
    funds = {"515800": "515800.SH", "510300": "510300.SH", "563300": "563300.SH", "588000": "588000.SH",
             "159915": "159915.SZ"}
    assert {code: to_tushare_security_code(code) for code in funds} == funds
    assert all(boards.exchange_fund(code) for code in funds)
    stocks = {"600900": "600900.SH", "000001": "000001.SZ", "300750": "300750.SZ", "688981": "688981.SH",
              "920000": "920000.BJ"}
    assert {code: to_tushare_security_code(code) for code in stocks} == stocks
    assert not any(boards.exchange_fund(code) for code in stocks)
    with pytest.raises(ValueError):
        to_tushare_stock_code("515800")
