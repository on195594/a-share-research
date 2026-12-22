"""Render every research prompt with captured company data."""

import asyncio
import json
from copy import deepcopy

from mcp import Client
import pytest

from a_share_research import db, model_profile, prompts, research_mcp, valuation
from a_share_research.report import ContinuationRun, DiscoveryScreenRun, DiscoveryTrigger, UserQuestionRun
from a_share_research.capital_decide import render_capital_system_prompt
from a_share_research.research_tools import method_cards
from a_share_research.workspace import Submission, evidence_files
from support.continuation import BODY
from support.reports import MATERIAL, report
from support.valuation import DATA, assumptions, material


def author_prompt(mat, *, model_calls=40, run_seconds=1800):
    return research_mcp.author_prompt(mat, model_calls=model_calls, run_seconds=run_seconds)


def review_prompt(mat, draft):
    submission = Submission(draft["summary"], json.dumps({"verdict": draft["verdict"]}, ensure_ascii=False), "0" * 64)
    return research_mcp.review_prompt(mat, submission, draft=draft, doubts=[])


def test_render_prompts_from_captured_material():
    mat = material()
    draft = BODY[39]
    mat.request = UserQuestionRun(question=draft["question"])
    mat.extra.update(
        catalog={key: item["document"] for key, item in draft["sources"].items()},
        prior=draft["prior"],
        events=[row["raw"] for row in json.loads((DATA / "periodic-announcements.json").read_text())["items"]
                if row["code"] == mat.code[:6]],
    )
    files = evidence_files(mat)
    author = author_prompt(mat)
    assert author.keys() == {"system_prompt", "prompt"} and author["system_prompt"]
    assert mat.code in files["company.md"] and mat.name in files["company.md"] and mat.code not in author["system_prompt"]
    assert draft["question"] in files["company.md"] and json.loads(files["prior.json"]) == draft["prior"]
    assert "decision.json" in author["system_prompt"] and "submit" in author["system_prompt"]
    assert "40" in author["prompt"] and "30 分钟" in author["prompt"]
    reviewed = review_prompt(mat, draft)
    assert reviewed.keys() == {"system_prompt", "prompt"} and reviewed["system_prompt"]
    assert draft["summary"] in reviewed["prompt"] and draft["summary"] not in reviewed["system_prompt"]
    assert "draft_sha256" not in reviewed["prompt"] and "material_sha256" not in reviewed["prompt"]
    # The captured catalog has a filing after the starting annual report; only the user prompt names it.
    latest = max(mat.extra["catalog"].values(), key=lambda doc: doc["period"])["period"]
    assert latest > mat.doc.period and latest in author["prompt"] and latest not in author["system_prompt"]
    assert '"prior_status"' in author["prompt"] and '"prior_status"' not in author["system_prompt"]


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
    assert mat.snapshot()["data"]["extra"]["methods_used"] == cards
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


def test_runner_gets_closed_objects_and_the_decision_pricing_contract(scan_db):
    from a_share_research.core.json_schema import strict_tool_schema

    async def declared():
        mat = material()
        session = research_mcp.ResearchSession(scan_db, db.create_run(scan_db, mat.code, status="running"), mat)
        async with Client(session._server) as client:
            context = json.loads((await client.read_resource(research_mcp.CONTEXT_URI)).contents[0].text)
            visible = {name for stage in context["stage_tools"].values() for name in (*stage["evidence"], stage["submit"])}
            return {t.name: t.input_schema for t in (await client.list_tools()).tools if t.name in visible}

    def structure(node):
        if isinstance(node, list):
            return [structure(v) for v in node]
        if not isinstance(node, dict):
            return node
        if node.get("type") == "object":
            assert node["properties"] and node["additionalProperties"] is False
        return {k: structure(v) for k, v in node.items() if k != "description"}

    tools = asyncio.run(declared())
    assert {"submit", "review_submit", "valuation", "calculate"} <= tools.keys()
    price = structure(tools)["valuation"]["properties"]["valuation"]
    options = strict_tool_schema(research_mcp.Decision)["properties"]["valuation"]["anyOf"]
    assert price in options
    assert price["required"] == ["basis", "years", "scenarios", "payout_pct"]
    assert tuple(price["properties"]["scenarios"]["properties"]) == valuation.SCENARIOS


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
    criteria = tmp_path / "prompts/research/classify_issue_category.criteria.json"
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


