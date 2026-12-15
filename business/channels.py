"""Delivery channel adapters.

An adapter only has to do one thing: accept a claimed delivery and return a
receipt.  Retries, state transitions, cancellation and audit live in the
worker.  The default ``LocalInboxAdapter`` writes to the simulated device
inbox in the same SQLite book; an SMS/WhatsApp/push adapter can implement the
same ``send`` signature later without touching the ledger.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

from . import clock, db, events


def whatsapp_url(phone: str | None, body: str) -> str:
    """Return a click-to-chat handoff link with the message pre-filled.

    Businesses use a provider API (Meta Cloud API or a BSP such as Twilio) for
    fully automated sends.  Without credentials, ``wa.me`` is the honest
    immediate path: it opens WhatsApp with the text ready and the operator or
    customer presses send.  Fictional 555 numbers fall back to the contact
    chooser instead of pretending to be a real WhatsApp account.
    """
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    text = quote(str(body or ""), safe="")
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        digits = "91" + digits
    if len(digits) >= 11:
        return f"https://wa.me/{digits}?text={text}"
    return f"https://wa.me/?text={text}"


@dataclass
class Receipt:
    ok: bool
    provider_id: str | None = None
    detail: str = ""


class ChannelAdapter(Protocol):
    name: str

    def send(self, delivery: dict, notification: dict, customer: dict) -> Receipt:
        ...


class LocalInboxAdapter:
    """Deliver into ``device_inbox`` — idempotent on ``delivery_id``."""

    name = "inbox"

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path

    def send(self, delivery: dict, notification: dict, customer: dict) -> Receipt:
        conn = db.connect(self.db_path)
        try:
            stamp = clock.now_iso()
            cur = conn.execute(
                "INSERT OR IGNORE INTO device_inbox (delivery_id, customer_id, notification_id,"
                " body, kind, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (delivery["id"], customer["id"], notification["id"],
                 notification["body"], notification["kind"], stamp),
            )
            if cur.rowcount:
                events.emit(
                    conn, "device", "device.message",
                    f"Message delivered to {customer['name']}'s simulated device",
                    trace_id=delivery.get("trace_id"),
                    entity_type="device_inbox", entity_id=cur.lastrowid,
                    data={"delivery_id": delivery["id"], "customer_id": customer["id"],
                          "kind": notification["kind"]},
                )
            if cur.rowcount:
                clock.touch_data(conn, f"device_inbox:{cur.lastrowid}", now=stamp)
            conn.commit()
            inbox_id = conn.execute(
                "SELECT id FROM device_inbox WHERE delivery_id = ?", (delivery["id"],)
            ).fetchone()["id"]
            return Receipt(ok=True, provider_id=f"inbox:{inbox_id}", detail="Local device inbox")
        finally:
            conn.close()
