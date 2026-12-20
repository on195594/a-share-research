"""Immutable research inputs: stored once by content, referenced from reports and finished runs.

Financial tables, series and disclosure pages repeat across a company's runs and between a report and
its run. Each distinct value is one row of `facts`; its holder keeps {"$fact": sha256} in the same place.
A run in progress keeps its whole workspace inline, because every tool call rewrites it.
"""
from collections.abc import Callable
from functools import partial
import hashlib
import json
import re
import sqlite3
import zlib

_KEY = "$fact"
_REFERENCE = re.compile(r'\{"\$fact": "([0-9a-f]{64})"\}')
_PAGES = ("pages", "raw_pages")


class FactError(ValueError):
    """A reference that cannot be resolved. Never read it as an empty value."""


def _is_reference(value) -> bool:
    return isinstance(value, dict) and value.keys() == {_KEY}


def _put(conn: sqlite3.Connection, value):
    if not value or _is_reference(value):
        return value
    data = json.dumps(value, ensure_ascii=False).encode()
    sha = hashlib.sha256(data).hexdigest()
    conn.execute("INSERT OR IGNORE INTO facts(sha256, data) VALUES (?, ?)", (sha, zlib.compress(data)))
    return {_KEY: sha}


def _get(conn: sqlite3.Connection | None, value):
    if not _is_reference(value):
        return value
    if conn is None:
        raise FactError("读取报告引用的事实需要数据库连接")
    row = conn.execute("SELECT data FROM facts WHERE sha256 = ?", (value[_KEY],)).fetchone()
    if row is None:
        raise FactError(f"引用的事实不存在：{value[_KEY]}")
    try:
        return json.loads(zlib.decompress(row[0]))
    except (zlib.error, ValueError) as exc:
        raise FactError(f"引用的事实已损坏：{value[_KEY]}") from exc


def _replace(item: dict, keys: tuple[str, ...], convert: Callable) -> dict:
    return {k: convert(v) if k in keys else v for k, v in item.items()}


def _report(body: dict, convert: Callable) -> dict:
    return _replace(body, ("table", "series"), convert)


def _material(snapshot: dict, convert: Callable) -> dict:
    data = _replace(snapshot["data"], (*_PAGES, "table"), convert)
    if extra := data.get("extra"):
        data["extra"] = extra = _replace(extra, ("series",), convert)
        if extra.get("sources"):
            extra["sources"] = {k: _replace(v, _PAGES, convert) for k, v in extra["sources"].items()}
    return snapshot | {"data": data}


def pack_report(conn: sqlite3.Connection, body: dict) -> dict:
    return _report(body, partial(_put, conn))


def unpack_report(conn: sqlite3.Connection | None, body: dict) -> dict:
    return _report(body, partial(_get, conn))


def pack_material(conn: sqlite3.Connection, snapshot: dict) -> dict:
    return _material(snapshot, partial(_put, conn))


def load_material(conn: sqlite3.Connection, text: str | None) -> dict:
    """The complete saved snapshot, or an empty dict when the run has none."""
    snapshot = json.loads(text or "null") or {}
    return _material(snapshot, partial(_get, conn)) if "data" in snapshot else snapshot


def inspect(conn: sqlite3.Connection) -> list[str]:
    """Altered facts, and references from finished runs to facts that are missing."""
    problems, known = [], set()
    for sha, data in conn.execute("SELECT sha256, data FROM facts"):
        known.add(sha)
        try:
            intact = hashlib.sha256(zlib.decompress(data)).hexdigest() == sha
        except zlib.error:
            intact = False
        if not intact:
            problems.append(f"事实 {sha}：内容与编号不一致")
    for run_id, material in conn.execute("SELECT id, material FROM runs WHERE material IS NOT NULL ORDER BY id"):
        if missing := set(_REFERENCE.findall(material)) - known:
            problems.append(f"任务 {run_id}：引用的 {len(missing)} 项事实不存在")
    return problems
