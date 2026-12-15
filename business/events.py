"""Local, append-only domain event log used by the pipeline view.

Events are an audit trail and UI feed — not telemetry.  They stay in the same
SQLite file, and callers that already hold a transaction can write an event in
that same commit so the business fact and its trace never disagree.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .clock import now_iso


def emit(conn: sqlite3.Connection, stage: str, kind: str, summary: str,
         *, trace_id: str | None = None, entity_type: str | None = None,
         entity_id: int | str | None = None, data: dict[str, Any] | None = None,
         commit: bool = False) -> int:
    cur = conn.execute(
        "INSERT INTO domain_events (ts, trace_id, stage, kind, summary, entity_type, entity_id, data_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now_iso(), trace_id, stage, kind, summary, entity_type,
            None if entity_id is None else str(entity_id),
            json.dumps(data or {}, ensure_ascii=False, default=str),
        ),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid)


def row_to_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    raw = item.pop("data_json", None)
    try:
        item["data"] = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        item["data"] = {}
    return item


def recent(conn: sqlite3.Connection, limit: int = 50, after_id: int = 0) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM domain_events WHERE id > ? ORDER BY id DESC LIMIT ?",
        (int(after_id), int(limit)),
    ).fetchall()
    return [row_to_dict(r) for r in rows]


def after(conn: sqlite3.Connection, after_id: int, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM domain_events WHERE id > ? ORDER BY id ASC LIMIT ?",
        (int(after_id), int(limit)),
    ).fetchall()
    return [row_to_dict(r) for r in rows]


def last_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS id FROM domain_events").fetchone()
    return int(row["id"])
