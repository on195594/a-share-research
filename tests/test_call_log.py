"""Tool-loop rounds store only appended messages; captured production-shape prompts rebuild exactly."""

import gzip
import json
from pathlib import Path

import pytest

from a_share_research import api_keys, db, integrity
from a_share_research.prompts import render_prompt
from support.policy import bind_empty_ledger

CHAIN = json.loads(gzip.decompress((Path(__file__).parent / "data" / "explore-call-chain.json.gz").read_bytes()))
PROMPTS = [call["prompt"] for call in CHAIN["calls"]]


def test_captured_rounds_compact_and_expand_exactly():
    for base, prompt in zip(PROMPTS, PROMPTS[1:]):
        delta = db.compact_prompt(base, prompt)
        assert delta is not None and len(delta) < len(prompt) / 2
        assert db.expand_prompt(base, delta) == prompt


def test_changed_history_or_plain_prompt_is_stored_in_full():
    edited = json.loads(PROMPTS[1])
    edited["messages"][0]["content"] = edited["messages"][0]["content"].replace("投资研究员", "研究员", 1)
    assert db.compact_prompt(PROMPTS[0], json.dumps(edited, ensure_ascii=False)) is None
    escaped = json.dumps(json.loads(PROMPTS[1]))  # same messages, not the bytes that were sent
    assert db.compact_prompt(PROMPTS[0], escaped) is None
    assert db.compact_prompt(PROMPTS[0], "你是独立复核员。") is None
    assert db.compact_prompt("你是独立复核员。", PROMPTS[0]) is None


def chained(path, *, base=True):
    conn = db.migrate_database(path)
    principal = api_keys.authenticate(conn, api_keys.create(conn, "integrity"))
    bind_empty_ledger(conn, principal, path.parent)
    run = db.create_run(conn, "600309.SH", status="running")
    previous = None
    for prompt in PROMPTS:
        call = db.log_call(conn, run, "explore", prompt, base=previous if base else None)
        previous = (call, prompt)
    return conn


def test_logged_chain_rebuilds_every_round(tmp_path):
    conn = chained(tmp_path / "app.db")
    rows = conn.execute("SELECT id, prompt, prompt_base FROM calls ORDER BY id").fetchall()
    assert [r["prompt_base"] for r in rows] == [None, rows[0]["id"], rows[1]["id"]]
    assert rows[0]["prompt"] == PROMPTS[0]
    assert [db.call_prompt(conn, r["id"]) for r in rows] == PROMPTS
    assert sum(len(r["prompt"]) for r in rows) < sum(map(len, PROMPTS)) / 2
    conn.close()


def test_integrity_reports_a_round_that_no_longer_rebuilds(tmp_path):
    path = tmp_path / "app.db"
    chained(path).close()
    problems, counts = integrity.check(path, tmp_path / "pdf")
    assert problems == [] and counts["calls"] == 3
    conn = db.migrate_database(path)
    middle = conn.execute("SELECT id FROM calls ORDER BY id LIMIT 1 OFFSET 1").fetchone()
    conn.execute("UPDATE calls SET prompt = '{' WHERE id = ?", (middle["id"],))
    conn.close()
    problems, _ = integrity.check(path, tmp_path / "pdf")
    assert problems == [f"模型调用 {middle['id']}：提示无法还原（前一轮或共享块缺失）",
                        f"模型调用 {middle['id'] + 1}：提示无法还原（前一轮或共享块缺失）"]


def test_integrity_reports_a_broken_chain(tmp_path):
    path = tmp_path / "app.db"
    chained(path).close()
    conn = db.migrate_database(path)
    conn.execute("PRAGMA foreign_keys=OFF")
    first = conn.execute("SELECT min(id) FROM calls").fetchone()[0]
    conn.execute("DELETE FROM calls WHERE id = ?", (first,))
    conn.close()
    problems, _ = integrity.check(path, tmp_path / "pdf")
    assert problems == [f"calls 第 {first + 1} 行：引用的 calls 记录不存在",
                        f"模型调用 {first + 1}：提示无法还原（前一轮或共享块缺失）",
                        f"模型调用 {first + 2}：提示无法还原（前一轮或共享块缺失）"]


