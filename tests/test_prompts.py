"""Render every research prompt with captured company data."""

import asyncio
import json
from copy import deepcopy

from mcp import Client

from a_share_research import db, drafts, model_profile, research, research_mcp, valuation
from a_share_research.prompts import output_schema, render_capital_system_prompt
from a_share_research.research_tools import method_cards
from a_share_research.reviewing import ReviewLedger
from support.continuation import BODY
from support.reports import MATERIAL, report
from support.valuation import DATA, assumptions, material


# The session computes these inputs once per receipt and passes them to every stage prompt.
def explore_prompt(mat):
    return research_mcp.explore_prompt(mat, material_block=mat.prompt_block())


def compose_prompt(mat):
    return research_mcp.compose_prompt(mat, material_block=mat.prompt_block())


def review_prompt(mat, draft, binding):
    return research_mcp.review_prompt(mat, draft, binding, material_block=mat.prompt_block(include_methods=False),
                                      valuation=drafts.program_valuation(draft, mat))


def repair_prompt(mat, draft, problems, *, acquire):
    return research_mcp.repair_prompt(draft, problems, acquire=acquire, material_block=mat.prompt_block(),
                                      valuation=drafts.program_valuation(draft, mat))


def test_render_prompts_from_captured_material():
    mat = material()
    draft = BODY[39]
    mat.extra.update(
        catalog={key: item["document"] for key, item in draft["sources"].items()},
        question=draft["question"], prior=draft["prior"],
        events=[row["raw"] for row in json.loads((DATA / "periodic-announcements.json").read_text())["items"]
                if row["code"] == mat.code[:6]],
    )
    binding = ReviewLedger().request(draft, mat.snapshot()["sha256"])
    problems = json.loads((DATA / "603606-review.json").read_text())["problems"]
    block = mat.prompt_block()
    review_block = mat.prompt_block(include_methods=False)
    explore = explore_prompt(mat)
    compose = compose_prompt(mat)
    for stage in (explore, compose):
        # Stage instructions stay in the cacheable system prompt; this run's material only enters the user prompt.
        assert stage.keys() == {"system_prompt", "prompt"} and stage["system_prompt"]
        assert stage["prompt"].endswith(block) and block not in stage["system_prompt"]
    reviewed = review_prompt(mat, draft, binding)
    assert reviewed.keys() == {"system_prompt", "prompt"} and reviewed["system_prompt"]
    assert reviewed["prompt"].startswith(f"# 资料\n{review_block}\n\n# 当前复核绑定") and review_block not in reviewed["system_prompt"]
    repaired = repair_prompt(mat, draft, problems, acquire=True)
    assert repaired.keys() == {"system_prompt", "prompt", "continuation_prompt"} and repaired["system_prompt"]
    assert repaired["prompt"].startswith(f"# 资料\n{block}\n\n# 补证与引用") and block not in repaired["system_prompt"]
    assert block not in repaired["continuation_prompt"] and "# 问题\n" in repaired["continuation_prompt"]
    # The captured catalog has a filing after the starting annual report; only the user prompt names it.
    assert explore["prompt"].startswith("起始年报之后已有更新定期报告 ") and "起始年报之后" not in explore["system_prompt"]
    for stage in (explore, compose):
        assert output_schema(mat) in stage["prompt"] and output_schema(mat) not in stage["system_prompt"]