def test_tool_wording_is_not_part_of_validation_models(tmp_path):
    from a_share_research import capital_decide
    from a_share_research.core.json_schema import strict_tool_schema
    from a_share_research.research_tools import EVIDENCE_TOOLS
    from a_share_research.tools.registry import visible_tools

    # Pydantic also exports class docstrings, including those on nested models.
    models = {research_mcp.SubmitInput, research_mcp.ReviewInput, capital_decide.ProposalInput,
              *EVIDENCE_TOOLS.values(), *(tool.arguments for tool in visible_tools())}
    for model in models:
        assert '"description":' not in json.dumps(model.model_json_schema()), model

    review = research_mcp.REVIEW_SCHEMA["properties"]
    assert review["critique"]["description"] and review["issues"]["items"]["properties"]["text"]["description"]
    asset = tmp_path / "review.json"
    asset.write_text(json.dumps({"issue.text": "修订版", "review.critique": "短评"}))
    wording = prompts.tool_wording(str(asset), {
        "issue": (research_mcp.ReviewIssue, ("text",)), "review": (research_mcp.ReviewInput, ("critique",)),
    })
    revised = strict_tool_schema(research_mcp.ReviewInput, schema_generator=prompts.schema_for(*wording.values()))
    props = revised["properties"]
    assert props["issues"]["items"]["properties"]["text"].pop("description") == "修订版"
    assert props["critique"].pop("description") == "短评"
    assert revised == strict_tool_schema(research_mcp.ReviewInput)


def test_external_descriptions_preserve_order_and_nested_references(tmp_path, monkeypatch):
    from a_share_research.tools import registry

    def without_descriptions(node):
        node.pop("description", None)
        return node

    for tool in registry.visible_tools():
        schema = tool.describe()["input_schema"]
        bare = json.loads(json.dumps(schema), object_hook=without_descriptions)
        assert json.dumps(bare) == json.dumps(tool.arguments.model_json_schema()), tool.name

    submit = registry.TOOLS["account_submit"]
    original = submit.describe()
    schema = original["input_schema"]
    event = schema["$defs"]["Event"]
    assert schema["$defs"]["Batch"]["properties"]["events"]["items"] == {"$ref": "#/$defs/Event"}
    assert event["description"] and event["properties"]["tax"]["description"] and "{{" not in json.dumps(event)
    cycle = registry.TOOLS["account_cycle_analysis_initialize"].describe()["input_schema"]
    assert cycle["$defs"]["CycleBaselineInitRequest"]["description"]

    asset = tmp_path / "event.json"
    asset.write_text(json.dumps({"event.tax": "仅税额", "event": "新说明"}))
    changed = prompts.tool_wording(str(asset), {"event": (registry.ledger.Event, (None, "tax"))})
    with monkeypatch.context() as swap:
        swap.setitem(registry._ARGUMENT_WORDING, "event", changed["event"])
        expected = deepcopy(original)
        updated = expected["input_schema"]["$defs"]["Event"]
        updated["description"] = "新说明"
        updated["properties"]["tax"]["description"] = "仅税额"
        assert json.dumps(submit.describe()) == json.dumps(expected)
    assert submit.describe() == original


def test_calculation_guidance_reaches_each_operand_without_changing_the_contract():
    from a_share_research.core.json_schema import strict_tool_schema
    from a_share_research.research_tools import EVIDENCE_TOOLS

    schema = deepcopy(research_mcp.TOOL_SCHEMAS["calculate"])
    props = schema["properties"]
    for field in ("operation", "label", "holding_years", "left", "right", "more"):
        assert props[field].pop("description")
    for operand in (props["left"], props["right"], props["more"]["items"]):
        for field in operand["properties"].values():
            assert field.pop("description")
    assert json.dumps(schema) == json.dumps(strict_tool_schema(EVIDENCE_TOOLS["calculate"]))


