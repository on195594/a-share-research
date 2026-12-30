"""Render every research prompt with captured company data."""

import asyncio
import json
from copy import deepcopy

from mcp import Client
import pytest

from a_share_research import db, model_profile, prompts, research_mcp, valuation
from a_share_research.report import UserQuestionRun
from a_share_research.capital_decide import render_capital_system_prompt
from a_share_research.research_tools import method_cards
from a_share_research.workspace import Submission, evidence_files
from support.continuation import BODY
from support.reports import MATERIAL, report
from support.valuation import DATA, material


def author_prompt(mat, *, model_calls=40, run_seconds=1800):
    return research_mcp.author_prompt(mat, model_calls=model_calls, run_seconds=run_seconds)


def review_prompt(mat, draft):
    submission = Submission(draft["summary"], json.dumps({"verdict": draft["verdict"]}, ensure_ascii=False), "0" * 64)
    return research_mcp.review_prompt(mat, submission, draft=draft, doubts=[])


def test_decision_meanings_do_not_depend_on_choice_order(monkeypatch):
    from typing import Literal, get_args

    from a_share_research import report as reports, stance

    case = material()
    case.extra["events"] = [{"id": "D1"}]
    original = author_prompt(case)["prompt"]
    expected = original
    for module, key in ((reports, "VERDICTS"), (stance, "ACTIONS"), (reports, "Disposition")):
        choices = get_args(reports.Disposition) if key == "Disposition" else getattr(module, key)
        reordered = choices[::-1]
        expected = expected.replace(" | ".join(choices), " | ".join(reordered))
        monkeypatch.setattr(module, key, Literal[*reordered] if key == "Disposition" else reordered)
    monkeypatch.setattr(valuation, "SCENARIOS", valuation.SCENARIOS[::-1])
    # Only the lists may follow the new order, never the meanings or the example's scenario keys.
    assert author_prompt(case)["prompt"] == expected != original

    monkeypatch.setattr(stance, "ACTIONS", tuple(a for a in stance.ACTIONS if a != "等证据"))
    with pytest.raises(ValueError, match="actions.json"):
        author_prompt(case)


@pytest.mark.parametrize("key", ["actions", "verdicts", "dispositions"])
def test_new_choice_requires_an_explanation(monkeypatch, key):
    from typing import Literal, get_args
    from a_share_research import report as reports, stance

    extra = "新增未解释选项"
    if key == "actions":
        monkeypatch.setattr(stance, "ACTIONS", (*stance.ACTIONS, extra))
    elif key == "verdicts":
        monkeypatch.setattr(reports, "VERDICTS", (*reports.VERDICTS, extra))
    else:
        monkeypatch.setattr(reports, "Disposition", Literal[*get_args(reports.Disposition), extra])
    with pytest.raises(ValueError, match=key + ".json"):
        author_prompt(material())


@pytest.mark.parametrize("renewal,events", [(False, False), (True, False), (False, True), (True, True)])
def test_decision_examples_match_the_submission_fields(renewal, events):
    """The compact examples include alternatives in prose, not a second machine-readable schema."""
    import re

    from support import memos
    from support.valuation import assumptions

    mat = material()
    if renewal:
        mat.extra["prior"] = {"risks": BODY[39]["risks"]}
    if events:
        mat.extra["events"] = [{"id": "D1"}]
    unpriced = memos.decision(mat)
    if events:
        unpriced["sources"] = [{"id": "D1", "disposition": "unable"}]
    priced = {k: v for k, v in assumptions().items() if k != "rationale"}
    pending = unpriced | {"valuation": priced, "stance": {"action": "等证据"}, "gaps": ["待核回款"]}

    for example in (unpriced, pending):
        parsed = research_mcp.Decision.model_validate_json(json.dumps(example))
        assert parsed.model_dump(exclude_unset=True) == example

    # Decode only the three example objects, substituting bare placeholder values, never field names.
    def example(text):
        text = re.sub(r'(?<=[\[:])\s*(?:[\u4e00-\u9fff]+|\d+(?:\s*\|\s*\d+)+)(?=\s*[,}\]])', '0', text)
        return json.JSONDecoder().raw_decode(text.lstrip().replace("{…}", "{}"))[0]

    def shape(value):
        if isinstance(value, dict):
            return {name: shape(item) for name, item in value.items()}
        if isinstance(value, list):
            return [shape(value[0])]
        return None

    text = author_prompt(mat)["prompt"]
    main = example(text.split("# decision.json", 1)[1])
    scenarios = main["valuation"]["scenarios"]
    # The two abbreviated scenarios have the same shape as the fully spelled-out one.
    for name in scenarios:
        if scenarios[name] == {}:
            scenarios[name] = scenarios["保守"]
    assert shape(main) == shape(pending)

    unpriced_example = example('{"not_priced"' + text.split('"not_priced"', 1)[1])
    trigger = example(text.split('"add_trigger":', 1)[1])
    assert shape(unpriced_example) == shape(unpriced["valuation"])
    assert shape(trigger) == shape(unpriced["stance"]["add_trigger"])
    assert all(name in text.split("\n}\n", 1)[1] for name in valuation.SCENARIOS)


