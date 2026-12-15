"""Reminder planning and the transactional outbox.

A reminder is an *intent* row in ``notifications``.  Queueing one also writes a
``deliveries`` row in the same transaction.  Nothing is marked sent here; the
worker (``business.worker``) owns delivery, retries and cancellation.

Deduplication policy: at most one reminder of a given kind per instalment per
business day per channel.  Re-running a scan or retrying a proposal therefore
never spams a customer, while the same action on a later business date can
remind again.
"""
from __future__ import annotations

import sqlite3
from datetime import date

from . import clock, events
from .channels import whatsapp_url
from .money import format_minor
from .service import due_list


def build_message(row: dict, as_of: str | None = None) -> tuple[str, str]:
    """Return (kind, body) for one due instalment using its outstanding balance."""
    amount = format_minor(int(row["amount_minor"]), row.get("currency", "INR"))
    state = row["state"]
    if state == "overdue":
        return "overdue", (
            f"Overdue: instalment #{row['seq']} of your {row['product']} loan "
            f"(#{row['loan_id']}) — {amount} was due on {row['due_date']} "
            f"({row['days_overdue']} days overdue). Please pay at the earliest."
        )
    if state == "grace":
        return "due_reminder", (
            f"Payment reminder: instalment #{row['seq']} of your {row['product']} loan "
            f"(#{row['loan_id']}) — {amount} was due on {row['due_date']} and is still "
            f"within the grace period. Please pay now to avoid an overdue mark."
        )
    if as_of:
        try:
            ref = date.fromisoformat(str(as_of)[:10])
            due = date.fromisoformat(str(row["due_date"])[:10])
            days_until = max(0, (due - ref).days)
        except ValueError:
            days_until = int(row.get("days_until_due", 0))
    else:
        days_until = int(row.get("days_until_due", 0))
    if days_until == 0:
        when = "today"
    elif days_until == 1:
        when = "tomorrow"
    else:
        when = f"in {days_until} days"
    return "due_reminder", (
        f"Heads up: instalment #{row['seq']} of your {row['product']} loan "
        f"(#{row['loan_id']}) for {amount} is due on {row['due_date']} ({when})."
    )


def _dedupe_key(row: dict, kind: str, as_of: date, channel: str) -> str:
    return f"{row['installment_id']}:{kind}:{as_of.isoformat()}:{channel}"