def test_research_system_prompts_are_invariant_to_run_inputs():
    mat = material()
    draft = BODY[39]
    mat.extra["catalog"] = {key: item["document"] for key, item in draft["sources"].items()}
    feedback = json.loads((DATA / "research-methods.json").read_text())["reports"][1]["request"]["feedback"]
    events = [row["raw"] for row in json.loads((DATA / "periodic-announcements.json").read_text())["items"]
              if row["code"] == mat.code[:6]]
    cards = method_cards(DATA / "method-cards")
    problems = json.loads((DATA / "603606-review.json").read_text())["problems"]

    def stages(case):
        binding = ReviewLedger().request(draft, case.snapshot()["sha256"])
        return (explore_prompt(case), compose_prompt(case), review_prompt(case, draft, binding),
                repair_prompt(case, draft, problems, acquire=True))

    baseline = stages(mat)
    for field, value in (("question", draft["question"]), ("feedback", feedback), ("prior", draft["prior"]),
                         ("events", events), ("method_catalog", cards)):
        case = deepcopy(mat)
        assert value
        case.extra[field] = value
        rendered = stages(case)
        assert [p["system_prompt"] for p in rendered] == [p["system_prompt"] for p in baseline], field
        assert rendered[0]["prompt"] != baseline[0]["prompt"], field
        if field == "method_catalog":
            assert rendered[0]["prompt"].startswith(f"本次可检索的分析方法卡：{cards[0]['title']}。\n")
        else:
            assert output_schema(case) != output_schema(mat), field

    # Use the same captured table with the latest year removed to exercise the dynamic valuation years.
    earlier = deepcopy(mat)
    latest_year = str(valuation.years(mat.table)[0] - 1)
    for row in earlier.table:
        row["values"] = {period: value for period, value in row["values"].items() if period[:4] < latest_year}
    assert valuation.years(earlier.table) != valuation.years(mat.table)
    assert [p["system_prompt"] for p in stages(earlier)] == [p["system_prompt"] for p in baseline]
    assert output_schema(earlier) != output_schema(mat)

    replay = repair_prompt(mat, draft, problems, acquire=False)
    assert replay["system_prompt"] == baseline[3]["system_prompt"]
    assert replay["prompt"].startswith(f"# 资料\n{mat.prompt_block()}\n\n# 问题\n")
    assert baseline[3]["prompt"].startswith(f"# 资料\n{mat.prompt_block()}\n\n# 补证与引用\n")
    assert baseline[3]["prompt"].split("\n\n# 问题", 1)[1] == replay["prompt"].split("\n\n# 问题", 1)[1]
    assert replay["continuation_prompt"].split("\n\n# 问题", 1)[1] == replay["prompt"].split("\n\n# 问题", 1)[1]
    assert mat.prompt_block() not in replay["continuation_prompt"]

    mat.extra["methods_used"] = cards
    assert '"methods_used": [' in mat.prompt_block() and '"methods_used"' not in mat.prompt_block(include_methods=False)


def test_four_stage_prefix_bytes_match_across_companies(scan_db):
    problems = json.loads((DATA / "603606-review.json").read_text())["problems"]

    async def start(mat, *, replay=False):
        run_id = db.create_run(scan_db, mat.code, status="running")
        session = research_mcp.ResearchSession(scan_db, run_id, mat, ReviewLedger(),
                                               replay_sha256=mat.snapshot()["sha256"] if replay else None)
        async with Client(session._server) as client:
            resource = await client.read_resource(research_mcp.CONTEXT_URI)
            context = json.loads(resource.contents[0].text)
            catalog = (await client.list_tools()).tools
        return context, catalog

    async def prefixes(mat, draft):
        live, live_catalog = await start(mat)
        replay, replay_catalog = await start(mat, replay=True)
        binding = ReviewLedger().request(draft, mat.snapshot()["sha256"])
        stages = {"explore": live, "compose": replay, "review": review_prompt(mat, draft, binding),
                  "repair": repair_prompt(mat, draft, problems, acquire=True)}
        assert stages.keys() == live["stage_tools"].keys() == replay["stage_tools"].keys()
        result = {}
        for name, rendered in stages.items():
            context, catalog = (replay, replay_catalog) if name == "compose" else (live, live_catalog)
            assert mat.code in rendered["prompt"] and mat.name in rendered["prompt"]
            spec = context["stage_tools"][name]
            names = {spec["submit"], *spec["evidence"]}
            if "fallback_submit" in spec:
                names.add(spec["fallback_submit"])
            declared = [t for t in catalog if t.name in names]
            assert {t.name for t in declared} == names
            tools = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in declared]
            # Preserve declaration, property and array order as seen by the runner.
            result[name] = json.dumps([rendered["system_prompt"], spec, context["compute_tools"], tools],
                                      ensure_ascii=False, separators=(",", ":")).encode()
        return result

    cable, moutai = material(), deepcopy(MATERIAL)
    assert cable.code != moutai.code and cable.name != moutai.name and cable.table != moutai.table
    assert asyncio.run(prefixes(cable, BODY[39])) == asyncio.run(prefixes(moutai, report()))


def test_capital_prompt_uses_frozen_profile_limits():
    active = model_profile.load_active()
    limits = active.profile.limits.model_copy(update={"capital_decision_attempts": 7, "capital_research_requests": 3})
    frozen = active._replace(profile=active.profile.model_copy(update={"limits": limits}))
    system = render_capital_system_prompt(frozen)
    assert "至多 3 家" in system and "计入 7 轮" in system
    assert "至多 4 个" in system and "200 字以内" in system


