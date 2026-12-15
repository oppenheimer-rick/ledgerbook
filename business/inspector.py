"""Read-only, allowlisted database introspection for the Book view.

The browser never sends SQL.  It asks for the schema or rows of a table from a
fixed allowlist, and the server returns paginated results.  The agent's
``ledger_sql`` tool uses a separate read-only SELECT guard.
"""
from __future__ import annotations

import sqlite3

TABLES = (
    "customers", "loans", "installments", "payments", "payment_allocations",
    "notifications", "deliveries", "delivery_attempts", "device_inbox", "devices",
    "reminder_runs", "agent_runs", "agent_steps", "action_proposals", "domain_events",
    "khata_entries", "loan_charges", "backup_imports", "mobile_users", "mobile_sessions",
)

DESCRIPTIONS = {
    "customers": ("Borrowers", "People who owe the book. Seeded contacts are fictional."),
    "loans": ("Loan accounts", "Principal, rate and term. Money is integer minor units."),
    "installments": ("Repayment schedule", "Amounts owed on due dates. No stored status column."),
    "payments": ("Money received", "Each receipt once, protected by an idempotency key."),
    "payment_allocations": ("Payment → EMI", "How each payment is applied. Balances derive from this."),
    "notifications": ("Reminder intents", "One approved message per instalment/kind/trigger day."),
    "deliveries": ("Outbox queue", "Delivery state machine with UTC scheduled_for and next_attempt_at. The worker claims only when the trigger time is reached."),
    "delivery_attempts": ("Attempt history", "Every success, failure and revalidation skip."),
    "device_inbox": ("Simulated devices", "The local channel's delivered messages."),
    "devices": ("Device identities", "Scoped bearer tokens for the simulated phone pages."),
    "reminder_runs": ("Due scans", "Each deterministic scan and how many rows it queued or scheduled."),
    "agent_runs": ("Agent jobs", "Runs of the real GenericAgentLoop, scripted or live."),
    "agent_steps": ("Loop trace", "Tool calls and results recorded by the renderer."),
    "action_proposals": ("Agent proposals", "Pending/approved/rejected actions. Approval executes."),
    "domain_events": ("Pipeline events", "Local audit trail behind the live pipeline view."),
    "khata_entries": ("Khata entries", "GhostBook khata gave/got rows, de-duplicated by source id."),
    "loan_charges": ("Loan charges", "Imported late fees/charges kept as provenance rows."),
    "backup_imports": ("Phone backup snapshots", "Raw GhostBook backup JSON plus export/import timestamps."),
    "mobile_users": ("Khata logins", "Mobile accounts created from imported parties with a phone number."),
    "mobile_sessions": ("Khata sessions", "Bearer sessions for the LedgerBook (Khata) app."),
}

GROUPS = {
    "customers": "core", "loans": "core", "installments": "core", "payments": "core",
    "payment_allocations": "core", "notifications": "pipeline", "deliveries": "pipeline",
    "delivery_attempts": "pipeline", "device_inbox": "pipeline", "devices": "pipeline",
    "reminder_runs": "pipeline", "agent_runs": "agent", "agent_steps": "agent",
    "action_proposals": "agent", "domain_events": "audit",
    "khata_entries": "core", "loan_charges": "core", "backup_imports": "core",
    "mobile_users": "core", "mobile_sessions": "core",
}


def schema(conn: sqlite3.Connection) -> dict:
    tables = []
    relationships = []
    for table in TABLES:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone():
            continue
        fk_rows = conn.execute(f'PRAGMA foreign_key_list("{table}")').fetchall()
        fk_by_col = {row["from"]: row for row in fk_rows}
        columns = []
        for col in conn.execute(f'PRAGMA table_info("{table}")').fetchall():
            fk = fk_by_col.get(col["name"])
            columns.append({
                "name": col["name"],
                "type": col["type"] or "ANY",
                "pk": bool(col["pk"]),
                "not_null": bool(col["notnull"]),
                "references": (f"{fk['table']}.{fk['to']}" if fk else None),
            })
            if fk:
                relationships.append({
                    "from_table": table, "from_column": col["name"],
                    "to_table": fk["table"], "to_column": fk["to"],
                })
        count = conn.execute(f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()["n"]
        title, description = DESCRIPTIONS.get(table, (table, ""))
        tables.append({
            "name": table, "title": title, "description": description,
            "group": GROUPS.get(table, "other"), "row_count": int(count),
            "columns": columns,
        })
    return {"tables": tables, "relationships": relationships, "allowlist": list(TABLES)}


def table_rows(conn: sqlite3.Connection, table: str, limit: int = 100,
               offset: int = 0) -> dict:
    if table not in TABLES:
        raise ValueError(f"table is not available in the inspector: {table}")
    limit = max(1, min(250, int(limit)))
    offset = max(0, int(offset))
    total = conn.execute(f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()["n"]
    rows = conn.execute(
        f'SELECT * FROM "{table}" ORDER BY rowid DESC LIMIT ? OFFSET ?', (limit, offset)
    ).fetchall()
    columns = [d[0] for d in conn.execute(f'SELECT * FROM "{table}" LIMIT 0').description or []]
    return {
        "table": table,
        "columns": columns,
        "rows": [dict(r) for r in rows],
        "total": int(total),
        "limit": limit,
        "offset": offset,
    }
