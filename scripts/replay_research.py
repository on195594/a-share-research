"""Replay finished research runs on the current author and review flow, from the material they were accepted with.

A finished run's saved material also holds what its author fetched. Restore the recorded boundary after
gather and event registration, then preload the workspace anew. Prior report, context and method catalog come
from the snapshot rather than today's database, so a replay sees what the original saw. Evidence tools run
live; each trace records whether the original run made the same call.

    DATA_DIR=<isolated copy> uv run python scripts/replay_research.py 335 [332 ...]
"""
import argparse
import json
import logging
import os
import re
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from a_share_research import db, evidence, facts, report, research, sources
from a_share_research.core import stock_codes
from a_share_research.material import Material
from a_share_research.research_tools import EvidenceSession
from a_share_research.sources import Document


def _restore_start(material: Material) -> None:
    extra = material.extra
    if "replay_start" not in extra:
        if (any(extra.get(key) for key in ("tools", "sources", "read_pages", "announcement_searches", "methods_used"))
                or any("calculation" in row for row in material.table)):
            raise evidence.EvidenceError("旧材料含工具或补充取证记录，无法确认回放起点")
        return
    start = extra["replay_start"]
    invalid = "回放起点损坏，无法确认原始材料"
    if not isinstance(start, dict):
        raise evidence.EvidenceError(invalid)
    gaps = extra.get("gaps", [])
    for field, values in (("rows", material.table), ("gaps", gaps)):
        if type(start.get(field)) is not int or not 0 <= start[field] <= len(values):
            raise evidence.EvidenceError(invalid)

    def selected(field, values, key_type):
        keys = start.get(field)
        if not isinstance(keys, list) or any(type(k) is not key_type or k not in values for k in keys):
            raise evidence.EvidenceError(invalid)
        return {k: values[k] for k in keys}

    material.table = material.table[:start["rows"]]
    material.pages = selected("pages", material.pages, int)
    material.raw_pages = selected("raw_pages", material.raw_pages, int)
    material.extra = extra | {"catalog": selected("catalog", extra["catalog"], str),
                              "gaps": gaps[:start["gaps"]]}


def accepted(snapshot: dict) -> tuple[Material, list[dict]]:
    """Recover gather's inputs, not the old author's instructions or session state."""
    data = snapshot["data"]
    extra = data.get("extra", {})
    if not isinstance(extra, dict) or not isinstance(extra.get("catalog"), dict) or "D0" not in extra["catalog"]:
        raise evidence.EvidenceError("回放起点缺少原披露目录 D0")
    if not isinstance(data.get("table"), list) or not isinstance(extra.get("gaps", []), list):
        raise evidence.EvidenceError("回放起点的表格或缺口记录损坏")
    tools = extra.get("tools", [])
    if not isinstance(tools, list) or any(not isinstance(t, dict) or not isinstance(t.get("tool"), str)
                                          or not isinstance(t.get("arguments"), dict) for t in tools):
        raise evidence.EvidenceError("回放起点的工具记录损坏")
    # from_snapshot normalizes page keys in place. Leave the saved supplementary pages untouched.
    material = Material.from_snapshot(snapshot | {"data": data | {"extra": {}}})
    material.extra = extra
    # Keep verified identities (including acquired hashes), never the previous author's supplementary pages.
    registry = material.source_registry()
    _restore_start(material)
    catalog = {key: registry[key]["document"] for key in material.extra["catalog"]}
    if "D0" not in catalog or material.doc.code != material.code:
        raise evidence.EvidenceError("回放起点与年报 D0 身份不一致")
    for key, doc in catalog.items():
        if doc["sha256"] and not re.fullmatch("[0-9a-f]{64}", doc["sha256"]):
            raise evidence.EvidenceError(f"来源 {key} 的 PDF 哈希损坏")
    events = extra.get("events", [])
    if not isinstance(events, list):
        raise evidence.EvidenceError("待核公告列表损坏")
    seen = {}
    for event in events:
        try:
            notice = report.PublicDisclosureEvent.model_validate(event, extra="ignore")
        except ValueError:
            raise evidence.EvidenceError("待核公告身份损坏") from None
        key = event.get("source")
        if not isinstance(key, str) or key not in catalog:
            raise evidence.EvidenceError(f"待核公告 {key} 不在原披露目录")
        if notice.id in seen or key in seen.values():
            raise evidence.EvidenceError(f"待核公告 {key} 身份重复")
        seen[notice.id] = key
        doc = catalog[key]
        if (doc["code"] != material.code or not (notice.url and notice.title and notice.announced)
                or notice.code not in (material.code, stock_codes.normalize_key(material.code))
                or evidence.identity_conflict(event, doc, ("url", "title", "announced", "sha256", "period"))):
            raise evidence.EvidenceError(f"待核公告 {key} 与原披露目录身份冲突")
    if "replay_start" in extra and material.replay_start() != extra["replay_start"]:
        raise evidence.EvidenceError("回放起点或公告绑定已损坏")
    material.doc = Document(**catalog["D0"])
    material.extra = {"catalog": catalog, "gaps": material.extra.get("gaps", []), "sources": {},
                      **{k: extra[k] for k in ("series", "region_mix", "ownership") if k in extra}}
    return material, tools


