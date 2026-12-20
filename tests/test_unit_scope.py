"""Unit scope of a quoted figure, on captured report pages; no page text is ever altered.

Page subsets model what a researcher has read so far; they add no financial facts.
"""
import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

from a_share_research.material import Material
from a_share_research.research_tools import ResearchTools, calculate, unit_hints, unit_scope
from a_share_research.sources import Document

DOCUMENTS = {d["key"]: d for d in json.loads((Path(__file__).parent / "data/unit-scope-pages.json").read_text())["documents"]}


def material(key, *read):
    sample = DOCUMENTS[key]
    pages = {str(n): sample["pages"][str(n)] for n in read}
    doc = Document(**sample["document"])
    return Material(doc.code, doc.name, doc, {}, {}, [], doc.announced,
                    {"sources": {"D1": {"document": doc.info(), "pages": pages, "raw_pages": {}}}})


def operand(page, line, value, unit, end_line=None):
    return {"source": "D1", "page": page, "line": line, "value": value, "unit": unit,
            **({"end_line": end_line} if end_line else {})}


def compute(held, side):
    return calculate(held.table, "原数复算", "sum", side, side, material=held)


# 东方电缆半年报第186页：万元表在上，元表在下。
PAY = operand(186, 36, "509.55", "万元")
PAYABLE = operand(186, 50, "777,932.67", "元")


def test_two_tables_on_one_page_keep_their_own_units():
    held = material("orient_half", 186)
    for side in (PAY, PAYABLE):
        assert compute(held, side)["unit"] == side["unit"]
    for side, wrong, declared in ((PAY, "元", "万元"), (PAYABLE, "万元", "元")):
        with pytest.raises(ValueError, match=rf"页面声明单位为 {declared}（D1第186页.*不能按 {wrong} 输入"):
            compute(held, side | {"unit": wrong})


# 宁德时代三季报：第5页声明千元，合并资产负债表续到第7页，无续表字样。
DEBT = operand(7, 30, "39,897,579", "千元")


def test_continuation_inherits_the_unit_only_through_read_pages():
    held = material("catl_q3", 5, 6, 7)
    before = deepcopy(held.extra["sources"])
    row = compute(held, DEBT)
    assert row["unit"] == "千元" and Decimal(row["exact_values"]["result"]) == Decimal(39897579 * 2)
    with pytest.raises(ValueError, match="页面声明单位为 千元（D1第5页"):
        compute(held, DEBT | {"unit": "元"})
    # Resolving a unit never writes into the stored evidence.
    assert held.extra["sources"] == before


@pytest.mark.parametrize("read,missing", [((7,), 6), ((5, 7), 6), ((6, 7), 5)])
@pytest.mark.parametrize("unit", ["千元", "元"])
def test_unread_page_breaks_the_chain_with_the_pages_to_read(read, missing, unit):
    with pytest.raises(ValueError) as exc_info:
        compute(material("catl_q3", *read), DEBT | {"unit": unit})
    msg = str(exc_info.value)
    for required in ("D1", "第7页", f"第{missing}页", f"第2–{missing}页", unit):
        assert required in msg
    assert "read_disclosure" not in msg


# 比亚迪半年报：第28页元表之后，第29页开启“六、投资状况分析”。
INVESTED = operand(29, 10, "22,391,316,000.00", "元")


def test_new_section_ends_the_previous_tables_unit():
    held = material("byd_half", 28, 29)
    pages = held.source_registry()["D1"]["pages"]
    scope = unit_scope(pages, 29, pages[29].index("22,391"))
    assert (scope["units"], scope["stop"], scope["page"]) == ([], "heading", 29)
    # The new table writes （元） in its column header; nothing else is inherited across the title.
    assert compute(held, INVESTED)["unit"] == "元"
    with pytest.raises(ValueError, match="未见单位 万元.*新表标题"):
        compute(held, INVESTED | {"unit": "万元"})


def test_quote_may_carry_its_own_declaration():
    held = material("catl_q3", 5)
    quoted = operand(5, 62, "369,813,786", "千元", end_line=67)
    assert compute(held, quoted)["unit"] == "千元"
    with pytest.raises(ValueError, match="页面声明单位为 千元"):
        compute(held, quoted | {"unit": "万元"})


