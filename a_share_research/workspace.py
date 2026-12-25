"""Role workspaces rendered from a run's material: the only files the author and reviewer can see.

The host writes every path and file name. Evidence files are regenerated from the material after each
evidence tool, so the material stays the single record of what was read. Page files number the lines of
the registry's stored page text, and line citations resolve against the same text.
"""
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from a_share_research import db, evidence, sources
from a_share_research.formats import render_format
from a_share_research.material import PB_AGGREGATE_GAP, Material, ResearchError, holdings_projection

# Paths the author may create or change, relative to its workspace. Everything else is host evidence.
AUTHOR_WRITABLE = ("notes/", "report.md", "decision.json")
MEMO, DECISION = "report.md", "decision.json"
SUBMISSION = "submission"
MAX_LINES = 20
IDENTITY = ("code", "period", "url", "sha256", "title", "announced")
INITIAL_EVIDENCE = "initial_evidence_sha256"


def root(run_id: int) -> Path:
    return db.DATA / "workspaces" / f"run-{run_id}"


def disclosure_dir(source: str) -> str:
    return f"disclosures/{source}/"


def disclosure_file(source: str, page: int) -> str:
    return f"{disclosure_dir(source)}p{page:03d}.txt"


def disclosure_page(path: str) -> tuple[str, int] | None:
    """The (source, page) that disclosure_file wrote at this workspace path; None for any other file."""
    match = re.fullmatch(r"disclosures/(D\d+)/p(\d+)\.txt", path)
    return (match[1], int(match[2])) if match else None


def numbered(text: str) -> str:
    return "\n".join(f"L{n}: {line.rstrip()}" for n, line in enumerate(text.split("\n"), 1)) + "\n"


def page_text(material: Material, source: str, page: int) -> str | None:
    entry = material.source_registry().get(source)
    if not entry:
        return None
    return entry["pages"].get(page) or entry["raw_pages"].get(page)


def load_document(material: Material, key: str, doc: sources.Document | None = None) -> None:
    """Hold every page of a catalogued document as read evidence; pages already held keep their text."""
    catalog = material.extra["catalog"]
    if doc is None:
        doc = sources.load(sources.Document(**(catalog[key] | _held_identity(material, key))))
    if field := evidence.identity_conflict(catalog[key], doc.info(), IDENTITY, partial=True):
        raise evidence.EvidenceError(f"来源 {key} 的 {field} 与目录身份冲突")
    if key == "D0":
        held_pages, held_raw = material.pages, material.raw_pages
    else:
        entry = material.extra["sources"].setdefault(key, {"document": doc.info(), "pages": {}, "raw_pages": {}})
        entry["document"] = entry["document"] | {k: v for k, v in doc.info().items() if v}
        held_pages, held_raw = entry["pages"], entry["raw_pages"]
    for n, (text, raw) in enumerate(zip(doc.pages, doc.raw_pages), 1):
        held_pages.setdefault(n, text)
        held_raw.setdefault(n, raw)


def preload(material: Material) -> None:
    """Hold the annual report and the newest later periodic report whole, so the author can search them.

    gather already extracted D0's pages; the later report is read from the PDF cache or downloaded. A download
    failure leaves a gap and the author's read_disclosure tool, not a failed run.
    """
    if material.doc.pages:
        load_document(material, "D0", material.doc)
    newer = [(d.get("period", ""), k) for k, d in (material.extra.get("catalog") or {}).items()
             if k != "D0" and d.get("code") == material.code and d.get("period", "") > material.doc.period]
    if not newer:
        return
    key = max(newer)[1]
    try:
        load_document(material, key)
    except sources.SourceError as exc:
        material.extra["gaps"].append(f"{key} 未能整份载入工作区（{exc}）。")


def _held_identity(material: Material, key: str) -> dict:
    held = material.doc.info() if key == "D0" else (material.extra["sources"].get(key) or {}).get("document", {})
    return {k: v for k, v in held.items() if k in ("sha256", "retrieved_at") and v}


@dataclass(frozen=True)
class Submission:
    memo: str
    decision: str
    sha256: str