def preview_reminders(conn: sqlite3.Connection, days_ahead: int = 7, scope: str = "all",
                      today: date | None = None, channel: str = "inbox", *,
                      scheduled: bool = False, now: str | None = None) -> dict:
    """Compute exactly which messages a scan would create; write nothing.

    ``scheduled=True`` previews the day-before auto-schedule: each item carries
    the UTC ``scheduled_for`` trigger instant and dedupes on the trigger date
    so repeated worker ticks cannot create another reminder.  The message text
    uses the trigger day as its reference date ("tomorrow"), matching what will
    actually be sent when the trigger arrives.
    """
    today = today or clock.today(conn)
    rows = due_list(conn, days_ahead=days_ahead, today=today, scope=scope)
    items = []
    fresh = 0
    now_dt = clock.parse_iso(now) if now else clock.now_utc()
    now_iso = clock.to_iso(now_dt)
    for row in rows:
        trigger_dt = clock.scheduled_send_at(conn, row["due_date"])
        trigger_day = clock.trigger_date(conn, row["due_date"])
        if scheduled and trigger_dt > now_dt:
            message_day = trigger_day
            dedupe_day = trigger_day
        else:
            message_day = today
            dedupe_day = trigger_day if scheduled else today
        kind, body = build_message(row, message_day.isoformat())
        key = _dedupe_key(row, kind, dedupe_day, channel)
        exists = conn.execute(
            "SELECT 1 FROM notifications WHERE dedupe_key = ?", (key,)
        ).fetchone() is not None
        fresh += 0 if exists else 1
        planned_trigger = clock.to_iso(trigger_dt)
        items.append({
            "installment_id": row["installment_id"],
            "loan_id": row["loan_id"],
            "seq": row["seq"],
            "customer_id": row["customer_id"],
            "customer": row["customer"],
            "phone": row["phone"],
            "email": row["email"],
            "recipient": row["phone"] or row["email"],
            "channel": channel,
            "kind": kind,
            "body": body,
            "amount_minor": row["amount_minor"],
            "currency": row.get("currency", "INR"),
            "due_date": row["due_date"],
            "state": row["state"],
            "dedupe_key": key,
            "already_reminded": exists,
            "planned_trigger_at": planned_trigger,
            "scheduled_for": planned_trigger if scheduled else now_iso,
            "next_attempt_at": (
                planned_trigger if scheduled and trigger_dt > now_dt else now_iso
            ),
            "trigger_reached": trigger_dt <= now_dt,
            "mode": "scheduled" if scheduled else "immediate",
            "whatsapp_url": whatsapp_url(row.get("phone") or row.get("email"), body),
        })
    return {
        "as_of": today.isoformat(),
        "days_ahead": int(days_ahead),
        "scope": scope,
        "channel": channel,
        "scheduled": bool(scheduled),
        "timezone": clock.timezone_name(conn),
        "now_utc": now_iso,
        "reminder_lead_days": clock.reminder_lead_days(conn),
        "reminder_send_time": clock.reminder_send_time(conn),
        "candidates": len(items),
        "new_count": fresh,
        "already_reminded": len(items) - fresh,
        "items": items,
        "messages": [i["body"] for i in items[:5]],
        "dry_run": True,
    }


def _queue_rows_in_txn(conn: sqlite3.Connection, rows: list[dict], as_of: date,
                       channel: str, created_by: str, origin: str,
                       trace_id: str | None = None, *,
                       scheduled: bool = False, now: str | None = None,
                       dedupe_mode: str = "as_of") -> dict:
    """Insert notifications + outbox deliveries.  Caller owns the transaction.

    When ``scheduled`` is true each delivery carries an explicit UTC
    ``scheduled_for`` (about ``reminder_lead_days`` before the due date at the
    configured local send time).  ``next_attempt_at`` gates the worker until
    that instant, while ``scheduled_for`` preserves the planned trigger even if
    the worker starts late and catches up immediately.
    """
    now_iso = now or clock.now_iso()
    now_dt = clock.parse_iso(now_iso)
    created: list[dict] = []
    skipped = 0
    for row in rows:
        trigger_dt = clock.scheduled_send_at(conn, row["due_date"])
        trigger_iso = clock.to_iso(trigger_dt)
        trigger_day = clock.trigger_date(conn, row["due_date"])
        if scheduled and dedupe_mode == "trigger":
            dedupe_day = trigger_day
        elif dedupe_mode == "trigger":
            dedupe_day = trigger_day
        else:
            dedupe_day = as_of
        if scheduled and trigger_dt > now_dt:
            message_day = trigger_day
        else:
            message_day = as_of
        kind, body = build_message(row, message_day.isoformat())
        dedupe_key = _dedupe_key(row, kind, dedupe_day, channel)
        recipient = row.get("phone") or row.get("email")
        if scheduled:
            scheduled_for = trigger_iso
            next_attempt_at = trigger_iso if trigger_dt > now_dt else now_iso
        else:
            scheduled_for = now_iso
            next_attempt_at = now_iso
        cur = conn.execute(
            "INSERT OR IGNORE INTO notifications (customer_id, installment_id, kind, channel,"
            " recipient, body, state, dedupe_key, origin, created_by, created_at, approved_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)",
            (row["customer_id"], row["installment_id"], kind, channel, recipient, body,
             dedupe_key, origin, created_by, now_iso, now_iso, now_iso),
        )
        if not cur.rowcount:
            skipped += 1
            continue
        notification_id = int(cur.lastrowid)
        delivery_cur = conn.execute(
            "INSERT INTO deliveries (notification_id, channel, recipient, state,"
            " scheduled_for, next_attempt_at, created_at, updated_at)"
            " VALUES (?, ?, ?, 'queued', ?, ?, ?, ?)",
            (notification_id, channel, recipient, scheduled_for, next_attempt_at,
             now_iso, now_iso),
        )
        delivery_id = int(delivery_cur.lastrowid)
        events.emit(
            conn, "notification", "notification.queued",
            f"{kind.replace('_', ' ').title()} reminder queued for {row['customer']}",
            trace_id=trace_id, entity_type="delivery", entity_id=delivery_id,
            data={"notification_id": notification_id, "delivery_id": delivery_id,
                  "installment_id": row["installment_id"], "kind": kind,
                  "channel": channel, "amount_minor": row["amount_minor"],
                  "scheduled_for": scheduled_for, "next_attempt_at": next_attempt_at},
        )
        created.append({
            "notification_id": notification_id,
            "delivery_id": delivery_id,
            "customer_id": row["customer_id"],
            "installment_id": row["installment_id"],
            "kind": kind,
            "message": body,
            "recipient": recipient,
            "scheduled_for": scheduled_for,
            "next_attempt_at": next_attempt_at,
            "whatsapp_url": whatsapp_url(recipient, body),
        })
    if created:
        clock.touch_data(conn, origin or "reminders", now=now_iso)
    return {"created": created, "skipped_duplicate": skipped}


