"""Run the generic loop as a traced, asynchronous agent job.

Nothing here decides what the loop does.  It only:
- creates an ``agent_runs`` row,
- passes a recording renderer + prompt + ledger/proposal tools to the same
  ``GenericAgentLoop`` built in ``business.agent``,
- persists the loop's existing tool events for the UI/SSE feed,
- saves the final message and stop reason.

The loop thread records a proposal; it never approves it.
"""
from __future__ import annotations

import json
import sqlite3

from . import clock, db, events, proposals
from .agent import build_loop
from .scripted_llm import scripted_llm

MAX_RESULT_CHARS = 12000


class RecordingRenderer:
    """Adapter between GenericAgentLoop's renderer events and the database."""

    step = 0

    def __init__(self, run_id: int, db_path: str | None = None,
                 trace_id: str | None = None):
        self.run_id = int(run_id)
        self.db_path = db_path
        self.trace_id = trace_id or f"run-{run_id}"
        self._seq = 0

    def _add_step(self, kind: str, name: str | None, args: dict | None,
                  result: str | None, ok: bool | None) -> None:
        self._seq += 1
        conn = db.connect(self.db_path)
        try:
            seq = self._seq
            cur = conn.execute(
                "INSERT INTO agent_steps (run_id, seq, type, name, args_json, result_text, ok,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (self.run_id, seq, kind, name,
                 json.dumps(args or {}, ensure_ascii=False, default=str),
                 result, None if ok is None else int(bool(ok)), clock.now_iso()),
            )
            summary = f"{kind.replace('_', ' ').title()}: {name}" if name else kind
            if kind == "tool_result":
                summary = f"{'Tool result' if ok else 'Tool error'}: {name}"
            events.emit(conn, "agent", f"agent.{kind}", summary,
                        trace_id=self.trace_id, entity_type="agent_step", entity_id=cur.lastrowid,
                        data={"run_id": self.run_id, "step": seq, "type": kind,
                              "name": name, "ok": ok})
            conn.commit()
        finally:
            conn.close()

    def handle(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "tool_call_queued":
            self._add_step("tool_call", event.get("name"), event.get("args"), None, None)
        elif kind == "tool_call_result":
            raw = str(event.get("result", ""))
            if len(raw) > MAX_RESULT_CHARS:
                raw = raw[:MAX_RESULT_CHARS] + "\n…[truncated for the trace]"
            self._add_step("tool_result", event.get("name"), event.get("args"), raw,
                           not bool(event.get("error")))
        elif kind == "error":
            self._add_step("error", None, None, str(event.get("message", "")), False)

    def stop_spinner(self) -> None:
        return None

    def __getattr__(self, _name: str):
        # stream_chat/live providers may call optional renderer helpers.
        return lambda *args, **kwargs: None


def create_agent_run(db_path: str | None, task: str, mode: str = "scripted") -> dict:
    if mode not in {"scripted", "live"}:
        raise ValueError("mode must be scripted or live")
    task = (task or "").strip()
    if not task:
        raise ValueError("task is required")
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO agent_runs (task, model_mode, state, created_at) VALUES (?, ?, 'queued', ?)",
            (task[:2000], mode, clock.now_iso()),
        )
        run_id = int(cur.lastrowid)
        events.emit(conn, "agent", "agent.run.created",
                    f"Agent run #{run_id} queued ({mode} model)",
                    trace_id=f"run-{run_id}", entity_type="agent_run", entity_id=run_id,
                    data={"run_id": run_id, "mode": mode})
        conn.commit()
        row = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def _set_run(db_path: str | None, run_id: int, **fields) -> None:
    if not fields:
        return
    conn = db.connect(db_path)
    try:
        columns = ", ".join(f"{key} = ?" for key in fields)
        conn.execute(f"UPDATE agent_runs SET {columns} WHERE id = ?",
                     (*fields.values(), int(run_id)))
        conn.commit()
    finally:
        conn.close()


def run_agent_execute(run_id: int, db_path: str | None, mode: str | None = None) -> dict | None:
    """Execute a queued run in the current thread.  Safe to call from a worker thread."""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (int(run_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    mode = mode or row["model_mode"] or "scripted"
    trace_id = f"run-{run_id}"
    _set_run(db_path, run_id, state="running")
    conn = db.connect(db_path)
    try:
        events.emit(conn, "agent", "agent.run.started",
                    f"Agent run #{run_id} started ({mode} model)", trace_id=trace_id,
                    entity_type="agent_run", entity_id=run_id,
                    data={"run_id": run_id, "mode": mode}, commit=True)
    finally:
        conn.close()

    recorder = RecordingRenderer(run_id, db_path, trace_id=trace_id)
    try:
        llm = scripted_llm() if mode == "scripted" else None
        loop = build_loop(
            row["task"], db_path=db_path, max_steps=8, verbose=False,
            llm_call=llm, run_id=run_id, trace_id=trace_id, renderer=recorder,
        )
        result = loop.run()
        state = result.status
        _set_run(
            db_path, run_id, state=state, final_message=result.final_message,
            stop_reason=result.stop_reason or result.status, steps=result.steps,
            tool_calls=result.tool_calls, error=result.error or None,
            finished_at=clock.now_iso(),
        )
    except Exception as exc:  # model/transport failures become visible run state
        state = "failed"
        _set_run(
            db_path, run_id, state=state, error=f"{type(exc).__name__}: {str(exc)[:500]}",
            stop_reason="exception", finished_at=clock.now_iso(),
        )
    conn = db.connect(db_path)
    try:
        events.emit(conn, "agent", "agent.run.finished" if state == "complete" else "agent.run.stopped",
                    f"Agent run #{run_id} {state}", trace_id=trace_id,
                    entity_type="agent_run", entity_id=run_id,
                    data={"run_id": run_id, "state": state}, commit=True)
    finally:
        conn.close()
    conn = db.connect(db_path)
    try:
        return get_agent_run(conn, run_id)
    finally:
        conn.close()


def get_agent_run(conn: sqlite3.Connection, run_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (int(run_id),)).fetchone()
    if not row:
        return None
    item = dict(row)
    steps = conn.execute(
        "SELECT id, seq, type, name, args_json, result_text, ok, created_at"
        " FROM agent_steps WHERE run_id = ? ORDER BY seq, id", (int(run_id),)
    ).fetchall()
    parsed_steps = []
    for step in steps:
        step_item = dict(step)
        try:
            step_item["args"] = json.loads(step_item.pop("args_json") or "{}")
        except ValueError:
            step_item["args"] = {}
        step_item["ok"] = None if step_item["ok"] is None else bool(step_item["ok"])
        parsed_steps.append(step_item)
    item["steps_log"] = parsed_steps
    item["proposals"] = proposals.list_proposals(conn, run_id=run_id)
    return item


def list_agent_runs(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT id, task, model_mode, state, final_message, stop_reason, steps, tool_calls,"
        " error, created_at, finished_at FROM agent_runs ORDER BY id DESC LIMIT ?", (int(limit),)
    ).fetchall()
    return [dict(r) for r in rows]