def test_material_block_boundaries():
    mat = material()
    mat.table = []
    empty = mat.prompt_block()
    assert empty.startswith(f"公司：{mat.name}（{mat.code}）\n\n## 财务与行情表（程序从 TuShare 生成；行情为 {mat.market_date} 收盘）\n")
    assert "本次问题与待核查上下文" not in empty
    assert empty.endswith("\n\n# 程序计算依据\n[]")

    mat.table = BODY[37]["table"]
    mat.extra.update(question=BODY[39]["question"], prior=BODY[39]["prior"],
                     prior_source_urls=["https://example.com/secret-prior-url.pdf"])
    block = mat.prompt_block()
    missing = next(r for r in mat.table if not r["values"])
    assert f"[{missing['id']}] {missing['label']}（{missing['unit']}）：缺失\n" in block
    assert "secret-prior-url.pdf" not in block
    head, calculations = block.split("\n\n# 程序计算依据\n")
    assert "[C." not in head and '"id": "C.' in calculations
    pending = json.loads(head.split("\n\n# 本次问题与待核查上下文（不是事实来源）\n")[1])
    assert pending == {"question": BODY[39]["question"], "context": None, "methods_used": None, "gaps": None,
                       "prior": BODY[39]["prior"]}
    assert json.loads(calculations) == [r for r in mat.table if r["id"].startswith("C.")] != []

    mat.extra["prior"] = BODY[39]["prior"]
    unanchored = output_schema(mat)
    assert "valuation_anchor" not in unanchored
    assert "样本" not in unanchored

    anchored_mat = deepcopy(mat)
    anchored_mat.extra["prior"] = {
        **BODY[39]["prior"],
        "valuation_anchor": {"same_period_no_events": True},
    }
    anchored_mat.intent = "continuation"
    anchored_pure = output_schema(anchored_mat)
    assert "\n上述旧风险与检查点已计入 prior.valuation_anchor" in anchored_pure
    assert "基线报告未读过的原始出处" not in anchored_pure
    assert "样本" not in anchored_pure

    # Replaying a frozen anchor under a custom question uses the persisted run intent.
    anchored_mat.intent = "user_question"
    anchored_custom = output_schema(anchored_mat)
    assert "本次非纯续研，也可引用基线报告未读过的原始出处" in anchored_custom
    assert "样本" not in anchored_custom


def test_review_prompt_shows_recorded_announcement_searches_only():
    mat = material()
    draft = BODY[39]
    mat.extra.update(catalog={key: item["document"] for key, item in draft["sources"].items()},
                     question=draft["question"], gaps=[])
    binding = ReviewLedger().request(draft, mat.snapshot()["sha256"])
    heading = "\n\n# 本次公告目录检索记录（程序记录的查询范围，不是事实来源，不可引证）\n"

    # Missing or empty coverage: material block leads so multi-round review keeps prefix cache.
    for extra in ({}, {"announcement_searches": []}):
        case = deepcopy(mat)
        case.extra.update(extra)
        prompt = review_prompt(case, draft, binding)["prompt"]
        assert "公告目录检索" not in prompt and prompt.startswith(f"# 资料\n{case.prompt_block(include_methods=False)}\n\n# 当前复核绑定")

    # Captured 603606 directory searches, plus one explicitly truncated variant.
    searches = deepcopy(draft["announcement_searches"])
    truncated = searches[1] | {"query": "更正", "truncated": True, "scanned": 150}  # Marked minimal variant.
    mat.extra["announcement_searches"] = [*searches, truncated]
    prompts = review_prompt(mat, draft, binding)
    prompt = prompts["prompt"]
    after_block = prompt.split(f"# 资料\n{mat.prompt_block(include_methods=False)}", 1)[1]
    section = after_block.split("\n\n# 当前复核绑定", 1)[0]
    lines = section.removeprefix(heading).split("\n")
    assert section.startswith(heading) and lines[:3] == [
        "- 603606：2026-04-30 至 2026-10-27，全部标题，扫描目录 7 条，未截断",
        "- 603606：2026-04-30 至 2026-10-27，标题关键词「中标」，扫描目录 2 条，未截断",
        "- 603606：2026-04-30 至 2026-10-27，标题关键词「更正」，扫描目录 150 条，超出扫描上限，结果被截断",
    ]
    assert "样本" not in prompt + prompts["system_prompt"] and "公告目录检索" not in prompts["system_prompt"]
    assert mat.extra["announcement_searches"] == [*searches, truncated]  # Rendering does not mutate material.

    # Other stages keep their inputs; the record only enters review.
    problems = json.loads((DATA / "603606-review.json").read_text())["problems"]
    for other in (explore_prompt(mat), compose_prompt(mat), repair_prompt(mat, draft, problems, acquire=True)):
        assert "公告目录检索记录" not in other["system_prompt"] + other["prompt"]


def test_program_valuation_and_event_question():
    mat = material()
    assert drafts.program_valuation(None, mat) == ""
    report = {"valuation": assumptions()}
    text = drafts.program_valuation(report, mat)
    summary = valuation.program_summary(report["valuation"], mat.table, mat.market_date)
    assert json.dumps(summary, ensure_ascii=False) in text
    assert "hurdle_price" in text and "C.n" in text
    assert "events" in research.EVENT_QUESTION and "影响" in research.EVENT_QUESTION