def _run_scan_in_txn(conn: sqlite3.Connection, days_ahead: int, scope: str,
                     today: date, channel: str, created_by: str, origin: str,
                     trace_id: str | None = None, *,
                     scheduled: bool = False, now: str | None = None,
                     dedupe_mode: str = "as_of", rows: list[dict] | None = None,
                     skip_empty: bool = False) -> dict:
    rows = list(rows) if rows is not None else due_list(
        conn, days_ahead=days_ahead, today=today, scope=scope
    )
    queued = _queue_rows_in_txn(
        conn, rows, today, channel, created_by, origin, trace_id,
        scheduled=scheduled, now=now, dedupe_mode=dedupe_mode,
    )
    created = queued["created"]
    if not created and skip_empty:
        return {
            "as_of": today.isoformat(),
            "days_ahead": int(days_ahead),
            "scope": scope,
            "channel": channel,
            "run_id": None,
            "candidates": len(rows),
            "created": 0,
            "skipped_duplicate": queued["skipped_duplicate"],
            "items": [],
            "messages": [],
            "scheduled": bool(scheduled),
            "dry_run": False,
            "skipped_empty": True,
        }
    cur = conn.execute(
        "INSERT INTO reminder_runs (as_of, days_ahead, scope, channel, candidates, created,"
        " skipped, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (today.isoformat(), int(days_ahead), scope, channel, len(rows), len(created),
         queued["skipped_duplicate"], created_by),
    )
    run_id = int(cur.lastrowid)
    events.emit(
        conn, "notification", "reminder.scan",
        f"Due scan ({scope}): {len(created)} queued, {queued['skipped_duplicate']} already reminded",
        trace_id=trace_id, entity_type="reminder_run", entity_id=run_id,
        data={"scope": scope, "as_of": today.isoformat(), "candidates": len(rows),
              "created": len(created), "skipped": queued["skipped_duplicate"],
              "created_by": created_by, "scheduled": bool(scheduled)},
    )
    return {
        "as_of": today.isoformat(),
        "days_ahead": int(days_ahead),
        "scope": scope,
        "channel": channel,
        "run_id": run_id,
        "candidates": len(rows),
        "created": len(created),
        "skipped_duplicate": queued["skipped_duplicate"],
        "items": created,
        "messages": [c["message"] for c in created][:5],
        "scheduled": bool(scheduled),
        "dry_run": False,
    }


