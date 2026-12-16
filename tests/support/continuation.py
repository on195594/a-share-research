"""Captured production/K2 reports and their database loader."""
import json
from pathlib import Path

from a_share_research import db, report

ROOT = Path(__file__).resolve().parents[2]
RECORDS = json.loads((ROOT / "tests/data/continuation-records.json").read_text())["records"]
BODY = {r["report"]["id"]: r["report"]["body"] for r in RECORDS}


def load(conn, *, code: str | None = None) -> None:
    for record in RECORDS:
        run, rep = record["run"], record["report"]
        if code is not None and rep["code"] != code:
            continue
        conn.execute(
            "INSERT INTO runs(id,request_id,kind,code,status,created_at,intent,replay_of,identity,request)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (run["id"], run["request_id"], run["kind"], rep["code"], run["status"], rep["created_at"],
             {18: "feedback", 32: "batch_screen"}.get(
                 run["id"], "user_question" if (run["request"] or {}).get("question") else "continuation"),
             (run["identity"] or {}).get("replay_of"),
             json.dumps(run["identity"]) if run["identity"] else None, json.dumps(run["request"], ensure_ascii=False)),
        )
        conn.execute("INSERT INTO reports(id,run_id,code,name,period,passed,verdict,body,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (rep["id"], run["id"], rep["code"], rep["name"], rep["period"], rep["passed"], rep["verdict"],
                      json.dumps(rep["body"], ensure_ascii=False), rep["created_at"]))


def read_body(body) -> report.Report:
    return report.load_report_body(json.dumps(body, ensure_ascii=False))


def insert_captured_report(conn, run, code, name, period, passed, verdict, body):
    """Seed an existing report or excerpt without attributing today's judgment identity to it."""
    conn.execute("INSERT INTO reports(run_id,code,name,period,passed,verdict,body,created_at) VALUES (?,?,?,?,?,?,?,?)",
                 (run, code, name, period, passed, verdict, json.dumps(body, ensure_ascii=False), db.now()))