def test_research_tool_defaults_match_what_the_author_is_told(monkeypatch):
    from a_share_research import conditions, sources
    from a_share_research.research_tools import ResearchTools

    seen = {}

    def macro(series, count):
        seen["count"] = count
        return []

    def announcements(code, query, days):
        seen["days"] = days
        return [], {"truncated": False}

    monkeypatch.setattr(conditions, "macro", macro)
    monkeypatch.setattr(sources, "announcements", announcements)
    case = material()
    case.extra["catalog"] = {}
    tools = ResearchTools(case, None)
    tools.run("macro", {"series": "pmi"})
    tools.run("announcements", {"code": case.code[:6]})
    assert str(seen["count"]) in research_mcp._DESCRIPTIONS["macro"]
    assert str(seen["days"]) in research_mcp._DESCRIPTIONS["announcements"]
    tools.run("macro", {"series": "pmi", "count": 7})
    tools.run("announcements", {"code": case.code[:6], "days": 21})
    assert seen == {"count": 7, "days": 21}


def test_research_system_prompts_are_invariant_to_run_inputs():
    mat = material()
    draft = BODY[39]
    mat.extra["catalog"] = {key: item["document"] for key, item in draft["sources"].items()}
    events = [row["raw"] for row in json.loads((DATA / "periodic-announcements.json").read_text())["items"]
              if row["code"] == mat.code[:6]]
    cards = method_cards(DATA / "method-cards")

    def stages(case, *, model_calls=40, run_seconds=1800):
        return (author_prompt(case, model_calls=model_calls, run_seconds=run_seconds),
                review_prompt(case, draft))

    baseline = stages(mat)
    for field, value in (("request", UserQuestionRun(question=draft["question"])), ("prior", draft["prior"]),
                         ("events", events), ("method_catalog", cards)):
        case = deepcopy(mat)
        assert value
        if field == "request":
            case.request = value
        else:
            case.extra[field] = value
        rendered = stages(case)
        assert [p["system_prompt"] for p in rendered] == [p["system_prompt"] for p in baseline], field
        assert rendered[0]["prompt"] != baseline[0]["prompt"], field
        if field == "method_catalog":
            assert cards[0]["title"] in rendered[0]["prompt"]
            assert cards[0]["title"] not in rendered[1]["prompt"]

    # Budget overrides alter only the user prompt, never the cacheable system prompt.
    smaller_budget = stages(mat, model_calls=17, run_seconds=913)
    assert smaller_budget[0]["system_prompt"] == baseline[0]["system_prompt"]
    for value in ("17", "913 秒"):
        assert smaller_budget[0]["prompt"].count(value) > baseline[0]["prompt"].count(value)

    # Use the same captured table with the latest year removed to exercise the dynamic valuation years.
    earlier = deepcopy(mat)
    latest_year = str(valuation.years(mat.table)[0] - 1)
    for row in earlier.table:
        row["values"] = {period: value for period, value in row["values"].items() if period[:4] < latest_year}
    assert valuation.years(earlier.table) != valuation.years(mat.table)
    assert [p["system_prompt"] for p in stages(earlier)] == [p["system_prompt"] for p in baseline]
    assert stages(earlier)[0]["prompt"] != baseline[0]["prompt"]

    mat.extra["methods_used"] = cards
    assert "methods_used" not in "".join(evidence_files(mat).values()) and stages(mat) == baseline


def test_two_stage_prefix_bytes_match_across_companies(scan_db):
    async def start(mat):
        run_id = db.create_run(scan_db, mat.code, status="running")
        session = research_mcp.ResearchSession(scan_db, run_id, mat)
        async with Client(session._server) as client:
            resource = await client.read_resource(research_mcp.CONTEXT_URI)
            context = json.loads(resource.contents[0].text)
            catalog = (await client.list_tools()).tools
        return context, catalog

    async def prefixes(mat, draft):
        context, catalog = await start(mat)
        stages = {"author": context, "review": review_prompt(mat, draft)}
        assert stages.keys() == context["stage_tools"].keys()
        result = {}
        for name, rendered in stages.items():
            assert mat.code not in rendered["system_prompt"] and mat.name not in rendered["system_prompt"]
            spec = context["stage_tools"][name]
            names = {spec["submit"], *spec["evidence"]}
            declared = [t for t in catalog if t.name in names]
            assert {t.name for t in declared} == names
            assert all(t.description and t.description.strip() for t in declared)
            tools = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in declared]
            # Preserve declaration, property and array order as seen by the runner.
            result[name] = json.dumps([rendered["system_prompt"], spec, tools],
                                      ensure_ascii=False, separators=(",", ":")).encode()
        return result

    cable, moutai = material(), deepcopy(MATERIAL)
    assert cable.code != moutai.code and cable.name != moutai.name and cable.table != moutai.table
    assert asyncio.run(prefixes(cable, BODY[39])) == asyncio.run(prefixes(moutai, report()))


