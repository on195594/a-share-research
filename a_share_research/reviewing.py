"""Versioned review decisions. Pure state transitions, never model calls."""
from copy import deepcopy
import re

from a_share_research import gate
from a_share_research.evidence import citation_errors


class ReviewFormatError(ValueError):
    pass


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _objects(value):
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _strings(value: dict, fields):
    return {k: value[k] for k in fields if isinstance(value.get(k), str)}


def _cites_view(cites):
    result = []
    for cite in _objects(cites):
        clean = _strings(cite, ("ref", "period", "source", "quote", "source_code", "source_period"))
        if type(cite.get("page")) is int:
            clean["page"] = cite["page"]
        if clean:
            result.append(clean)
    return result


def _decision_view(value):
    if not isinstance(value, dict):
        return {}
    clean = _strings(value, ("id", "status", "reason"))
    if isinstance(value.get("targets"), list):
        clean["targets"] = [v for v in value["targets"] if isinstance(v, str)]
    if "evidence" in value:
        clean["evidence"] = _cites_view(value["evidence"])
    return clean


def issue_view(value: dict):
    clean = _strings(value, ("id", "type", "where", "problem", "importance", "status", "draft_sha256",
                             "material_sha256", "reviewed_draft_sha256", "reviewed_material_sha256"))
    clean |= {k: value[k] for k in ("changes_conclusion", "blocking") if type(value.get(k)) is bool}
    if "evidence" in value:
        clean["evidence"] = _cites_view(value["evidence"])
    if "resolution" in value:
        clean["resolution"] = _decision_view(value["resolution"])
    return clean


def _round_view(value: dict):
    clean = _strings(value, ("draft_sha256", "material_sha256"))
    if type(value.get("version")) is int:
        clean["version"] = value["version"]
    for key, project in (("issues", issue_view), ("resolutions", _decision_view), ("risk_resolutions", _decision_view)):
        clean[key] = [project(v) for v in _objects(value.get(key))]
    return clean


def audit_view(value):
    """Public/storage allowlist, including nested objects; never forward an arbitrary model payload."""
    if not isinstance(value, dict):
        return None
    clean = {"version": value.get("version") if type(value.get("version")) is int else None,
             "issues": [issue_view(i) for i in _objects(value.get("issues"))],
             "rounds": [_round_view(r) for r in _objects(value.get("rounds"))]}
    risks = value.get("protected_risks")
    clean["protected_risks"] = {key: _strings(risk, ("text",)) | {"cites": _cites_view(risk.get("cites"))}
                                for key, risk in (risks if isinstance(risks, dict) else {}).items()
                                if isinstance(key, str) and re.fullmatch(r"risk-[0-9a-f]{20}", key) and isinstance(risk, dict)}
    return clean


def public_issues(items):
    """Strip host-internal draft digests before exposing unresolved issues to models."""
    return [{k: v for k, v in item.items() if k != "draft_sha256"} for item in items]


def binding_view(value):
    if not isinstance(value, dict):
        return None
    clean = _strings(value, ("draft_sha256", "material_sha256"))
    if type(value.get("completed")) is bool:
        clean["completed"] = value["completed"]
    if isinstance(value.get("pending_issue_ids"), list):
        clean["pending_issue_ids"] = [v for v in value["pending_issue_ids"] if isinstance(v, str)]
    return clean


WHOLE = ("summary", "verdict", "gaps", "valuation", "stance")
LISTS = ("risks", "business", "financial", "answer", "checkpoints", "methods", "gaps", "prior_status", "sources")


def canonical_target(target, report):
    """The report position a reviewer named, at the granularity issues are tracked; None when absent.

    Reviewers point inside items (valuation.rationale[1], risks[0].cites[2]) or at a whole list (answer);
    both name a real position, so they are read as the enclosing item or section instead of refused."""
    match = re.fullmatch(r"(\w+)(?:\[(\d+)\])?(?:\.[\w.\[\]]+)?", target or "")
    if not match or match[1] not in WHOLE + LISTS:
        return None
    section, index = match[1], match[2]
    value = report.get(section)
    if index is None or not isinstance(value, list):
        return section if section in report and (section in WHOLE or value) else None
    return f"{section}[{index}]" if int(index) < len(value) else None


def target_exists(target, report):
    return canonical_target(target, report) == target