def test_hints_report_own_and_carried_units_without_touching_pages():
    sample = DOCUMENTS["catl_q3"]["pages"]
    pages = {n: sample[str(n)] for n in (5, 6, 7)}
    assert unit_hints(pages, [5, 6, 7]) == {
        "5": {"declared": ["千元"]},
        "6": {"carried": ["千元"], "from_page": 5},
        "7": {"carried": ["千元"], "from_page": 5},
    }
    assert unit_hints({7: pages[7]}, [7]) == {}  # nothing is carried over an unread page
    assert pages == {n: sample[str(n)] for n in (5, 6, 7)}


def test_read_disclosure_returns_hints_beside_untouched_text():
    held = material("catl_q3", 5)
    doc = Document(**DOCUMENTS["catl_q3"]["document"])
    doc.pages = [DOCUMENTS["catl_q3"]["pages"].get(str(n), "") for n in range(1, 8)]
    doc.raw_pages = list(doc.pages)
    held.extra["catalog"] = {"D1": doc.info()}
    tools = ResearchTools(held, None)
    tools.documents["D1"] = doc  # the captured pages stand in for the PDF download
    result = tools.run("read_disclosure", {"source": "D1", "page": 6, "count": 2})
    assert result["unit_hints"]["7"] == {"carried": ["千元"], "from_page": 5}
    assert result["pages"] == {6: doc.pages[5], 7: doc.pages[6]}
    assert held.extra["sources"]["D1"]["pages"][7] == doc.pages[6]
    assert compute(held, DEBT)["unit"] == "千元"


@pytest.mark.parametrize("prefix", [34, 36])
def test_elided_tables_bind_unit_to_selected_value(prefix):
    held = material("orient_half", 186)
    side = PAYABLE | {"line": prefix, "end_line": PAYABLE["line"]}
    assert compute(held, side)["unit"] == "元"
    with pytest.raises(ValueError, match="页面声明单位为 元"):
        compute(held, side | {"unit": "万元"})


@pytest.mark.parametrize("unit", ["元", "万元"])
def test_new_table_with_declaration_removed_has_no_currency(unit):
    held = material("orient_half", 186)
    pages = held.extra["sources"]["D1"]["pages"]
    # Missing-header variant of the lower table on the captured page.
    pages["186"] = pages["186"].replace("单位：元 币种：人民币", "")
    with pytest.raises(ValueError, match="未见单位"):
        compute(held, PAYABLE | {"unit": unit})


def test_missing_column_unit_does_not_default_to_yuan():
    held = material("byd_half", 28, 29)
    pages = held.extra["sources"]["D1"]["pages"]
    # Remove just the column units from the new table of the capture.
    pages["29"] = pages["29"].replace("（元）", "")
    with pytest.raises(ValueError, match="未见单位 元"):
        compute(held, INVESTED)


def test_inline_unit_on_another_occurrence_cannot_override_local_table():
    held = material("orient_half", 186)
    pages = held.extra["sources"]["D1"]["pages"]
    # Same-number variant: make the upper table's unit explicit next to its value,
    # and repeat the number in the lower table, whose declaration is 元.
    pages["186"] = pages["186"].replace("509.55", "509.55万元").replace("777,932.67", "509.55")
    side = PAY | {"end_line": PAYABLE["line"]}
    with pytest.raises(ValueError, match="页面声明单位为 元"):
        compute(held, side)


def test_moutai_dividend_unit_on_the_next_line():
    held = material("moutai_annual", 9)
    side = operand(9, 25, "650.33", "亿元", end_line=26)
    assert compute(held, side)["unit"] == "亿元"
    with pytest.raises(ValueError, match="紧邻单位为 亿元"):
        compute(held, side | {"unit": "万元"})
    # A blank line separates paragraphs. It cannot attach the unit to the preceding number.
    pages = held.extra["sources"]["D1"]["pages"]
    pages["9"] = pages["9"].replace("650.33\n亿元", "650.33\n\n亿元")
    with pytest.raises(ValueError, match="未见单位"):
        compute(held, side)


