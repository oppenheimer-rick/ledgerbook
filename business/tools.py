"""Tool schemas + handlers for the ledger integration.

The loop receives read tools and *proposal* tools only.  There is deliberately
no handler here that records a payment or sends a reminder directly: those
happen after an operator approves a proposal through ``business.proposals``.
Handlers are plain callables returning JSON strings, so they plug into
``GenericAgentLoop`` without changing the controller.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Callable

from . import db, proposals, service

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "ledger_summary",
            "description": "Portfolio totals: customers, loans, billed, collected, outstanding, overdue and due-soon amounts, with balances as of the business date.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "due_installments",
            "description": "List unpaid instalments with their outstanding balances, ordered by urgency. scope=overdue for past-grace debts, scope=upcoming for due/grace items.",
            "parameters": {
                "type": "object",
                "properties": {
                    "days_ahead": {"type": "integer", "minimum": 0, "maximum": 90},
                    "scope": {"type": "string", "enum": ["all", "overdue", "upcoming"]},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "customer_ledger",
            "description": "Full ledger for one customer id: loans, instalments with paid/balance amounts and derived state, totals.",
            "parameters": {
                "type": "object",
                "properties": {"customer_id": {"type": "integer", "minimum": 1}},
                "required": ["customer_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ledger_sql",
            "description": "Run one read-only SQL SELECT against the ledger database (customers, loans, installments, payment_allocations, payments, notifications, deliveries, devices, etc.).",
            "parameters": {
                "type": "object",
                "properties": {"sql": {"type": "string"}},
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_reminder_campaign",
            "description": "Prepare a reminder campaign for approval. This sends nothing immediately; an operator must approve it. scope=overdue targets instalments past the grace period.",
            "parameters": {
                "type": "object",
                "properties": {
                    "days_ahead": {"type": "integer", "minimum": 0, "maximum": 90},
                    "scope": {"type": "string", "enum": ["all", "overdue", "upcoming"]},
                    "scheduled": {"type": "boolean", "description": "Schedule at the configured day-before trigger time instead of sending immediately."},
                    "reason": {"type": "string", "description": "Short evidence-based reason for the campaign."},
                },
                "required": ["scope"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_payment",
            "description": "Prepare a payment against a loan for approval. This records no money immediately; an operator must approve it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "loan_id": {"type": "integer", "minimum": 1},
                    "amount": {"type": "number", "exclusiveMinimum": 0},
                    "method": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["loan_id", "amount"],
            },
        },
    },
]


def build_tool_map(db_path: str | None = None, run_id: int | None = None,
                   trace_id: str | None = None) -> dict[str, Callable[[dict], Any]]:
    """Handlers bound to one SQLite file.  A connection is opened per call."""

    @contextmanager
    def conn():
        connection = db.connect(db_path)
        try:
            yield connection
        finally:
            connection.close()

    def ledger_summary(args: dict) -> str:
        with conn() as c:
            return json.dumps(service.portfolio_summary(c), indent=2)

    def due_installments(args: dict) -> str:
        days = int(args.get("days_ahead", 7))
        scope = str(args.get("scope", "all"))
        with conn() as c:
            rows = service.due_list(c, days_ahead=days, scope=scope)
        return json.dumps({"count": len(rows), "scope": scope, "rows": rows}, indent=2)

    def customer_ledger(args: dict) -> str:
        with conn() as c:
            return json.dumps(service.customer_ledger(c, int(args["customer_id"])), indent=2)

    def ledger_sql(args: dict) -> str:
        with conn() as c:
            rows = service.query(c, str(args["sql"]))
        return json.dumps({"count": len(rows), "rows": rows[:50]}, indent=2)

    def propose_reminder_campaign(args: dict) -> str:
        scope = str(args.get("scope", "overdue"))
        days = int(args.get("days_ahead", 7))
        scheduled = bool(args.get("scheduled", False))
        reason = str(args.get("reason", "")).strip()
        summary = (f"{'Schedule' if scheduled else 'Send'} {scope} payment reminders"
                   f" (next {days} days)")
        if reason:
            summary += f" — {reason}"
        with conn() as c:
            result = proposals.create_proposal(
                c, "reminder_campaign",
                {"days_ahead": days, "scope": scope, "channel": "inbox",
                 "scheduled": scheduled, "reason": reason},
                summary, run_id=run_id, trace_id=trace_id,
            )
        return json.dumps(result, indent=2)

    def propose_payment(args: dict) -> str:
        reason = str(args.get("reason", "")).strip()
        summary = f"Record payment of {args['amount']} against loan #{int(args['loan_id'])}"
        if reason:
            summary += f" — {reason}"
        with conn() as c:
            result = proposals.create_proposal(
                c, "record_payment",
                {"loan_id": int(args["loan_id"]), "amount": args["amount"],
                 "method": str(args.get("method", "upi")), "reason": reason},
                summary, run_id=run_id, trace_id=trace_id,
            )
        return json.dumps(result, indent=2)

    return {
        "ledger_summary": ledger_summary,
        "due_installments": due_installments,
        "customer_ledger": customer_ledger,
        "ledger_sql": ledger_sql,
        "propose_reminder_campaign": propose_reminder_campaign,
        "propose_payment": propose_payment,
    }


def register(target_tools: list[dict], target_map: dict[str, Callable],
             db_path: str | None = None, run_id: int | None = None,
             trace_id: str | None = None) -> int:
    """Merge the ledger tools into an existing registry (idempotent)."""
    handlers = build_tool_map(db_path, run_id=run_id, trace_id=trace_id)
    added = 0
    for spec in TOOLS:
        name = spec["function"]["name"]
        if name not in {t.get("function", {}).get("name") for t in target_tools}:
            target_tools.append(spec)
            added += 1
        target_map[name] = handlers[name]
    return added
