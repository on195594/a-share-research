"""Allowlisted diagnostics for memo reviews and historical review ledgers."""
import re


class ReviewFormatError(ValueError):
    pass


def _objects(value):
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _strings(value: dict, fields):
    return {k: value[k] for k in fields if isinstance(value.get(k), str)}


def _cites_view(cites, *, lines=False):
    result = []
    for cite in _objects(cites):
        clean = _strings(cite, ("ref", "period", "source", "quote", "source_code", "source_period"))
        for key in (("page", "first", "last") if lines else ("page",)):
            if type(cite.get(key)) is int:
                clean[key] = cite[key]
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


def issue_view(value: dict, *, memo=False):
    if memo:
        clean = _strings(value, ("id", "text", "category", "where", "evidence"))
        clean["cites"] = _cites_view(value.get("cites"), lines=True)
        if type(value.get("blocking")) is bool:
            clean["blocking"] = value["blocking"]
        return clean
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
    if value.get("version") == "memo":
        rounds = []
        for item in _objects(value.get("rounds")):
            view = _strings(item, ("draft_sha256", "critique"))
            for key, kind in (("draft_seq", int), ("agree", bool)):
                if type(item.get(key)) is kind:
                    view[key] = item[key]
            view["issues"] = [issue_view(i, memo=True) for i in _objects(item.get("issues"))]
            view["doubts"] = [_strings(d, ("where", "sentence", "reason", "evidence"))
                              for d in _objects(item.get("doubts"))]
            rounds.append(view)
        return {"version": "memo", "rounds": rounds, "binding": binding_view(value.get("binding")),
                "issues": rounds[-1]["issues"] if rounds else []}
    clean = {"version": value.get("version") if type(value.get("version")) is int else None,
             "issues": [issue_view(i) for i in _objects(value.get("issues"))],
             "rounds": [_round_view(r) for r in _objects(value.get("rounds"))]}
    risks = value.get("protected_risks")
    clean["protected_risks"] = {key: _strings(risk, ("text",)) | {"cites": _cites_view(risk.get("cites"))}
                                for key, risk in (risks if isinstance(risks, dict) else {}).items()
                                if isinstance(key, str) and re.fullmatch(r"risk-[0-9a-f]{20}", key) and isinstance(risk, dict)}
    return clean


def final_opinion(value) -> dict | None:
    """Only the review of the published draft counts. Older protocols did not capture agreement."""
    audit = audit_view(value)
    if not audit or audit["version"] != "memo" or not audit["rounds"]:
        return None
    binding = audit["binding"] or {}
    last = audit["rounds"][-1]
    if (not binding.get("completed") or "agree" not in last
            or not all(binding.get(k) and binding[k] == last.get(k) for k in ("draft_seq", "draft_sha256"))):
        return None
    return {k: last[k] for k in ("agree", "critique") if k in last}


def binding_view(value):
    if not isinstance(value, dict):
        return None
    clean = _strings(value, ("draft_sha256", "material_sha256"))
    if type(value.get("draft_seq")) is int:
        clean["draft_seq"] = value["draft_seq"]
    if type(value.get("completed")) is bool:
        clean["completed"] = value["completed"]
    if isinstance(value.get("pending_issue_ids"), list):
        clean["pending_issue_ids"] = [v for v in value["pending_issue_ids"] if isinstance(v, str)]
    return clean