def test_moutai_personnel_table_stops_currency_but_keeps_its_own_percentage():
    held = material("moutai_annual", 12)
    # Cross-fixture variant: a real currency default must not turn this personnel table into money.
    held.extra["sources"]["D1"]["pages"]["1"] = "除有特别说明外，均以人民币千元为单位"
    for line, end, value in [(27, 27, "806"), (30, 31, "88")]:
        with pytest.raises(ValueError, match="未见单位 千元"):
            compute(held, operand(12, line, value, "千元", end_line=end))
    ratio = operand(12, 28, "2.30", "%")
    assert compute(held, ratio)["unit"] == "%"
    with pytest.raises(ValueError, match="单位"):
        compute(held, ratio | {"unit": "元"})


def test_percentages_belong_to_the_selected_column():
    byd = material("byd_half", 28, 29)
    with pytest.raises(ValueError, match="单位"):
        compute(byd, INVESTED | {"unit": "%"})
    change = operand(29, 10, "2.80", "％")
    assert compute(byd, change)["unit"] == "%"
    moutai = material("moutai_annual", 9)
    side = operand(9, 34, "28.62", "%")
    assert compute(moutai, side)["unit"] == "%"
    with pytest.raises(ValueError, match="单位"):
        compute(moutai, side | {"value": "5,639,300,059.49"})


@pytest.mark.parametrize("negative", ["-509.55", "−509.55", "（509.55）"])
def test_same_amount_with_opposite_signs_uses_its_own_table(negative):
    held = material("orient_half", 186)
    pages = held.extra["sources"]["D1"]["pages"]
    # Repeat the monetary magnitude with opposite sign in the lower 元 table.
    pages["186"] = pages["186"].replace("777,932.67", negative)
    side = PAY | {"end_line": PAYABLE["line"]}
    assert compute(held, side)["unit"] == "万元"
    assert compute(held, side | {"value": "-509.55", "unit": "元"})["unit"] == "元"
    with pytest.raises(ValueError, match="声明单位为 元"):
        compute(held, side | {"value": "-509.55"})


def test_multiple_units_on_one_header_line_need_a_matching_column():
    held = material("byd_half", 29)
    pages = held.extra["sources"]["D1"]["pages"]
    # Label the original change column explicitly; then remove the individual labels,
    # leaving only a table-level legend with both units.
    pages["29"] = pages["29"].replace("变动幅度", "变动幅度（单位：%）").replace("（元）", "（单位：元）")
    assert compute(held, INVESTED)["unit"] == "元"
    with pytest.raises(ValueError, match="所在行或列声明单位为 元"):
        compute(held, INVESTED | {"unit": "%"})
    header = next(line for line in pages["29"].splitlines() if "报告期投资额" in line)
    pages["29"] = pages["29"].replace(header, "单位：元 单位：%")
    for unit in ("元", "%"):
        with pytest.raises(ValueError, match="同一行声明多个单位"):
            compute(held, INVESTED | {"unit": unit})


# 比亚迪半年报：第81页“除有特别说明外，均以人民币千元为单位表示”；第167页“八、研发支出”表无单位声明（运行 229 被误拒）。
RD_CAPITALIZED = operand(167, 20, "5,553,806", "千元")
WRITE_OFF_THRESHOLD = operand(81, 24, "3", "亿元")


@pytest.mark.parametrize("unit", ["亿元", "亿"])
def test_explicit_billion_amount_overrides_the_document_default(unit):
    held = material("byd_half", 81, 167)
    tools = ResearchTools(held, None)
    args = {"label": "阈值与资本化研发支出相加验证换算", "operation": "sum",
            "left": WRITE_OFF_THRESHOLD | {"unit": unit}, "right": RD_CAPITALIZED}
    row = tools.run("calculate", args)
    assert isinstance(row, dict)
    assert row["unit"] == "亿元"
    assert row["calculation"]["inputs"][0]["unit"] == "亿元"
    assert Decimal(row["exact_values"]["result"]) == Decimal("58.53806")
    with pytest.raises(ValueError, match="紧邻单位为 亿元，不能按 千元 输入"):
        tools.run("calculate", args | {"left": WRITE_OFF_THRESHOLD | {"unit": "千元"}})
    assert held.table == [row]


def test_wrapped_billion_threshold_uses_its_amount_label():
    # The 10% on the preceding line is a different number from the 10 亿 threshold.
    held = material("byd_half", 81)
    side = operand(81, 51, "10", "亿元")
    assert compute(held, side)["unit"] == "亿元"
    with pytest.raises(ValueError, match="紧邻单位为 亿元，不能按 千元 输入"):
        compute(held, side | {"unit": "千元"})