class ReviewLedger:
    """A missing decision never closes an issue. Only a complete review decision may close it."""

    def __init__(self):
        self.issues = {}
        self.risks = {}
        self.rounds = []

    def protect_risks(self, report):
        if not isinstance(report, dict):
            return
        for risk in _objects(report.get("risks")):
            if _text(risk.get("text")):
                key = "risk-" + gate.digest(risk)[:20]
                self.risks.setdefault(key, deepcopy(risk))

    def pending(self):
        return [deepcopy(i) for i in self.issues.values() if i["status"] == "unresolved"]

    def blocking(self):
        return [i for i in self.pending() if i.get("blocking")]

    def risk_changes(self, report):
        return {key: risk for key, risk in self.risks.items() if risk not in report.get("risks", [])}

    def request(self, report):
        return {"version": 1, "unresolved_issues": public_issues(self.pending()),
                "changed_risks": self.risk_changes(report)}

    def accept(self, payload, report, registry, table):
        """Validate atomically; malformed or incomplete output leaves all pending issues intact."""
        draft = gate.digest(report)
        first = not self.rounds
        payload = deepcopy(payload)
        for item in (*_objects(payload.get("resolutions")), *_objects(payload.get("risk_resolutions"))):
            if isinstance(item.get("targets"), list):
                item["targets"] = [canonical_target(t, report) or t for t in item["targets"]]
        for issue in _objects(payload.get("issues")):
            if issue.get("where") != "missing":
                issue["where"] = canonical_target(issue.get("where"), report) or issue.get("where")
        # JSON Schema const 1 also accepts 1.0; the protocol requires an integer.
        if type(payload.get("version")) is not int or payload["version"] != 1:
            raise ReviewFormatError("复核格式无效，未接受解决声明")

        def proof(item, *, targets=False, removable=False):
            label = f"{item['id']}："
            if not _text(item.get("reason")):
                raise ReviewFormatError(label + "复核决定缺少理由")
            cites = item.get("evidence")
            if not cites:
                raise ReviewFormatError(label + "复核决定缺少已存证据")
            if errors := citation_errors(cites, registry, table):
                raise ReviewFormatError(label + "复核决定证据无效：" + "；".join(errors))
            listed = item.get("targets")
            # An empty list records that the flagged item itself was deleted from the new draft.
            invalid = [t for t in listed or [] if not target_exists(t, report)]
            if targets and (listed is None or not (listed or removable) or invalid):
                raise ReviewFormatError(label + f"复核决定缺少新版条目去向：{invalid or '[]'} 不是新报告中存在的位置"
                                        + "（如 risks[0]、gaps[1]、summary" + ("；原条目已删除时为 []" if removable else "") + "）")

        def decisions(items, expected):
            ids = [i["id"] for i in items]
            if len(ids) != len(set(ids)) or set(ids) != set(expected):
                raise ReviewFormatError(f"复核决定 ID 须恰好为 {sorted(expected)}，实际为 {ids}")

        pending = {i["id"]: i for i in self.pending()}
        decisions(payload["resolutions"], pending)
        updated = self.issues.copy()
        for resolution in payload["resolutions"]:
            original = pending[resolution["id"]]
            status = resolution["status"]
            if status == "unresolved" and not _text(resolution["reason"]):
                raise ReviewFormatError(f"{resolution['id']}：未解决的复核问题须附理由")
            if status != "unresolved":
                proof(resolution, targets=status == "resolved",
                      removable=original["type"] != "omission" and original["where"] != "missing")
            updated[resolution["id"]] = original | {
                "status": status, "resolution": _decision_view(resolution),
            }

        changes = self.risk_changes(report)
        decisions(payload["risk_resolutions"], changes)
        for resolution in payload["risk_resolutions"]:
            proof(resolution, targets=resolution["status"] != "dismissed")

        # IDs are assigned here, not by the writer or reviewer. New issues cannot impersonate old ones.
        seen = set()
        for index, issue in enumerate(payload["issues"]):
            if (not all(_text(issue[k]) for k in ("where", "problem", "importance"))
                    or issue["where"] != "missing" and not target_exists(issue["where"], report)):
                raise ReviewFormatError(f"issues[{index}]：须有 type、problem、importance，where 须为新报告中存在的单个位置或 missing")
            cites = issue["evidence"]
            if (errors := citation_errors(cites, registry, table)) or issue["type"] != "question" and not cites:
                raise ReviewFormatError(f"issues[{index}]：omission/claim 必须指向有效的已存证据"
                                        + ("：" + "；".join(errors) if errors else ""))
            if type(issue.get("changes_conclusion")) is not bool:
                raise ReviewFormatError(f"issues[{index}]：changes_conclusion 须为 true 或 false")
            # Later rounds settle the first round's findings; only a factual error they find still sends the draft back.
            clean_issue = _strings(issue, ("type", "where", "problem", "importance")) | {
                "evidence": _cites_view(cites), "changes_conclusion": issue["changes_conclusion"],
                "blocking": issue["type"] == "claim" or issue["changes_conclusion"] and first}
            key = gate.digest(clean_issue)
            if key in seen:
                raise ReviewFormatError("新增复核问题重复")
            seen.add(key)
            issue_id = f"issue-{len(self.rounds) + 1}-{draft[:12]}-{index + 1}"
            updated[issue_id] = clean_issue | {"id": issue_id, "status": "unresolved", "draft_sha256": draft}
        self.issues = updated
        self.rounds.append(_round_view({k: payload[k] for k in ("version", "issues", "resolutions", "risk_resolutions")}))
        return self.pending()

    def snapshot(self):
        return audit_view({"version": 1, "issues": list(self.issues.values()),
                           "protected_risks": self.risks, "rounds": self.rounds})
