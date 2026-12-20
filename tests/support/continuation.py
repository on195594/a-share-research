"""Captured production/K2 reports and their database loader."""
import json
from pathlib import Path

from a_share_research import db, facts, report

RECORDS = json.loads((Path(__file__).resolve().parents[1] / "data/continuation-records.json").read_text())["records"]
BODY = {r["report"]["id"]: r["report"]["body"] for r in RECORDS}


def insert_report(conn, **fields) -> None:
    """Store a report as production does: facts by reference, coverage beside the body."""
    body = fields["body"]
    row = fields | {"body": json.dumps(facts.pack_report(conn, body), ensure_ascii=False),
                    "coverage": report.coverage(fields["period"], body.get("table") or [])}
    conn.execute(f"INSERT INTO reports({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))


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
        insert_report(conn, **{k: rep[k] for k in ("id", "code", "name", "period", "passed", "verdict", "body", "created_at")},
                      run_id=run["id"])


def stored_body(conn, row) -> dict:
    """The complete saved body of a reports row, ready to edit."""
    return facts.unpack_report(conn, json.loads(row["body"]))


def read_body(body) -> report.Report:
    return report.load_report_body(json.dumps(body, ensure_ascii=False))


def insert_captured_report(conn, run, code, name, period, passed, verdict, body):
    """Seed an existing report or excerpt without attributing today's judgment identity to it."""
    insert_report(conn, run_id=run, code=code, name=name, period=period, passed=passed, verdict=verdict, body=body,
                  created_at=db.now())