def test_reused_tool_arguments_keep_their_own_descriptions(tmp_path):
    from a_share_research.research_tools import EVIDENCE_TOOLS

    names = ("industry_trend", "peers")
    assert EVIDENCE_TOOLS[names[0]] is EVIDENCE_TOOLS[names[1]]
    asset = tmp_path / "levels.json"
    asset.write_text(json.dumps({"peers.level": "同业", "industry_trend.level": "行业"}))
    wording = prompts.tool_wording(str(asset), {name: (EVIDENCE_TOOLS[name], ("level",)) for name in names})
    for name, default, replacement in zip(names, ("l2", "l3"), ("行业", "同业"), strict=True):
        level = research_mcp.TOOL_SCHEMAS[name]["properties"]["level"]
        assert f"默认 {default}" in level["description"]
        revised = EVIDENCE_TOOLS[name].model_json_schema(schema_generator=prompts.schema_for(wording[name]))
        assert revised["properties"]["level"]["description"] == replacement
        assert "description" not in EVIDENCE_TOOLS[name].model_json_schema()["properties"]["level"]
    with pytest.raises(ValueError):
        prompts.schema_for(*wording.values())


def test_plain_field_descriptions_are_literal_even_beside_templates(tmp_path):
    asset = tmp_path / "fields.json"
    literal = "保留 {{ unknown }} 与 {% if plain %}"
    asset.write_text(json.dumps({"review.critique": "{{ limit }} 字", "review.agree": literal}))
    wording = prompts.tool_wording(str(asset), {
        "review": (research_mcp.ReviewInput, ("agree", "critique")),
    }, templates={"review.critique": {"limit": 20}})
    schema = research_mcp.ReviewInput.model_json_schema(schema_generator=prompts.schema_for(wording["review"]))
    assert schema["properties"]["agree"]["description"] == literal
    assert schema["properties"]["critique"]["description"] == "20 字"


def test_report_headings_follow_the_parser_contract(monkeypatch):
    from a_share_research import memo
    from support import memos

    mat = deepcopy(MATERIAL)
    monkeypatch.setitem(memo.HEADINGS, "checkpoints", "跟踪项")
    assert "## 跟踪项" in author_prompt(mat)["system_prompt"]
    changed = memos.TEXT.replace("## 检查点", "## 跟踪项")
    assert not memo.parse(changed, memos.decision(mat), mat).problems
    assert memo.parse(memos.TEXT, memos.decision(mat), mat).problems


def test_author_explains_only_the_programs_choices(monkeypatch):
    from typing import Literal
    from a_share_research import report as reports, stance

    mat = material()
    mat.extra["events"] = [row["raw"] for row in json.loads((DATA / "periodic-announcements.json").read_text())["items"]
                           if row["code"] == mat.code[:6]]
    original = author_prompt(mat)["prompt"]
    assert "归母净利润 net_profit" in original and "扣非归母净利润 core_profit" in original
    with monkeypatch.context() as swap:
        swap.setattr(valuation, "PROFIT_BASES", ("core_profit", "revenue"))
        swap.setattr(reports, "VERDICTS", ("甲档", "乙档", "丙档"))
        swap.setattr(stance, "ACTIONS", ("建仓", "候价", "放弃"))
        swap.setattr(reports, "Disposition", Literal["used", "minor", "missing"])
        revised = author_prompt(mat)["prompt"]
        assert "营业总收入 revenue" in revised and "扣非归母净利润 core_profit" in revised
        assert all(word not in revised for word in ("net_profit", "需要谨慎", "等价格", "included", "immaterial", "unable"))
        assert all(revised.count(word) >= 2 for word in ("乙档", "候价", "used"))
    assert author_prompt(mat)["prompt"] == original


