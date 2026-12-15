"""Operations the REPL and CLI share, so both stay thin and testable.

Every function here is deterministic: it touches SQLite only, never the model
server (see AGENTS.md §8).
"""
from __future__ import annotations

from datetime import date

from . import clock, db, notify, service, worker
from .money import from_minor


def dashboard(db_path: str | None = None, days_ahead: int = 7) -> dict:
    """Totals plus how much needs action in the next `days_ahead` days."""
    conn = db.connect(db_path)
    try:
        summary = service.portfolio_summary(conn, days_ahead=days_ahead)
        due = service.due_list(conn, days_ahead=days_ahead)
        summary["action_needed"] = len(due)
        summary["days_ahead"] = days_ahead
        summary["latest_scan"] = notify.latest_scan(conn)
        summary["schedule"] = clock.schedule_view(conn)
        return summary
    finally:
        conn.close()


def seed_book(customers: int = 10, loans_per_customer: int = 2,
              db_path: str | None = None, rng_seed: int = 7) -> dict:
    """Rebuild the synthetic book from scratch (explicit admin action)."""
    conn = db.reset(db_path)
    try:
        stats = db.seed(conn, customers=customers, loans_per_customer=loans_per_customer,
                        rng_seed=rng_seed)
        return stats
    finally:
        conn.close()


def send_reminders(days_ahead: int = 7, dry_run: bool = False,
                   db_path: str | None = None, scope: str = "all",
                   scheduled: bool = False) -> dict:
    """Queue reminders; when not a dry run, drain the local inbox worker."""
    conn = db.connect(db_path)
    try:
        result = notify.run_due_scan(conn, days_ahead=days_ahead, scope=scope,
                                     dry_run=dry_run, created_by="ops",
                                     scheduled=scheduled)
    finally:
        conn.close()
    if not dry_run:
        outcomes = worker.drain_worker(db_path)
        result["deliveries"] = len(outcomes)
        result["delivered"] = sum(1 for o in outcomes if o["status"] == "delivered")
    return result


def top_debtors(limit: int = 3, days_ahead: int = 30,
                db_path: str | None = None, today: date | None = None) -> list[dict]:
    """Customers ranked by overdue outstanding amount — the chase list."""
    conn = db.connect(db_path)
    try:
        rows = service.due_list(conn, days_ahead=days_ahead, today=today, scope="overdue")
    finally:
        conn.close()
    grouped: dict[int, dict] = {}
    for row in rows:
        item = grouped.setdefault(row["customer_id"], {
            "customer_id": row["customer_id"], "name": row["customer"],
            "email": row["email"], "overdue_instalments": 0,
            "overdue_minor": 0, "oldest_due": row["due_date"],
        })
        item["overdue_instalments"] += 1
        item["overdue_minor"] += int(row["amount_minor"])
        item["oldest_due"] = min(item["oldest_due"], row["due_date"])
    for item in grouped.values():
        item["overdue_amount"] = from_minor(item["overdue_minor"])
    ordered = sorted(grouped.values(), key=lambda r: r["overdue_minor"], reverse=True)
    return ordered[:limit]