class Workspace:
    def __init__(self, run_id: int):
        self.root = root(run_id)
        self.author = self.root / "author"
        self.review = self.root / "review"

    def create(self, material: Material, *, frozen_sha: str | None = None) -> dict[str, str]:
        """Always regenerate host evidence and return it. Only the checked submission may survive a restart."""
        restored = self._submission(self.review / SUBMISSION) if frozen_sha else None
        if restored and restored.sha256 != frozen_sha:
            raise ResearchError("冻结稿件摘要与已提交版本不一致，请重新发起研究")
        if self.root.exists():
            self.remove()
        for path in (self.root, self.author, self.review, self.author / "notes"):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(path, 0o700)
        files = self.sync(material)
        if restored:
            _write(self.author / MEMO, restored.memo)
            _write(self.author / DECISION, restored.decision)
            self.freeze()
        return files

    def sync(self, material: Material) -> dict[str, str]:
        """Rewrite both roles' evidence from the material; unchanged files are left alone."""
        files = evidence_files(material)
        for base in (self.author, self.review):
            for rel, text in files.items():
                _write(base / rel, text)
        return files

    @staticmethod
    def _submission(base: Path) -> Submission:
        memo, decision = _read(base / MEMO), _read(base / DECISION)
        digest = hashlib.sha256(json.dumps([memo, decision], ensure_ascii=False).encode()).hexdigest()
        return Submission(memo, decision, digest)

    def freeze(self) -> Submission:
        """Checks and the reviewer see the same immutable pair of files."""
        submission = self._submission(self.author)
        frozen = self.review / SUBMISSION
        _write(frozen / MEMO, submission.memo)
        _write(frozen / DECISION, submission.decision)
        return submission

    def remove(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _write(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError(f"工作区路径不得是链接：{path.name}")
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def _table_group(row_id: str) -> str:
    if row_id.startswith("C."):
        return "calculations"
    if row_id.startswith("X."):
        return "market"
    if m := re.match(r"P(\d{6})\.", row_id):
        return f"peers/{m[1]}"
    return "company"


def evidence_sha256(files: dict[str, str]) -> str:
    """Bind the exact paths and text handed to the model without copying the pages into a second buffer."""
    fingerprints = {path: hashlib.sha256(text.encode()).hexdigest() for path, text in files.items()}
    return hashlib.sha256(json.dumps(fingerprints, sort_keys=True).encode()).hexdigest()


def evidence_files(material: Material) -> dict[str, str]:
    """Relative path → text of every host-written evidence file for this material."""
    # Old replays can include entire reports and requests. Only expose agenda fields.
    agenda_fields = ("report_id", "researched", "period", "market_date", "announcement_searches", "risks", "checkpoints")
    prior = material.extra.get("prior") or {}
    context = [{k: item[k] for k in agenda_fields if k in item} for item in material.extra.get("context", [])
               if item["report_id"] != prior.get("report_id")]
    files = {"company.md": render_format(
        "workspace_company.j2", name=material.name, code=material.code, market_date=material.market_date,
        ownership=material.extra.get("ownership"), region_mix=material.extra.get("region_mix"),
        question=material.question, context=context,
        gaps=material.extra.get("gaps"), events=material.extra.get("events"),
        holdings_snapshot=holdings_projection(material.extra.get("holdings_snapshot")))}
    if prior:
        agenda = {k: prior[k] for k in agenda_fields if k in prior}
        files["prior.json"] = json.dumps(agenda, ensure_ascii=False, indent=1) + "\n"
    groups: dict[str, list[dict]] = {}
    for row in material.table:
        groups.setdefault(_table_group(row["id"]), []).append(row)
    for group, rows in groups.items():
        if group == "calculations":
            text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
        else:
            text = render_format("table_rows.j2", table=rows, market_date=material.market_date,
                                 pb_gap=f"{PB_AGGREGATE_GAP:.0%}") + "\n"
        files[f"tables/{group}.{'jsonl' if group == 'calculations' else 'md'}"] = text
    registry = material.source_registry()
    index = []
    for key in sorted(registry, key=lambda k: int(k[1:])):
        entry = registry[key]
        doc = entry["document"]
        pages = sorted(set(entry["pages"]) | set(entry["raw_pages"]))
        state = f"{len(pages)} 页，{disclosure_dir(key)}" if pages else "仅目录，未取得原文"
        index.append(f"- {key}｜{doc['code']} {doc['name']}｜{doc['title']}｜期间 {doc['period'] or '无'}"
                     f"｜公告 {doc['announced']}｜{state}")
        for n in pages:
            files[disclosure_file(key, n)] = numbered(entry["pages"].get(n) or entry["raw_pages"][n])
    files["disclosures/index.md"] = "\n".join(index) + "\n"
    return files
