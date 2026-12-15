"""Outbox worker: claim delivery rows, revalidate, deliver, retry.

The worker is deliberately separate from HTTP request handling.  It can be
woken by the demo thread, an explicit endpoint, or a CLI drain, and the same
functions drive all three.  Delivery is at-least-once; the local inbox's
UNIQUE(delivery_id) turns that into one visible message.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from . import clock, db, events, service
from .channels import ChannelAdapter, LocalInboxAdapter, Receipt

WORKER_ID = "local-worker"
STALE_SENDING_SECONDS = 60


def _now(now: str | None = None) -> str:
    return now or clock.now_iso()


def _shift_iso(value: str, seconds: int) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed + timedelta(seconds=seconds)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def claim_next(conn: sqlite3.Connection, worker_id: str = WORKER_ID,
               now: str | None = None) -> dict | None:
    """Atomically lease one queued/failed/abandoned delivery."""
    now = _now(now)
    stale = _shift_iso(now, -STALE_SENDING_SECONDS)
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            """
            SELECT d.*, n.kind, n.body, n.installment_id, n.customer_id, n.origin,
                   c.name AS customer_name, c.email AS customer_email, c.phone AS customer_phone
            FROM deliveries d
            JOIN notifications n ON n.id = d.notification_id
            JOIN customers c ON c.id = n.customer_id
            WHERE (
                    d.state IN ('queued', 'failed') AND d.next_attempt_at <= ?
                    AND d.attempt_count < d.max_attempts
                  )
               OR (d.state = 'sending' AND d.claimed_at < ? AND d.attempt_count < d.max_attempts)
            ORDER BY d.id LIMIT 1
            """, (now, stale)
        ).fetchone()
        if not row:
            if owns:
                conn.commit()
            return None
        attempt_no = int(row["attempt_count"]) + 1
        conn.execute(
            "UPDATE deliveries SET state = 'sending', claimed_by = ?, claimed_at = ?,"
            " attempt_count = ?, updated_at = ? WHERE id = ?",
            (worker_id, now, attempt_no, now, row["id"]),
        )
        if owns:
            conn.commit()
        delivery = dict(row)
        delivery["attempt_no"] = attempt_no
        delivery["claimed_by"] = worker_id
        delivery["claimed_at"] = now
        return delivery
    except Exception:
        if owns:
            conn.rollback()
        raise


def _cancel(conn: sqlite3.Connection, delivery: dict, now: str, reason: str) -> dict:
    conn.execute(
        "UPDATE deliveries SET state = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
        (reason, now, delivery["id"]),
    )
    conn.execute(
        "UPDATE notifications SET state = 'cancelled', updated_at = ? WHERE id = ?",
        (now, delivery["notification_id"]),
    )
    conn.execute(
        "INSERT INTO delivery_attempts (delivery_id, attempt_no, outcome, detail, started_at,"
        " finished_at) VALUES (?, ?, 'skipped', ?, ?, ?)",
        (delivery["id"], delivery["attempt_no"], reason, now, now),
    )
    events.emit(
        conn, "worker", "delivery.cancelled",
        f"Reminder for {delivery['customer_name']} cancelled: {reason}",
        entity_type="delivery", entity_id=delivery["id"],
        data={"delivery_id": delivery["id"], "installment_id": delivery["installment_id"],
              "reason": reason},
    )
    conn.commit()
    return {"delivery_id": delivery["id"], "status": "cancelled", "detail": reason}


def process_one(conn: sqlite3.Connection, adapter: ChannelAdapter,
                worker_id: str = WORKER_ID, now: str | None = None) -> dict | None:
    """Claim and process one delivery.  Returns None when the queue is empty."""
    delivery = claim_next(conn, worker_id=worker_id, now=now)
    if delivery is None:
        return None
    now = _now(now)

    # Revalidate at send time: money wins over a queued reminder.
    balance = service.installment_balance(conn, delivery["installment_id"])
    if balance is None or balance["balance_minor"] <= 0:
        return _cancel(conn, delivery, now, "instalment was settled before delivery")

    notification = {"id": delivery["notification_id"], "kind": delivery["kind"],
                    "body": delivery["body"], "channel": delivery["channel"]}
    customer = {"id": delivery["customer_id"], "name": delivery["customer_name"],
                "email": delivery["customer_email"], "phone": delivery["customer_phone"]}
    try:
        receipt = adapter.send(delivery, notification, customer)
    except Exception as exc:  # adapter failure is data, not a crash
        receipt = Receipt(ok=False, detail=f"{type(exc).__name__}: {exc}")

    if receipt.ok:
        conn.execute(
            "UPDATE deliveries SET state = 'delivered', delivered_at = ?, last_error = NULL,"
            " updated_at = ? WHERE id = ?", (now, now, delivery["id"]),
        )
        conn.execute(
            "UPDATE notifications SET state = 'delivered', updated_at = ? WHERE id = ?",
            (now, delivery["notification_id"]),
        )
        conn.execute(
            "INSERT INTO delivery_attempts (delivery_id, attempt_no, outcome, detail,"
            " started_at, finished_at) VALUES (?, ?, 'success', ?, ?, ?)",
            (delivery["id"], delivery["attempt_no"], receipt.detail or "accepted", now, now),
        )
        events.emit(
            conn, "worker", "delivery.processed",
            f"Worker delivered #{delivery['id']} via {adapter.name} "
            f"to {delivery['customer_name']}",
            entity_type="delivery", entity_id=delivery["id"],
            data={"delivery_id": delivery["id"], "attempt": delivery["attempt_no"]},
        )
        events.emit(
            conn, "channel", "delivery.delivered",
            f"{delivery['kind'].replace('_', ' ').title()} accepted by {adapter.name} "
            f"for {delivery['customer_name']}",
            entity_type="delivery", entity_id=delivery["id"],
            data={"delivery_id": delivery["id"], "provider_id": receipt.provider_id,
                  "channel": adapter.name, "attempt": delivery["attempt_no"]},
        )
        clock.touch_data(conn, f"delivery:{delivery['id']}", now=now)
        conn.commit()
        return {"delivery_id": delivery["id"], "status": "delivered",
                "detail": receipt.detail, "attempt": delivery["attempt_no"]}

    attempts = int(delivery["attempt_no"])
    terminal = attempts >= int(delivery["max_attempts"])
    state = "dead" if terminal else "failed"
    next_at = _shift_iso(now, min(300, 5 * (2 ** (attempts - 1))))
    detail = (receipt.detail or "adapter rejected the message")[:500]
    conn.execute(
        "UPDATE deliveries SET state = ?, next_attempt_at = ?, last_error = ?, updated_at = ?"
        " WHERE id = ?", (state, next_at, detail, now, delivery["id"]),
    )
    conn.execute(
        "UPDATE notifications SET state = ?, updated_at = ? WHERE id = ?",
        (state, now, delivery["notification_id"]),
    )
    conn.execute(
        "INSERT INTO delivery_attempts (delivery_id, attempt_no, outcome, detail, started_at,"
        " finished_at) VALUES (?, ?, ?, ?, ?, ?)",
        (delivery["id"], attempts, "failed", detail, now, now),
    )
    events.emit(
        conn, "worker", "delivery.failed" if not terminal else "delivery.dead",
        f"Delivery #{delivery['id']} {'failed; retry scheduled' if not terminal else 'moved to dead letter'}: {detail}",
        entity_type="delivery", entity_id=delivery["id"],
        data={"delivery_id": delivery["id"], "attempt": attempts, "terminal": terminal,
              "next_attempt_at": next_at},
    )
    conn.commit()
    return {"delivery_id": delivery["id"], "status": state, "detail": detail,
            "attempt": attempts, "next_attempt_at": next_at}


def drain_worker(db_path: str | None = None, adapter: ChannelAdapter | None = None,
                 max_jobs: int = 100, worker_id: str = WORKER_ID,
                 now: str | None = None) -> list[dict]:
    """Process ready deliveries until the queue is empty or ``max_jobs`` is hit."""
    conn = db.connect(db_path)
    try:
        target = adapter or LocalInboxAdapter(db_path)
        outcomes = []
        for _ in range(max(0, int(max_jobs))):
            outcome = process_one(conn, target, worker_id=worker_id, now=now)
            if outcome is None:
                break
            outcomes.append(outcome)
        return outcomes
    finally:
        conn.close()


def ensure_auto_scan(conn: sqlite3.Connection, days_ahead: int = 7,
                     scope: str = "upcoming", today=None,
                     now: str | None = None) -> dict | None:
    """Schedule ``upcoming`` reminders at their day-before trigger instant.

    Runs cheaply on worker ticks.  Each candidate becomes a notification +
    queued delivery whose ``scheduled_for`` / ``next_attempt_at`` is the
    configured local send time ~24h before the due date (see ``business.clock``).
    Deduping on the trigger date makes repeated ticks idempotent, and
    ``skip_empty`` avoids writing empty scan rows forever.  Returns ``None``
    when auto-scheduling is disabled or nothing new needed scheduling.

    Overdue escalation stays explicit (operator/agent proposal), as before.
    """
    from . import notify

    if not clock.auto_schedule_enabled(conn):
        return None
    today = today or clock.today(conn)
    now_iso = now or clock.now_iso()
    # Cover enough horizon to see each day-before trigger even if lead_days > 1.
    horizon = max(int(days_ahead), clock.reminder_lead_days(conn) + 1)
    result = notify.run_due_scan(
        conn, days_ahead=horizon, scope=scope, today=today, created_by="auto",
        scheduled=True, now=now_iso, dedupe_mode="trigger", skip_empty=True,
    )
    return result if result.get("created") else None


AUTO_SCAN_INTERVAL_SECONDS = 5.0


def worker_loop(db_path: str | None, stop_event: threading.Event,
                interval: float = 0.25, worker_id: str = WORKER_ID) -> None:
    """Background loop used by the local server: schedule, then deliver due rows."""
    conn = db.connect(db_path)
    adapter = LocalInboxAdapter(db_path)
    last_auto_check = 0.0
    try:
        while not stop_event.is_set():
            worked = False
            try:
                now_mono = time.monotonic()
                if now_mono - last_auto_check >= AUTO_SCAN_INTERVAL_SECONDS:
                    last_auto_check = now_mono
                    ensure_auto_scan(conn)
                outcome = process_one(conn, adapter, worker_id=worker_id)
                worked = outcome is not None
            except Exception as exc:  # keep the worker alive; surface as an event
                try:
                    if conn.in_transaction:
                        conn.rollback()
                    events.emit(conn, "worker", "worker.error",
                                f"Worker tick failed: {type(exc).__name__}", data={"error": str(exc)[:300]},
                                commit=True)
                except Exception:
                    pass
            if not worked:
                stop_event.wait(interval)
    finally:
        conn.close()