def _with_pages(material: Material) -> Material:
    """gather extracted the annual report's pages; read them again from the stored PDF (or the same URL)."""
    doc = sources.load(Document(**material.doc.info()))
    if doc.sha256 != material.doc.sha256:
        raise SystemExit(f"{material.code} 年报 PDF 已不是原样本（{doc.sha256[:12]} ≠ {material.doc.sha256[:12]}）")
    material.doc = doc
    return material


def _mark_live(original: list[dict]):
    """Label each new evidence call with whether the original run made the same call."""
    seen = {json.dumps([t["tool"], t["arguments"]], sort_keys=True, ensure_ascii=False) for t in original}
    record = EvidenceSession._record

    def _record(self, name, args, stage, result, failed, started):
        record(self, name, args, stage, result, failed, started)
        self.traces[-1]["live"] = json.dumps([name, args], sort_keys=True, ensure_ascii=False) not in seen
    return _record


def replay(conn, original_id: int) -> int:
    row = conn.execute("SELECT code, intent, request, material FROM runs WHERE id=?", (original_id,)).fetchone()
    if row is None:
        raise SystemExit(f"run {original_id} 不存在")
    try:
        request = report.executable_run_request(row["intent"], row["request"])
    except ValueError as exc:
        raise SystemExit(f"run {original_id} 无法重放：{exc}") from None
    if not row["material"]:
        raise SystemExit(f"run {original_id} 没有材料快照")
    snapshot = facts.load_material(conn, row["material"])
    material, tools = accepted(snapshot)
    extra = snapshot["data"]["extra"]
    if stock_codes.normalize_key(row["code"]) != stock_codes.normalize_key(material.code):
        raise evidence.EvidenceError("原任务与回放材料公司不一致")
    if isinstance(request, (report.EventReviewRun, report.DiscoveryScreenRun)):
        events = [report.event_context(event) for event in extra.get("events", [])]
        for frozen in request.events:
            # scan_events may replace the discovery placeholder (id 0) with the open event at the same URL.
            if not any(frozen.model_dump() == (event if frozen.id else event | {"id": 0}) for event in events):
                raise evidence.EvidenceError(f"冻结公告 {frozen.id} 与原任务材料不一致")
    material = _with_pages(material)
    run_id = db.create_run(conn, row["code"], **request.db_fields())
    # Keeps replays out of cards, blind samples and charts.
    db.update_run(conn, run_id, replay_of=original_id)

    with patch.multiple(
        research,
        gather=lambda code: material,
        scan_events=lambda conn, material, frozen: extra.get("events", []),
        _research_context=lambda *a, **k: extra.get("context", []),
        _prior_report=lambda *a, **k: extra.get("prior"),
        _prior_source_urls=lambda *a, **k: extra.get("prior_source_urls", []),
        run_method_catalog=lambda *a, **k: extra.get("method_catalog", []),
    ), patch.object(EvidenceSession, "_record", _mark_live(tools)):
        research.execute(conn, run_id)
    return run_id


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("runs", type=int, nargs="+")
    args = parser.parse_args(argv)
    data_dir = os.environ.get("DATA_DIR")
    # A data directory a worker has locked is a live deployment, never a replay target.
    if not data_dir or any(Path(data_dir, lock).exists() for lock in (".worker-slow.lock", ".worker-fast.lock")):
        parser.exit(2, "须用隔离的 DATA_DIR（在线备份副本），不能指向运行中的数据目录\n")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with closing(db.migrate_database(db.DATA / "app.db")) as conn:
        for original in args.runs:
            run_id = replay(conn, original)
            status, error = conn.execute("SELECT status, error FROM runs WHERE id=?", (run_id,)).fetchone()
            print(json.dumps({"replay_of": original, "run_id": run_id, "status": status, "error": error},
                             ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.exit(main())