def test_classifier_text_cannot_redefine_options(tmp_path, monkeypatch):
    keys = research_mcp.ISSUE_CATEGORIES
    asset = tmp_path / "issues.json"
    original = research_mcp.ISSUE_CRITERIA
    revised = dict(reversed(original.items())) | {"fact": "核对已披露事实"}
    asset.write_text(json.dumps(revised), encoding="utf-8")
    with monkeypatch.context() as isolated:
        isolated.setattr(research_mcp, "ISSUE_CRITERIA", prompts.load_texts(str(asset), *keys))
        request, = research_mcp._issue_questions([{"text": "期间有误", "evidence": ""}], "报告")
        criteria = request["context"]["questions"]["i0_category"]["criteria"]
        assert tuple(criteria) == keys and criteria == revised
    assert research_mcp.ISSUE_CRITERIA == original
    for bad in (revised | {"extra": "越界"}, {"fact": "缺项"}, revised | {"gap": " "}, revised | {"gap": 1}):
        asset.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError):
            prompts.load_texts(str(asset), *keys)
    asset.write_text('{"fact":"甲","fact":"乙"}', encoding="utf-8")
    with pytest.raises(ValueError):
        prompts.load_texts(str(asset), "fact")


def test_material_block_boundaries():
    mat = material()
    mat.table = []
    files = evidence_files(mat)
    assert files["company.md"].startswith(f"# {mat.name}（{mat.code}）")
    assert "本次问题" not in files["company.md"] and not any(f.startswith("tables/") for f in files)
    mat.table = BODY[37]["table"]
    mat.request = UserQuestionRun(question=BODY[39]["question"])
    mat.extra.update(prior=BODY[39]["prior"],
                     prior_source_urls=["https://example.com/secret-prior-url.pdf"])
    files = evidence_files(mat)
    missing = next(r for r in mat.table if not r["values"])
    assert f"[{missing['id']}] {missing['label']}（{missing['unit']}）：缺失\n" in files["tables/company.md"]
    assert "secret-prior-url.pdf" not in "".join(files.values())
    assert "[C." not in files["tables/company.md"]
    assert json.loads(files["prior.json"]) == BODY[39]["prior"] and BODY[39]["question"] in files["company.md"]
    assert [json.loads(line) for line in files["tables/calculations.jsonl"].splitlines()] == [
        r for r in mat.table if r["id"].startswith("C.")] != []
    unanchored = author_prompt(mat)["prompt"]
    assert "valuation_anchor" not in unanchored and "样本" not in unanchored

    anchored_mat = deepcopy(mat)
    anchored_mat.extra["prior"] = {
        **BODY[39]["prior"],
        "valuation_anchor": {"same_period_no_events": True},
    }
    anchored_mat.request = ContinuationRun()
    anchored_pure = author_prompt(anchored_mat)["prompt"]
    assert "valuation_anchor" in anchored_pure
    assert "样本" not in anchored_pure

    # A custom question uses the persisted run intent.
    anchored_mat.request = UserQuestionRun()
    anchored_custom = author_prompt(anchored_mat)["prompt"]
    assert "valuation_anchor" in anchored_custom and anchored_custom != anchored_pure
    assert "样本" not in anchored_custom


def test_review_prompt_shows_recorded_announcement_searches_only():
    mat = material()
    draft = BODY[39]
    mat.request = UserQuestionRun(question=draft["question"])
    mat.extra.update(catalog={key: item["document"] for key, item in draft["sources"].items()}, gaps=[])
    baseline = review_prompt(mat, draft)
    author = author_prompt(mat)

    # An empty directory record is not proof of a search.
    for extra in ({}, {"announcement_searches": []}):
        case = deepcopy(mat)
        case.extra.update(extra)
        assert review_prompt(case, draft) == baseline

    # Captured 603606 directory searches, plus one explicitly truncated variant.
    searches = deepcopy(draft["announcement_searches"])
    truncated = searches[1] | {"query": "更正", "truncated": True, "scanned": 150}  # Marked minimal variant.
    mat.extra["announcement_searches"] = [*searches, truncated]
    prompts = review_prompt(mat, draft)
    prompt = prompts["prompt"]
    assert prompts["system_prompt"] == baseline["system_prompt"]
    for search in mat.extra["announcement_searches"]:
        assert any(all(str(search[key]) in line for key in ("code", "since", "until", "query", "scanned"))
                   for line in prompt.splitlines())
    assert mat.extra["announcement_searches"] == [*searches, truncated]  # Rendering does not mutate material.
    untruncated = deepcopy(mat)
    untruncated.extra["announcement_searches"][-1]["truncated"] = False
    assert review_prompt(untruncated, draft)["prompt"] != prompt

    # Author stage keeps its inputs; the record only enters review.
    assert author_prompt(mat) == author


