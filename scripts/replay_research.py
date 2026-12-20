"""Replay finished research runs on the current author and review flow, from the material they were accepted with.

A finished run's saved material is the post-run snapshot: it also holds what its author fetched. The replay
strips those additions (tool traces, rows and documents the tools added, method lookups) and gives the new
author the material as gather and the frozen request left it. Prior report, context and method catalog come
from the snapshot rather than today's database, so a replay sees what the original saw. Evidence tools run
live; each trace records whether the original run made the same call.

    DATA_DIR=<isolated copy> uv run python scripts/replay_research.py 335 [332 ...]
"""
import argparse
import json
import logging
import os
import sys
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from a_share_research import db, facts, research, sources
from a_share_research.material import Material
from a_share_research.research_tools import EvidenceSession
from a_share_research.sources import Document

TABLE_TOOLS = {"calculate", "valuation", "financials", "macro", "commodity", "industry_trend"}


def _rows(name: str, result) -> list[dict]:
    """Table rows a tool appended to the material, read back from its recorded result."""
    if name == "calculate":
        return [result]
    if name in ("valuation", "financials", "macro"):
        return list(result)
    if name == "industry_trend":
        return [*result["rows"], *result["changes"]]
    if name == "commodity":
        return [*result["rows"], *result["changes"].values()]
    return []


def accepted(snapshot: dict) -> tuple[Material, list[dict]]:
    """The material as the run was accepted, and the original evidence calls."""
    data = deepcopy(snapshot["data"])
    extra = data["extra"]
    tools = extra.pop("tools", [])
    for key in ("announcement_searches", "methods_used", "read_pages"):
        extra.pop(key, None)
    added = {row["id"] for t in tools if not t["error"] and t["tool"] in TABLE_TOOLS for row in _rows(t["tool"], t["result"])}
    table = [row for row in data["table"] if row["id"] not in added and not row["id"].startswith("C.")]
    tool_names = {t["tool"] for t in tools}
    extra["gaps"] = [g for g in extra.get("gaps", []) if g.split("：")[0] not in tool_names and "公告检索超过" not in g]
    # gather catalogues the company's own periodic reports; announcement and peer searches add the rest.
    held = extra.get("sources", {})
    catalog = {}
    for key, info in extra["catalog"].items():
        if key == "D0" or (info.get("code") == data["code"] and info.get("period")
                           and not any(w in info.get("title", "") for w in sources.PERIODIC_SKIP_WORDS)):
            # The hash read during the run lets the PDF cache serve the same bytes again.
            known = (held.get(key) or {}).get("document", {})
            catalog[key] = info | {k: known[k] for k in ("sha256", "retrieved_at") if known.get(k)}
    extra["catalog"] = catalog
    events = {e.get("source") for e in extra.get("events", [])}
    extra["sources"] = {k: v for k, v in held.items() if k in events}
    material = Material(
        code=data["code"], name=data["name"], doc=Document(**data["doc"]),
        pages={int(n): t for n, t in data["pages"].items()}, raw_pages={int(n): t for n, t in data["raw_pages"].items()},
        table=table, market_date=data["market_date"], extra=extra)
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
    EvidenceSession._record = _record


def replay(conn, original_id: int) -> int:
    row = conn.execute("SELECT code, intent, request, material FROM runs WHERE id=?", (original_id,)).fetchone()
    if row is None or not row["material"]:
        raise SystemExit(f"run {original_id} 没有材料快照")
    snapshot = facts.load_material(conn, row["material"])
    material, tools = accepted(snapshot)
    material = _with_pages(material)
    extra = material.extra
    run_id = db.create_run(conn, row["code"], intent=row["intent"], payload=json.loads(row["request"] or "{}"))
    # The column keeps replays out of cards, blind samples and charts; identity carries it through execute.
    db.update_run(conn, run_id, identity=json.dumps({"replay_of": original_id}), replay_of=original_id)

    research.gather = lambda code: deepcopy(material)
    research.scan_events = lambda conn, material, frozen: deepcopy(extra.get("events", []))
    research._research_context = lambda *a, **k: deepcopy(extra.get("context", []))
    research._prior_report = lambda *a, **k: deepcopy(extra.get("prior"))
    research._prior_source_urls = lambda *a, **k: deepcopy(extra.get("prior_source_urls", []))
    research.run_method_catalog = lambda *a, **k: deepcopy(extra.get("method_catalog", []))
    _mark_live(tools)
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