def test_billion_shares_never_use_the_currency_shorthand():
    held = material("byd_half", 81)
    pages = held.extra["sources"]["D1"]["pages"]
    # Minimal non-monetary suffix variant, keeping the same default and local prefix.
    quote = "单项核销金额占应收款项坏账准备总额的10%以上且金额大于3亿"
    pages["81"] = pages["81"].replace(quote, quote + "股")
    for unit in ("亿元", "亿", "千元"):
        with pytest.raises(ValueError, match="紧邻单位为 亿股"):
            compute(held, WRITE_OFF_THRESHOLD | {"unit": unit})
    assert compute(held, WRITE_OFF_THRESHOLD | {"unit": "亿股"})["unit"] == "亿股"


def test_document_default_unit_applies_where_no_table_declaration_reaches():
    held = material("byd_half", 81, 167)
    assert compute(held, RD_CAPITALIZED)["unit"] == "千元"
    with pytest.raises(ValueError, match="按第81页全文单位声明应为 千元，不能按 元 输入"):
        compute(held, RD_CAPITALIZED | {"unit": "元"})
    # Without the default page the table still has no unit, as in run 229.
    with pytest.raises(ValueError, match="未见单位 千元"):
        compute(material("byd_half", 167), RD_CAPITALIZED)
    # A default stated after the cited page does not reach back: page 29's table lost its column unit.
    held = material("byd_half", 29, 81)
    held.extra["sources"]["D1"]["pages"]["29"] = held.extra["sources"]["D1"]["pages"]["29"].replace("（元）", "")
    with pytest.raises(ValueError, match="未见单位 元"):
        compute(held, INVESTED)


def test_table_declaration_overrides_the_document_default():
    held = material("byd_half", 28, 29, 81)
    assert compute(held, INVESTED)["unit"] == "元"
    with pytest.raises(ValueError, match="未见单位 千元"):
        compute(held, INVESTED | {"unit": "千元"})
    held = material("orient_half", 186)
    pages = held.extra["sources"]["D1"]["pages"]
    # Default-statement variant placed above the page's own 元 table.
    pages["186"] = "除有特别说明外，均以人民币千元为单位表示。\n" + pages["186"]
    with pytest.raises(ValueError, match="页面声明单位为 元"):
        compute(held, PAYABLE | {"line": PAYABLE["line"] + 1, "unit": "千元"})


def test_read_disclosure_stores_the_default_page_and_returns_only_its_line():
    sample = DOCUMENTS["byd_half"]["pages"]
    held = material("byd_half")
    doc = Document(**DOCUMENTS["byd_half"]["document"])
    doc.pages = [sample.get(str(n), "") for n in range(1, 208)]
    doc.raw_pages = list(doc.pages)
    held.extra["catalog"] = {"D1": doc.info()}
    tools = ResearchTools(held, None)
    tools.documents["D1"] = doc
    result = tools.run("read_disclosure", {"source": "D1", "page": 167, "count": 1})
    assert list(result["pages"]) == [167]
    assert result["unit_pages"] == {81: "除有特别说明外，均以人民币千元为单位"}
    assert result["unit_hints"]["167"] == {"default": "千元", "default_page": 81}
    assert held.extra["sources"]["D1"]["pages"][81] == sample["81"]
    assert compute(held, RD_CAPITALIZED)["unit"] == "千元"
    # Once held, the default page is not attached again.
    assert "unit_pages" not in tools.run("read_disclosure", {"source": "D1", "page": 166, "count": 2})


def test_identical_lines_under_different_units_use_only_the_selected_table():
    held = material("orient_half", 186)
    held.extra["sources"]["D1"]["pages"]["186"] = (
        "单位：万元\n应付账款 777,932.67\n单位：元\n应付账款 777,932.67")
    first = operand(186, 2, "777932.67", "万元")
    second = first | {"line": 4, "unit": "元"}
    assert compute(held, first)["unit"] == "万元"
    assert compute(held, second)["unit"] == "元"
    with pytest.raises(ValueError, match="声明单位为 元"):
        compute(held, first | {"line": 4})