def test_review_renders_the_programs_valuation_only_for_priced_drafts():
    mat = material()
    draft = BODY[39] | {"valuation": assumptions()}
    summary = valuation.program_summary(draft["valuation"], mat.table, mat.market_date)
    def payloads(draft):
        return [json.loads(line) for line in review_prompt(mat, draft)["prompt"].splitlines() if line.startswith("{")]

    assert summary in payloads(draft)
    assert summary not in payloads(draft | {"valuation": None})


def test_discovery_instructions_can_be_removed_without_changing_evidence_or_acceptance(monkeypatch):
    from jinja2 import ChoiceLoader, DictLoader
    from a_share_research import checking, memo
    from support import memos

    mat = deepcopy(MATERIAL)
    trigger = DiscoveryTrigger(source="forecast", announced="2026-01-23", period="2025-12-31", yoy=1.0,
                               acceleration=1.0, dynamic_pe=8.3, windfall={"min_growth": .5, "max_pe": 15})
    mat.request = DiscoveryScreenRun(trigger=trigger)
    files = evidence_files(mat)
    original = author_prompt(mat)["prompt"]
    assert all(s in original for s in ("2026-01-23", "2025-12-31", "50%", "15"))
    task = original.removesuffix(author_prompt(MATERIAL)["prompt"])
    assert "？" not in task and "持续" in task
    assert not mat.question and files == evidence_files(MATERIAL)
    for text in ("是否高于600亿元？", ""):
        loader = ChoiceLoader([DictLoader({"research/discovery_question.j2": text}), prompts._ENV.loader])
        with monkeypatch.context() as swap:
            swap.setattr(prompts, "_ENV", prompts._ENV.overlay(loader=loader))
            changed = author_prompt(mat)["prompt"]
            assert changed != original and (not text or text in changed)
            assert evidence_files(mat) == files
            parsed = memo.parse(memos.TEXT, memos.decision(mat), mat)
            assert not parsed.problems and "answer" not in parsed.draft
            assert not checking.check(parsed.draft, mat)
            for claim in ("经营现金流高于600亿元。", "扣非增速≥50%。", "PE <15。"):
                bad = report(risks=[{"text": claim, "cites": [{"ref": "T.op_cash"}]}])
                assert [p["where"] for p in checking.check(bad, mat)] == ["risks[0]"]
    assert author_prompt(mat)["prompt"] == original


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

    def run_submission_and_asymmetric_classifiers():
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

        # Issue classification failure treats all review issues as blocking (never ships unverified).
        issue_req = session._review({"agree": False, "critique": "核对口径",
                                     "issues": [{"text": "现金流期间有误", "evidence": "[T.op_cash]"}]})
        assert issue_req["status"] == "classify"
        blocked = session._classify_result({"results": [failed for _ in issue_req["requests"]]})
        assert blocked["status"] == "rejected" and blocked["stage"] == "review"

        # Valid revision + normal classification + clean review approves that exact draft digest.
        memos.reviewed(session)
        _, problems, reviewed = session.finish()
        assert reviewed and not problems
        return ctx["system_prompt"], support_req["requests"], issue_req["requests"]

    original, support, issue = run_submission_and_asymmetric_classifiers()
    assert author_prompt(cable)["system_prompt"] == original
    frozen = consumers()
    # Exercise a removable author-only edit without making its wording a permanent test requirement.
    loader = ChoiceLoader([DictLoader({"research/author_system.j2": "隔离演练：直接写判断。"}), prompts._ENV.loader])
    with monkeypatch.context() as isolated:
        isolated.setattr(prompts, "_ENV", prompts._ENV.overlay(loader=loader))
        changed, new_support, new_issue = run_submission_and_asymmetric_classifiers()
        assert changed == author_prompt(cable)["system_prompt"] != original
        assert (new_support, new_issue) == (support, issue)
        assert consumers() == frozen
    assert author_prompt(cable)["system_prompt"] == original
    assert consumers() == frozen
