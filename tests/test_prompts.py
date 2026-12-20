"""Render every research prompt with captured company data."""

import asyncio
import json
from copy import deepcopy

from mcp import Client
import pytest

from a_share_research import db, drafts, model_profile, prompts, research, research_mcp, valuation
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
    return research_mcp.review_prompt(mat, submission, valuation=drafts.program_valuation(draft, mat), doubts=[])


def test_render_prompts_from_captured_material():
    mat = material()
    draft = BODY[39]
    mat.extra.update(
        catalog={key: item["document"] for key, item in draft["sources"].items()},
        question=draft["question"], prior=draft["prior"],
        events=[row["raw"] for row in json.loads((DATA / "periodic-announcements.json").read_text())["items"]
                if row["code"] == mat.code[:6]],
    )
    files = evidence_files(mat)
    author = author_prompt(mat)
    assert author.keys() == {"system_prompt", "prompt"} and author["system_prompt"]
    assert mat.code in files["company.md"] and mat.name in files["company.md"] and mat.code not in author["system_prompt"]
    assert draft["question"] in files["company.md"] and json.loads(files["prior.json"]) == draft["prior"]
    assert "decision.json" in author["system_prompt"] and "submit" in author["system_prompt"]
    assert "本次研究总预算：最多 40 次模型调用、总时长 30 分钟" in author["prompt"]
    reviewed = review_prompt(mat, draft)
    assert reviewed.keys() == {"system_prompt", "prompt"} and reviewed["system_prompt"]
    assert draft["summary"] in reviewed["prompt"] and draft["summary"] not in reviewed["system_prompt"]
    assert "draft_sha256" not in reviewed["prompt"] and "material_sha256" not in reviewed["prompt"]
    # The captured catalog has a filing after the starting annual report; only the user prompt names it.
    assert author["prompt"].startswith("起始年报之后已有更新定期报告 ") and "起始年报之后" not in author["system_prompt"]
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
    for field, value in (("question", draft["question"]), ("prior", draft["prior"]),
                         ("events", events), ("method_catalog", cards)):
        case = deepcopy(mat)
        assert value
        case.extra[field] = value
        rendered = stages(case)
        assert [p["system_prompt"] for p in rendered] == [p["system_prompt"] for p in baseline], field
        assert rendered[0]["prompt"] != baseline[0]["prompt"], field
        if field == "method_catalog":
            assert rendered[0]["prompt"].startswith(f"本次可检索的分析方法卡：{cards[0]['title']}。")
            assert cards[0]["title"] not in rendered[1]["prompt"]

    # Budget overrides alter only the user prompt, never the cacheable system prompt.
    smaller_budget = stages(mat, model_calls=12, run_seconds=900)
    assert smaller_budget[0]["system_prompt"] == baseline[0]["system_prompt"]
    assert "最多 12 次模型调用、总时长 15 分钟" in smaller_budget[0]["prompt"]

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


def test_capital_prompt_uses_frozen_profile_limits():
    active = model_profile.load_active()
    limits = active.profile.limits.model_copy(update={"capital_decision_attempts": 7})
    frozen = active._replace(profile=active.profile.model_copy(update={"limits": limits}))
    system = render_capital_system_prompt(frozen)
    assert "计入 7 轮" in system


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
    mat.extra.update(question=BODY[39]["question"], prior=BODY[39]["prior"],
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
    anchored_mat.intent = "continuation"
    anchored_pure = author_prompt(anchored_mat)["prompt"]
    assert "prior.json 的 valuation_anchor 已计入上述旧议程" in anchored_pure
    assert "基线报告未读过的原始出处" not in anchored_pure
    assert "样本" not in anchored_pure

    # A custom question uses the persisted run intent.
    anchored_mat.intent = "user_question"
    anchored_custom = author_prompt(anchored_mat)["prompt"]
    assert "或基线报告未读过的原始出处" in anchored_custom
    assert "样本" not in anchored_custom


def test_review_prompt_shows_recorded_announcement_searches_only():
    mat = material()
    draft = BODY[39]
    mat.extra.update(catalog={key: item["document"] for key, item in draft["sources"].items()},
                     question=draft["question"], gaps=[])
    heading = "\n\n# 本次公告目录检索记录（程序记录的查询范围，不是事实来源，不可引证）\n"

    # An empty directory record is not proof of a search.
    for extra in ({}, {"announcement_searches": []}):
        case = deepcopy(mat)
        case.extra.update(extra)
        prompt = review_prompt(case, draft)["prompt"]
        assert "公告目录检索" not in prompt and draft["summary"] in prompt

    # Captured 603606 directory searches, plus one explicitly truncated variant.
    searches = deepcopy(draft["announcement_searches"])
    truncated = searches[1] | {"query": "更正", "truncated": True, "scanned": 150}  # Marked minimal variant.
    mat.extra["announcement_searches"] = [*searches, truncated]
    prompts = review_prompt(mat, draft)
    prompt = prompts["prompt"]
    section = prompt[prompt.index(heading):]
    lines = section.removeprefix(heading).split("\n")
    assert section.startswith(heading) and lines[:3] == [
        "- 603606：2026-04-30 至 2026-10-27，全部标题，扫描目录 7 条，未截断",
        "- 603606：2026-04-30 至 2026-10-27，标题关键词「中标」，扫描目录 2 条，未截断",
        "- 603606：2026-04-30 至 2026-10-27，标题关键词「更正」，扫描目录 150 条，超出扫描上限，结果被截断",
    ]
    assert "样本" not in prompt + prompts["system_prompt"] and "公告目录检索" not in prompts["system_prompt"]
    assert mat.extra["announcement_searches"] == [*searches, truncated]  # Rendering does not mutate material.

    # Author stage keeps its inputs; the record only enters review.
    author = author_prompt(mat)
    assert "公告目录检索记录" not in author["system_prompt"] + author["prompt"]


def test_program_valuation_and_event_question():
    mat = material()
    assert drafts.program_valuation(None, mat) == ""
    report_body = {"valuation": assumptions()}
    text = drafts.program_valuation(report_body, mat)
    summary = valuation.program_summary(report_body["valuation"], mat.table, mat.market_date)
    assert json.dumps(summary, ensure_ascii=False) in text
    assert "hurdle_price" in text and "C.n" in text
    assert "events" in research.EVENT_QUESTION and "影响" in research.EVENT_QUESTION


def test_author_only_edit_keeps_facts_review_and_classification_isolated(scan_db, monkeypatch):
    from jinja2 import ChoiceLoader, DictLoader
    from a_share_research import announcement_labels, capital_decide, material as mat_mod, runner_process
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
            1, ["关于计提资产减值准备的公告"], active, [].append, pi_runtime=runner_process.resolve_pi_runtime(),
        )._context()
        return (estimates, evidence_files(cable), author_prompt(cable)["prompt"], author_prompt(moutai)["prompt"],
                research.prior_question(BODY[39]["prior"]), review_prompt(cable, BODY[39]),
                render_capital_system_prompt(active), capital_decide.proposal_schema(["600519"]),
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
    loader = ChoiceLoader([DictLoader({"author_system.j2": "隔离演练：直接写判断。"}), prompts._ENV.loader])
    with monkeypatch.context() as isolated:
        isolated.setattr(prompts, "_ENV", prompts._ENV.overlay(loader=loader))
        changed, new_support, new_issue = run_submission_and_asymmetric_classifiers()
        assert changed == author_prompt(cable)["system_prompt"] != original
        assert (new_support, new_issue) == (support, issue)
        assert consumers() == frozen
    assert author_prompt(cable)["system_prompt"] == original
    assert consumers() == frozen
