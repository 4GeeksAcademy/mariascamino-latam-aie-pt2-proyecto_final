"""Run traces: which nodes ran, in what order, and what each one produced.

Every run is stored as one row in a SQLite table, so traces can be queried
after the run (SQL, ``TraceStore.get/list_runs`` or the CLI below), not just
read from the console:

    uv run python -m services.agent.tracing list
    uv run python -m services.agent.tracing show <run_id>
    sqlite3 .agent_state/traces.sqlite \
      "select run_id, route, status from agent_runs order by created_at desc limit 5"

What a trace stores for the ``retrieve`` step: the source, section, chunk index and
score of each chunk, not the chunk text (that stays in Qdrant and in the
checkpoints). Coordinators are told not to type patient data in questions,
and the trace keeps the question so evals can be re-checked.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id       TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL,
    question     TEXT,
    status       TEXT NOT NULL,      -- answered | no_context | rejected | error
    route        TEXT NOT NULL,      -- node names joined with ' > '
    answer       TEXT,
    error        TEXT,
    failed_node  TEXT,
    duration_ms  REAL,
    steps        TEXT NOT NULL,      -- JSON list of {order, node, duration_ms, output}
    checkpoints  TEXT NOT NULL       -- JSON list of {step, next, checkpoint_id}
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_created ON agent_runs(created_at);
"""


def summarize_output(node: str, update: dict | None) -> dict:
    """What goes into the trace for one node's output (compact, no chunk text)."""
    update = update or {}
    out: dict[str, Any] = {}
    if "question" in update:
        out["question"] = update["question"]
    if update.get("error"):
        out["error"] = update["error"]
    if "context" in update:
        out["retrieved"] = [
            {
                "source_document": c.get("source_document"),
                "section": c.get("section"),
                "chunk_index": c.get("chunk_index"),
                "score": round(float(c.get("score", 0.0)), 4),
            }
            for c in update["context"] or []
        ]
        out["retrieved_count"] = len(out["retrieved"])
    if "answer" in update:
        out["answer"] = update["answer"]
    return out


class TraceStore:
    """SQLite-backed store of agent run traces."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)

    def save(self, trace: dict) -> None:
        row = {
            **trace,
            "steps": json.dumps(trace["steps"], ensure_ascii=False),
            "checkpoints": json.dumps(trace.get("checkpoints", []), ensure_ascii=False),
        }
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO agent_runs
                   (run_id, created_at, question, status, route, answer, error,
                    failed_node, duration_ms, steps, checkpoints)
                   VALUES (:run_id, :created_at, :question, :status, :route, :answer,
                           :error, :failed_node, :duration_ms, :steps, :checkpoints)""",
                {k: row.get(k) for k in (
                    "run_id", "created_at", "question", "status", "route", "answer", "error",
                    "failed_node", "duration_ms", "steps", "checkpoints")},
            )
            self._conn.commit()

    @staticmethod
    def _to_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["steps"] = json.loads(d["steps"])
        d["checkpoints"] = json.loads(d["checkpoints"])
        return d

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM agent_runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._to_dict(row) if row else None

    def list_runs(self, limit: int = 20, status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM agent_runs"
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY created_at DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, (*params, limit)).fetchall()
        return [self._to_dict(r) for r in rows]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _cli(argv: list[str]) -> int:
    from .graph import get_trace_store

    store = get_trace_store()
    if len(argv) >= 2 and argv[0] == "show":
        trace = store.get(argv[1])
        if trace is None:
            print(f"No run {argv[1]}")
            return 1
        print(json.dumps(trace, indent=2, ensure_ascii=False))
        return 0
    for t in store.list_runs(limit=int(argv[1]) if len(argv) > 1 else 20):
        print(f"{t['created_at']}  {t['run_id']}  {t['status']:10}  {t['route']}  | {t['question']}")
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:] or ["list"]))