def run_due_scan(conn: sqlite3.Connection, days_ahead: int = 7, scope: str = "all",
                 today: date | None = None, channel: str = "inbox", dry_run: bool = False,
                 created_by: str = "manual", origin: str | None = None,
                 trace_id: str | None = None, *, scheduled: bool = False,
                 now: str | None = None, dedupe_mode: str | None = None,
                 rows: list[dict] | None = None, skip_empty: bool = False) -> dict:
    """Plan (dry run) or atomically queue reminders + deliveries for a due scan.

    ``scheduled=True`` gives each delivery a day-before ``scheduled_for`` and
    dedupes on that trigger date; manual scans default to immediate delivery
    and dedupe on the business date (existing behaviour).
    """
    today = today or clock.today(conn)
    if dedupe_mode is None:
        dedupe_mode = "trigger" if scheduled else "as_of"
    if dry_run:
        preview = preview_reminders(conn, days_ahead=days_ahead, scope=scope,
                                    today=today, channel=channel,
                                    scheduled=scheduled, now=now)
        preview["skipped_duplicate"] = preview["already_reminded"]
        preview["created"] = 0
        return preview
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        result = _run_scan_in_txn(
            conn, days_ahead, scope, today, channel, created_by,
            origin or created_by, trace_id,
            scheduled=scheduled, now=now, dedupe_mode=dedupe_mode, rows=rows,
            skip_empty=skip_empty,
        )
        if owns:
            conn.commit()
        return result
    except Exception:
        if owns:
            conn.rollback()
        raise


def send_due_notifications(conn: sqlite3.Connection, days_ahead: int = 7,
                           today: date | None = None, dry_run: bool = False,
                           outbox=None) -> dict:
    """Compatibility wrapper for older CLI/REPL callers.

    ``outbox`` is accepted but ignored: delivery is now the durable ``deliveries``
    table, not a JSONL append that can disagree with the database.
    """
    return run_due_scan(conn, days_ahead=days_ahead, scope="all", today=today,
                        dry_run=dry_run, created_by="legacy-call")


def recent_notifications(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        """
        SELECT n.id, n.kind, n.body AS message, n.state, n.channel, n.origin,
               n.recipient, n.created_at, n.updated_at, c.name AS customer,
               c.id AS customer_id, c.phone, i.loan_id, i.seq, i.due_date,
               i.amount_minor, d.id AS delivery_id, d.state AS delivery_state,
               d.attempt_count, d.scheduled_for, d.next_attempt_at,
               d.delivered_at, d.last_error
        FROM notifications n
        JOIN customers c ON c.id = n.customer_id
        JOIN installments i ON i.id = n.installment_id
        LEFT JOIN deliveries d ON d.notification_id = n.id
        ORDER BY n.id DESC LIMIT ?
        """, (int(limit),)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["whatsapp_url"] = whatsapp_url(item.get("phone") or item.get("recipient"),
                                              item.get("message") or "")
        out.append(item)
    return out


def list_deliveries(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        """
        SELECT d.id, d.notification_id, d.channel, d.recipient, d.state,
               d.attempt_count, d.max_attempts, d.scheduled_for, d.next_attempt_at,
               d.claimed_by, d.delivered_at, d.last_error, d.created_at, d.updated_at,
               n.kind, n.body, n.origin, c.name AS customer, c.id AS customer_id,
               i.loan_id, i.seq
        FROM deliveries d
        JOIN notifications n ON n.id = d.notification_id
        JOIN customers c ON c.id = n.customer_id
        JOIN installments i ON i.id = n.installment_id
        ORDER BY d.id DESC LIMIT ?
        """, (int(limit),)
    ).fetchall()
    return [dict(row) for row in rows]


def latest_scan(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT * FROM reminder_runs ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None