BLOCK = json.loads(PROMPTS[0])["messages"][0]["content"].split("\n# 起始材料\n", 1)[1].split("\n# 补证与引用", 1)[0].rstrip("\n")
# What compose sends for the same material: the plain-text stage shares the block with exploration.
COMPOSE = f"你是 A 股财报研究员，为普通投资者写一份研究报告。\n\n{render_prompt('rules.j2')}\n\n{render_prompt('schema.j2')}\n\n# 资料\n{BLOCK}"


def test_material_block_is_cut_once_from_plain_and_tool_loop_prompts(tmp_path):
    assert len(BLOCK) > 30000 and db._escaped(BLOCK) in PROMPTS[0]
    conn = db.migrate_database(tmp_path / "app.db")
    run = db.create_run(conn, "600309.SH", status="running")
    ids = [db.log_call(conn, run, "explore", PROMPTS[0], block=BLOCK),
           db.log_call(conn, run, "compose", COMPOSE, block=BLOCK),
           db.log_call(conn, run, "review", "你是独立复核员。", block=BLOCK)]
    rows = conn.execute("SELECT prompt, prompt_block FROM calls ORDER BY id").fetchall()
    assert [json.loads(r["prompt_block"])["escaped"] if r["prompt_block"] else None for r in rows] == [True, False, None]
    assert conn.execute("SELECT count(*) FROM prompt_blocks").fetchone()[0] == 1
    assert len(rows[1]["prompt"]) < len(COMPOSE) - len(BLOCK) + 1
    assert [db.call_prompt(conn, i) for i in ids] == [PROMPTS[0], COMPOSE, "你是独立复核员。"]
    conn.close()


def test_integrity_reports_calls_built_on_a_damaged_block(tmp_path):
    path = tmp_path / "app.db"
    conn = db.migrate_database(path)
    principal = api_keys.authenticate(conn, api_keys.create(conn, "integrity"))
    bind_empty_ledger(conn, principal, path.parent)
    run = db.create_run(conn, "600309.SH", status="running")
    first = db.log_call(conn, run, "compose", COMPOSE, block=BLOCK)
    db.log_call(conn, run, "compose", COMPOSE, block=BLOCK)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("DELETE FROM prompt_blocks")
    conn.close()
    problems, _ = integrity.check(path, tmp_path / "pdf")
    assert f"模型调用 {first}：提示无法还原（前一轮或共享块缺失）" in problems
    assert f"模型调用 {first + 1}：提示无法还原（前一轮或共享块缺失）" in problems


def test_out_of_range_block_offset_fails_in_reader_and_integrity_alike(tmp_path):
    """call_prompt and integrity share db.resolve_prompt; a damaged offset fails both instead of splicing."""
    path = tmp_path / "app.db"
    conn = db.migrate_database(path)
    principal = api_keys.authenticate(conn, api_keys.create(conn, "integrity"))
    bind_empty_ledger(conn, principal, path.parent)
    run = db.create_run(conn, "600309.SH", status="running")
    call = db.log_call(conn, run, "compose", COMPOSE, block=BLOCK)
    stored, ref = conn.execute("SELECT prompt, prompt_block FROM calls WHERE id=?", (call,)).fetchone()
    conn.execute("UPDATE calls SET prompt_block=? WHERE id=?",
                 (json.dumps(json.loads(ref) | {"at": len(stored) + 1}), call))
    conn.commit()
    with pytest.raises(ValueError, match="共享块偏移量无效"):
        db.call_prompt(conn, call)
    conn.close()
    problems, _ = integrity.check(path, tmp_path / "pdf")
    assert f"模型调用 {call}：提示无法还原（前一轮或共享块缺失）" in problems
