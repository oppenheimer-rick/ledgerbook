"""Agent proposals: the only door between the loop and a business mutation.

A proposal is stored first and changes nothing else.  Approval is a separate
deterministic command that re-reads the ledger, re-evaluates the targets and
executes through the same service functions as the UI/CLI.  An agent therefore
cannot send a message or record money by itself.
"""
from __future__ import annotations

import json
import sqlite3

from . import clock, events, notify, service
from .money import from_minor, to_minor

PROPOSAL_KINDS = {"reminder_campaign", "record_payment"}


def _loads(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _row_to_proposal(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["payload"] = _loads(item.pop("payload_json", "{}"))
    result_raw = item.pop("result_json", None)
    item["result"] = _loads(result_raw) if result_raw else None
    return item


def normalise_payload(kind: str, payload: dict) -> dict:
    if kind == "reminder_campaign":
        days_ahead = int(payload.get("days_ahead", 7))
        scope = str(payload.get("scope", "overdue"))
        channel = str(payload.get("channel", "inbox"))
        if not 0 <= days_ahead <= 90:
            raise ValueError("days_ahead must be between 0 and 90")
        if scope not in {"all", "overdue", "upcoming"}:
            raise ValueError("scope must be all, overdue or upcoming")
        if channel != "inbox":
            raise ValueError("only the local inbox channel is enabled")
        return {"days_ahead": days_ahead, "scope": scope, "channel": channel,
                "scheduled": bool(payload.get("scheduled", False)),
                "reason": str(payload.get("reason", ""))[:500]}
    if kind == "record_payment":
        loan_id = int(payload.get("loan_id", 0))
        if loan_id <= 0:
            raise ValueError("loan_id must be positive")
        amount_minor = int(payload["amount_minor"]) if "amount_minor" in payload else to_minor(payload.get("amount", 0))
        if amount_minor <= 0:
            raise ValueError("amount must be positive")
        return {"loan_id": loan_id, "amount_minor": amount_minor,
                "amount": from_minor(amount_minor),
                "method": str(payload.get("method", "upi"))[:32],
                "reason": str(payload.get("reason", ""))[:500]}
    raise ValueError(f"unknown proposal kind: {kind}")


def create_proposal(conn: sqlite3.Connection, kind: str, payload: dict, summary: str,
                    run_id: int | None = None, trace_id: str | None = None) -> dict:
    if kind not in PROPOSAL_KINDS:
        raise ValueError(f"unknown proposal kind: {kind}")
    clean = normalise_payload(kind, payload)
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO action_proposals (run_id, kind, summary, payload_json, state, created_at)"
            " VALUES (?, ?, ?, ?, 'pending', ?)",
            (run_id, kind, summary[:500], json.dumps(clean, ensure_ascii=False), clock.now_iso()),
        )
        proposal_id = int(cur.lastrowid)
        events.emit(
            conn, "agent", "proposal.created",
            f"Proposal #{proposal_id} prepared: {summary[:140]}",
            trace_id=trace_id, entity_type="proposal", entity_id=proposal_id,
            data={"proposal_id": proposal_id, "kind": kind, "run_id": run_id},
        )
        if owns:
            conn.commit()
        return {"proposal_id": proposal_id, "kind": kind, "state": "pending",
                "summary": summary, "payload": clean}
    except Exception:
        if owns:
            conn.rollback()
        raise


def get_proposal(conn: sqlite3.Connection, proposal_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM action_proposals WHERE id = ?", (int(proposal_id),)).fetchone()
    return _row_to_proposal(row) if row else None


def list_proposals(conn: sqlite3.Connection, run_id: int | None = None,
                   limit: int = 50) -> list[dict]:
    if run_id is None:
        rows = conn.execute(
            "SELECT * FROM action_proposals ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM action_proposals WHERE run_id = ? ORDER BY id DESC LIMIT ?",
            (int(run_id), int(limit)),
        ).fetchall()
    return [_row_to_proposal(r) for r in rows]


def reject_proposal(conn: sqlite3.Connection, proposal_id: int,
                    trace_id: str | None = None) -> dict:
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM action_proposals WHERE id = ?", (int(proposal_id),)).fetchone()
        if not row:
            if owns:
                conn.rollback()
            return {"error": f"no proposal {proposal_id}", "not_found": True}
        if row["state"] != "pending":
            if owns:
                conn.rollback()
            return {"error": f"proposal is already {row['state']}", "state": row["state"],
                    "conflict": True}
        now = clock.now_iso()
        conn.execute(
            "UPDATE action_proposals SET state = 'rejected', decided_at = ? WHERE id = ?",
            (now, proposal_id),
        )
        events.emit(conn, "agent", "proposal.rejected",
                    f"Proposal #{proposal_id} rejected by operator",
                    trace_id=trace_id, entity_type="proposal", entity_id=proposal_id,
                    data={"proposal_id": proposal_id})
        if owns:
            conn.commit()
        return {"proposal_id": proposal_id, "state": "rejected"}
    except Exception:
        if owns:
            conn.rollback()
        raise


def approve_proposal(conn: sqlite3.Connection, proposal_id: int,
                     decided_by: str = "operator", trace_id: str | None = None) -> dict:
    """Approve and execute one proposal atomically after revalidating the book."""
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM action_proposals WHERE id = ?", (int(proposal_id),)).fetchone()
        if not row:
            if owns:
                conn.rollback()
            return {"error": f"no proposal {proposal_id}", "not_found": True}
        if row["state"] != "pending":
            if owns:
                conn.rollback()
            return {"error": f"proposal is already {row['state']}", "state": row["state"],
                    "conflict": True}
        now = clock.now_iso()
        conn.execute(
            "UPDATE action_proposals SET state = 'executing', decided_at = ? WHERE id = ?",
            (now, proposal_id),
        )
        proposal = _row_to_proposal(row)
        payload = proposal["payload"]
        if proposal["kind"] == "reminder_campaign":
            today = clock.today(conn)
            scan = notify._run_scan_in_txn(
                conn, int(payload["days_ahead"]), payload["scope"], today,
                payload.get("channel", "inbox"), f"proposal:{proposal_id}",
                f"proposal:{proposal_id}", trace_id,
                scheduled=bool(payload.get("scheduled", False)),
                now=now, dedupe_mode="trigger" if payload.get("scheduled") else "as_of",
            )
            result = {
                "created": scan["created"], "skipped_duplicate": scan["skipped_duplicate"],
                "candidates": scan["candidates"], "run_id": scan["run_id"],
                "as_of": scan["as_of"], "scope": scan["scope"],
                "scheduled": scan.get("scheduled", False),
                "messages": scan["messages"],
            }
            state = "executed"
            error = None
        else:
            result = service._record_payment_in_txn(
                conn, int(payload["loan_id"]), int(payload["amount_minor"]),
                payload.get("method", "upi"), f"proposal:{proposal_id}",
                f"agent_proposal:{proposal_id}", proposal["summary"], trace_id,
            )
            if "error" in result:
                state = "failed"
                error = result["error"]
            else:
                state = "executed"
                error = None
        executed_at = clock.now_iso()
        conn.execute(
            "UPDATE action_proposals SET state = ?, executed_at = ?, result_json = ?, error = ?"
            " WHERE id = ?",
            (state, executed_at, json.dumps(result, ensure_ascii=False), error, proposal_id),
        )
        events.emit(
            conn, "service", "proposal.executed" if state == "executed" else "proposal.failed",
            f"Proposal #{proposal_id} ({proposal['kind']}) {state} by {decided_by}",
            trace_id=trace_id, entity_type="proposal", entity_id=proposal_id,
            data={"proposal_id": proposal_id, "kind": proposal["kind"], "state": state,
                  "result": result if state == "executed" else error},
        )
        if owns:
            if state == "executed":
                conn.commit()
            else:
                conn.commit()
        response = get_proposal(conn, proposal_id) if owns else {
            "proposal_id": proposal_id, "kind": proposal["kind"], "state": state,
            "result": result, "error": error,
        }
        return response or {"proposal_id": proposal_id, "state": state, "result": result}
    except Exception:
        if owns:
            conn.rollback()
        raise