def test_wording_version_follows_every_shipped_file(tmp_path, monkeypatch):
    import shutil

    shutil.copytree(prompts._ROOT, tmp_path / "prompts")
    monkeypatch.setattr(prompts, "_ROOT", tmp_path / "prompts")
    shipped, instructions = prompts.wording_version("research"), prompts.wording_version("research", tools=False)
    others = prompts.wording_version("capital")
    descriptions = tmp_path / "prompts/research/tools/descriptions.json"
    descriptions.write_text(descriptions.read_text() + "\n")
    assert prompts.wording_version("research") != shipped
    assert prompts.wording_version("research", tools=False) == instructions
    criteria = tmp_path / "prompts/research/classify_support_claim.criteria.json"
    criteria.rename(criteria.with_name("renamed.json"))
    assert prompts.wording_version("research", tools=False) != instructions
    assert prompts.wording_version("capital") == others
    with pytest.raises(ValueError):
        prompts.wording_version("missing")


def test_research_identity_separates_instructions_from_tools(monkeypatch):
    recorded = research_mcp.wording_identity()
    with monkeypatch.context() as swap:
        swap.setitem(research_mcp._DESCRIPTIONS, "peers", "改后的工具说明")
        changed = research_mcp.wording_identity()
    assert changed["tools_sha256"] != recorded["tools_sha256"]
    assert changed["instruction_sha256"] == recorded["instruction_sha256"]
    # The worker's audit tools are never shown to a model.
    with monkeypatch.context() as swap:
        swap.setitem(research_mcp._DESCRIPTIONS, "classify_result", "改后的宿主说明")
        assert research_mcp.wording_identity() == recorded


def test_author_only_edit_keeps_facts_review_and_classification_isolated(scan_db, monkeypatch):
    from jinja2 import ChoiceLoader, DictLoader
    from a_share_research import announcement_labels, capital_decide, material as mat_mod
    from support import memos

    active = model_profile.load_active()
    cable, moutai = material(), deepcopy(MATERIAL)
    for case in (cable, moutai):
        case.extra["catalog"] = {"D0": case.doc.info()}

    def consumers():
        obs = [{"source": "express", "period": "2025-12-31", "announced": "2026-01-23", "type": None,
                "identity": "id-1", "values": {"T.revenue": {"low": 10.5, "high": 10.5}}}]
        estimates, err = mat_mod.estimate_rows(
            obs, code="603606", period="2025-12-31", announced="2026-01-23",
            revenue_basis=(True, "2025-12-31"), retrieved_at="2026-01-24T00:00:00+08:00",
            expected_source="express",
        )
        assert err is None and estimates
        labels = announcement_labels.LabelSession(
            1, ["关于计提资产减值准备的公告"], active, [].append,
        )._context()
        return (estimates, evidence_files(cable), author_prompt(cable)["prompt"], author_prompt(moutai)["prompt"],
                review_prompt(cable, BODY[39]),
                render_capital_system_prompt(), capital_decide.proposal_schema(["600519"]),
                labels["system_prompt"], labels["prompt"])

    def run_submission_and_support_classifier():
        case = deepcopy(moutai)
        run_id = db.create_run(scan_db, case.code, status="running")
        db.save_material(scan_db, run_id, case.snapshot())
        session = research_mcp.ResearchSession(scan_db, run_id, case)
        ctx = session._context()

        # Mechanical gate still rejects unsupported figures before reaching review.
        memos.write(session, memos.TEXT.replace("现金流波动", "现金流 9120.54 亿元"))
        bad = session._submit({})
        assert bad["status"] == "rejected" and bad["stage"] == "check"

        # Valid memo reaches support classification; support failure routes all claims as doubts to review.
        memos.write(session, memos.TEXT)
        support_req = session._submit({})
        assert support_req["status"] == "classify"
        failed = {"answers": None, "stop_reason": "error", "error": "down", "usage": None, "seconds": 0.1, "identity": {}}
        to_review = session._classify_result({"results": [failed for _ in support_req["requests"]]})
        assert to_review["status"] == "review" and session.doubts

        blocked = session._review({"agree": False, "critique": "核对口径",
                                   "issues": [{"text": "现金流期间有误", "evidence": "[T.op_cash]"}]})
        assert blocked["status"] == "rejected" and blocked["stage"] == "review"

        # Valid revision + normal classification + clean review approves that exact draft digest.
        memos.reviewed(session)
        _, problems, reviewed = session.finish()
        assert reviewed and not problems
        return ctx["system_prompt"], support_req["requests"]

    original, support = run_submission_and_support_classifier()
    assert author_prompt(cable)["system_prompt"] == original
    frozen = consumers()
    # Exercise a removable author-only edit without making its wording a permanent test requirement.
    loader = ChoiceLoader([DictLoader({"research/author_system.j2": "隔离演练：直接写判断。"}), prompts._ENV.loader])
    with monkeypatch.context() as isolated:
        isolated.setattr(prompts, "_ENV", prompts._ENV.overlay(loader=loader))
        changed, new_support = run_submission_and_support_classifier()
        assert changed == author_prompt(cable)["system_prompt"] != original
        assert new_support == support
        assert consumers() == frozen
    assert author_prompt(cable)["system_prompt"] == original
    assert consumers() == frozen
