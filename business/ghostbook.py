"""GhostBook 2.5 owner app domain rules.

The original GhostBook 2.0 app was a single-page offline ledger stored in the
phone's localStorage.  This module rebuilds its business rules on LedgerBook's
SQLite ledger: parties (khata customers/suppliers), khata entries, loans with
GhostBook-compatible schedules, FIFO payments, late fees, settlement, reports,
settings, backup/restore and CSV export.

Money is integer paise everywhere.  Stored rows are small facts; balances,
overdue amounts, interest earned and loan state are derived on every read from
those facts plus the business date.
"""
from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import math
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from . import clock, db, events, importer, mobile, service
from .money import bps_to_pct, pct_to_bps, to_minor
from .phone import normalize_phone
from .schedule import (
    annual_rate_pct,
    compute_schedule,
    flat_to_reducing,
    js_round,
)


class GhostBookError(ValueError):
    """A user-facing validation error (HTTP 400)."""


class NotFound(LookupError):
    """A requested row does not exist (HTTP 404)."""


SETTINGS_KEY = "ghostbook25_settings"
PIN_KEY = "ghostbook25_pin_hash"
METHODS = ("Cash", "UPI", "Bank", "Cheque")
DEFAULT_SETTINGS = {
    "business": "My Business",
    "upi": "",
    "remind": True,
    "remindAt": "09:00",
    "tplLoan": "",
    "tplKhata": "",
}


@contextmanager
def _txn(conn: sqlite3.Connection):
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield owns
        if owns:
            conn.commit()
    except Exception:
        if owns:
            conn.rollback()
        raise


def _today(conn: sqlite3.Connection) -> date:
    return clock.today(conn)


def _now() -> str:
    return clock.now_iso()


# ── formatting helpers (match GhostBook's WhatsApp/statement text) ─────────
def _rupees(minor: int) -> str:
    value = abs(int(minor)) / 100.0
    whole = int(math.floor(value + 1e-9))
    paise = int(round((value - whole) * 100))
    text = str(whole)
    if len(text) > 3:
        last = text[-3:]
        rest = text[:-3]
        groups = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        text = ",".join(groups) + "," + last
    if paise:
        return f"₹{text}.{paise:02d}"
    return f"₹{text}"


def _fmt_date(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        day = date.fromisoformat(str(iso)[:10])
    except ValueError:
        return str(iso)
    return f"{day.day} {calendar.month_abbr[day.month]} {day.year}"


def _rel_day(iso: str, today: date) -> str:
    delta = (date.fromisoformat(iso[:10]) - today).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta == -1:
        return "yesterday"
    return f"in {delta} days" if delta > 0 else f"{-delta} days ago"


def _plural(count: int, word: str, plural_word: str | None = None) -> str:
    return f"{count} {word if count == 1 else (plural_word or word + 's')}"


def _fill(template: str, values: dict) -> str:
    def repl(match):
        key = match.group(1)
        return str(values[key]) if values.get(key) is not None else match.group(0)

    return re.sub(r"\{(\w+)\}", repl, template)


def _iso_date(value, field: str = "date") -> str:
    if value is None or str(value).strip() == "":
        raise GhostBookError(f"{field} is required")
    try:
        return date.fromisoformat(str(value).strip()[:10]).isoformat()
    except ValueError:
        raise GhostBookError(f"{field} must be YYYY-MM-DD") from None


def _parse_minor(value, field: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or value is None or value == "":
        raise GhostBookError(f"{field} is required")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise GhostBookError(f"{field} must be a number") from None
    if not math.isfinite(number):
        raise GhostBookError(f"{field} must be a number")
    if abs(number - round(number)) > 1e-6:
        raise GhostBookError(f"{field} must be integer paise")
    number = int(round(number))
    if number < 0 or (number == 0 and not allow_zero):
        raise GhostBookError(f"{field} must be {'zero or ' if allow_zero else ''}positive")
    if number > 99_999_999_999:
        raise GhostBookError(f"{field} is too large")
    return number


def _json_load(raw) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_dump(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


# ── settings / PIN ─────────────────────────────────────────────────────────
def _settings_raw(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (SETTINGS_KEY,)).fetchone()
    settings = dict(DEFAULT_SETTINGS)
    if row:
        stored = _json_load(row["value"])
        for key in settings:
            if key in stored:
                settings[key] = stored[key]
    else:
        legacy_business = clock.get_setting(conn, "ghostbook_business")
        if legacy_business:
            settings["business"] = legacy_business
    return settings


def get_settings(conn: sqlite3.Connection) -> dict:
    settings = _settings_raw(conn)
    pin_hash = clock.get_setting(conn, PIN_KEY)
    return {
        **settings,
        "has_pin": bool(pin_hash),
        "methods": list(METHODS),
    }


def update_settings(conn: sqlite3.Connection, payload: dict) -> dict:
    with _txn(conn):
        settings = _settings_raw(conn)
        if "business" in payload and payload["business"] is not None:
            business = str(payload["business"]).strip()[:120]
            settings["business"] = business or "My Business"
        if "upi" in payload and payload["upi"] is not None:
            settings["upi"] = str(payload["upi"]).strip()[:120]
        if "remind" in payload and payload["remind"] is not None:
            settings["remind"] = bool(payload["remind"])
        if "remindAt" in payload and payload["remindAt"] is not None:
            value = str(payload["remindAt"]).strip()
            if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", value):
                raise GhostBookError("remindAt must be HH:MM")
            settings["remindAt"] = value
        if "tplLoan" in payload and payload["tplLoan"] is not None:
            settings["tplLoan"] = str(payload["tplLoan"]).strip()[:2000]
        if "tplKhata" in payload and payload["tplKhata"] is not None:
            settings["tplKhata"] = str(payload["tplKhata"]).strip()[:2000]
        clock.set_setting(conn, SETTINGS_KEY, json.dumps(settings, ensure_ascii=False, sort_keys=True))
        events.emit(
            conn, "api", "ghostbook.settings",
            f"Business settings updated ({settings['business']})",
            entity_type="settings", data={"business": settings["business"]},
        )
    return get_settings(conn)


def _hash_pin(pin: str) -> str:
    return hashlib.sha256(("ghostbook:" + pin).encode("utf-8")).hexdigest()


def set_pin(conn: sqlite3.Connection, pin: str | None) -> dict:
    with _txn(conn):
        if pin in (None, ""):
            conn.execute("DELETE FROM meta WHERE key = ?", (PIN_KEY,))
            events.emit(conn, "api", "ghostbook.pin", "App lock PIN removed",
                        entity_type="settings")
        else:
            clean = str(pin).strip()
            if not re.match(r"^\d{4}$", clean):
                raise GhostBookError("PIN must be exactly 4 digits")
            clock.set_setting(conn, PIN_KEY, _hash_pin(clean))
            events.emit(conn, "api", "ghostbook.pin", "App lock PIN set",
                        entity_type="settings")
    return get_settings(conn)


def verify_pin(conn: sqlite3.Connection, pin: str) -> bool:
    expected = clock.get_setting(conn, PIN_KEY)
    if not expected:
        return True
    return secrets.compare_digest(expected, _hash_pin(str(pin or "").strip()))


# ── parties (khata customers / suppliers) ──────────────────────────────────
def _unique_party_email(conn: sqlite3.Connection) -> str:
    while True:
        email = f"owner.{secrets.token_hex(6)}@ghostbook.local"
        if not conn.execute("SELECT 1 FROM customers WHERE email = ?", (email,)).fetchone():
            return email


def _party_row(conn: sqlite3.Connection, party_id: int):
    row = conn.execute(
        "SELECT id, name, email, phone, address, party_type, phone_normalized,"
        " source, source_id, created_at FROM customers WHERE id = ?",
        (int(party_id),),
    ).fetchone()
    if not row:
        raise NotFound(f"no customer {party_id}")
    return row


def _party_balance(conn: sqlite3.Connection, party_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN kind = 'gave' THEN amount_minor"
        " ELSE -amount_minor END), 0) AS bal FROM khata_entries WHERE customer_id = ?",
        (int(party_id),),
    ).fetchone()
    return int(row["bal"])


def _party_brief(row) -> dict:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "phone": row["phone"],
        "address": row["address"],
        "type": row["party_type"] or "customer",
    }


def _entry_dict(row, running: int | None = None) -> dict:
    item = {
        "id": int(row["id"]),
        "party_id": int(row["customer_id"]),
        "kind": row["kind"],
        "amount_minor": int(row["amount_minor"]),
        "note": row["note"] or "",
        "date": row["entry_date"],
        "created_at": row["created_at"],
    }
    if running is not None:
        item["running_balance_minor"] = int(running)
    return item


def _party_summary(row, balance_minor: int, entries_count: int,
                   loans_count: int, active_loans: int, last_activity: str | None) -> dict:
    if balance_minor > 0:
        label, cls = "You'll get", "get"
    elif balance_minor < 0:
        label, cls = "You'll give", "give"
    else:
        label, cls = "Settled", ""
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "phone": row["phone"] or "",
        "address": row["address"] or "",
        "type": row["party_type"] or "customer",
        "balance_minor": int(balance_minor),
        "balance": int(balance_minor) / 100.0,
        "balance_label": label,
        "balance_class": cls,
        "entries_count": int(entries_count),
        "loans_count": int(loans_count),
        "active_loans_count": int(active_loans),
        "last_activity": last_activity,
        "created_at": row["created_at"],
    }


def list_parties(conn: sqlite3.Connection, party_type: str | None = None,
                 q: str | None = None) -> dict:
    if party_type not in (None, "", "all", "customer", "supplier"):
        raise GhostBookError("type must be customer or supplier")
    rows = conn.execute(
        "SELECT c.id, c.name, c.phone, c.address, c.party_type, c.created_at,"
        " COALESCE((SELECT SUM(CASE WHEN kind='gave' THEN amount_minor"
        "   ELSE -amount_minor END) FROM khata_entries e WHERE e.customer_id = c.id), 0)"
        "   AS balance_minor,"
        " (SELECT COUNT(*) FROM khata_entries e WHERE e.customer_id = c.id) AS entries_count,"
        " (SELECT COUNT(*) FROM loans l WHERE l.customer_id = c.id) AS loans_count,"
        " (SELECT COUNT(*) FROM loans l WHERE l.customer_id = c.id"
        "   AND l.status != 'closed') AS active_loans,"
        " (SELECT MAX(e.entry_date) FROM khata_entries e WHERE e.customer_id = c.id)"
        "   AS last_entry_date,"
        " (SELECT MAX(l.start_date) FROM loans l WHERE l.customer_id = c.id) AS last_loan_date,"
        " (SELECT MAX(COALESCE(p.paid_on, substr(p.paid_at, 1, 10)))"
        "   FROM payments p JOIN loans l ON l.id = p.loan_id"
        "   WHERE l.customer_id = c.id) AS last_payment_date"
        " FROM customers c ORDER BY c.name COLLATE NOCASE, c.id"
    ).fetchall()
    search = (q or "").strip().lower()
    out = []
    for row in rows:
        if party_type in ("customer", "supplier") and (row["party_type"] or "customer") != party_type:
            continue
        if search:
            hay = f"{row['name'] or ''} {row['phone'] or ''}".lower()
            if search not in hay:
                continue
        candidates = [row["created_at"][:10] if row["created_at"] else None,
                      row["last_entry_date"], row["last_loan_date"], row["last_payment_date"]]
        last_activity = max([c for c in candidates if c], default=None)
        out.append(_party_summary(
            row, row["balance_minor"], row["entries_count"], row["loans_count"],
            row["active_loans"], last_activity,
        ))
    out.sort(key=lambda item: (item["last_activity"] or "", item["name"].lower()), reverse=True)
    get_total = sum(p["balance_minor"] for p in out if p["balance_minor"] > 0)
    give_total = sum(-p["balance_minor"] for p in out if p["balance_minor"] < 0)
    return {
        "rows": out,
        "count": len(out),
        "type": party_type or "all",
        "summary": {
            "get_minor": get_total,
            "give_minor": give_total,
            "get": get_total / 100.0,
            "give": give_total / 100.0,
        },
    }


def _normalize_guarantor(value, name=None, phone=None) -> dict | None:
    if isinstance(value, dict):
        name = value.get("name", name)
        phone = value.get("phone", phone)
    clean_name = str(name or "").strip()[:120]
    clean_phone = str(phone or "").strip()[:40]
    if not clean_name and not clean_phone:
        return None
    return {"name": clean_name, "phone": clean_phone}


def create_party(conn: sqlite3.Connection, payload: dict) -> dict:
    name = str(payload.get("name") or "").strip()[:120]
    if not name:
        raise GhostBookError("name is required")
    party_type = str(payload.get("type") or "customer").strip().lower()
    if party_type not in {"customer", "supplier"}:
        raise GhostBookError("type must be customer or supplier")
    phone = str(payload.get("phone") or "").strip()[:40] or None
    address = str(payload.get("address") or "").strip()[:240] or None
    normalized = normalize_phone(phone) or None
    opening = payload.get("opening_minor")
    opening_minor = 0
    if opening not in (None, "", 0, "0"):
        opening_minor = _parse_minor(opening, "opening_minor", allow_zero=True)
    opening_kind = str(payload.get("opening_kind") or "gave").strip().lower()
    if opening_kind not in {"gave", "got"}:
        raise GhostBookError("opening_kind must be gave or got")
    date_value = payload.get("date")
    entry_date = _iso_date(date_value, "date") if date_value else _today(conn).isoformat()

    with _txn(conn):
        now = _now()
        cur = conn.execute(
            "INSERT INTO customers (name, email, phone, party_type, address,"
            " phone_normalized, source, created_at) VALUES (?, ?, ?, ?, ?, ?, 'local', ?)",
            (name, _unique_party_email(conn), phone, party_type, address, normalized, now),
        )
        party_id = int(cur.lastrowid)
        if opening_minor > 0:
            conn.execute(
                "INSERT INTO khata_entries (customer_id, kind, amount_minor, note,"
                " entry_date, source, created_at) VALUES (?, ?, ?, 'Opening balance', ?,"
                " 'owner', ?)",
                (party_id, opening_kind, opening_minor, entry_date, now),
            )
        if phone:
            mobile.ensure_user(conn, party_id)
        events.emit(
            conn, "api", "ghostbook.party.created",
            f"Added {party_type} {name}", entity_type="customer", entity_id=party_id,
            data={"type": party_type, "opening_minor": opening_minor},
        )
    return get_party(conn, party_id)


def get_party(conn: sqlite3.Connection, party_id: int) -> dict:
    row = _party_row(conn, party_id)
    entry_rows = conn.execute(
        "SELECT * FROM khata_entries WHERE customer_id = ?"
        " ORDER BY entry_date ASC, id ASC", (int(party_id),)
    ).fetchall()
    running = 0
    entries = []
    for entry in entry_rows:
        running += int(entry["amount_minor"]) if entry["kind"] == "gave" else -int(entry["amount_minor"])
        entries.append(_entry_dict(entry, running))
    entries.reverse()  # newest first, matching GhostBook's account screen
    balance = _party_balance(conn, party_id)
    loans = list_loans(conn, filter_key="all", customer_id=int(party_id))["rows"]
    settings = _settings_raw(conn)
    summary = _party_summary(
        row, balance, len(entry_rows), len(loans),
        sum(1 for l in loans if l["status"] != "closed"),
        max([e["date"] for e in entries] or [None]) or row["created_at"][:10],
    )
    return {
        "party": summary,
        "id": int(row["id"]),
        "name": row["name"],
        "phone": row["phone"] or "",
        "address": row["address"] or "",
        "type": row["party_type"] or "customer",
        "balance_minor": balance,
        "balance": balance / 100.0,
        "entries": entries,
        "loans": loans,
        "message": _khata_message(row, balance, settings),
        "statement": _party_statement(row, entry_rows, balance, settings),
    }


def update_party(conn: sqlite3.Connection, party_id: int, payload: dict) -> dict:
    with _txn(conn):
        row = _party_row(conn, party_id)
        name = row["name"]
        phone = row["phone"]
        address = row["address"]
        party_type = row["party_type"] or "customer"
        if "name" in payload and payload["name"] is not None:
            name = str(payload["name"]).strip()[:120]
            if not name:
                raise GhostBookError("name is required")
        if "phone" in payload:
            phone = str(payload["phone"] or "").strip()[:40] or None
        if "address" in payload:
            address = str(payload["address"] or "").strip()[:240] or None
        if "type" in payload and payload["type"] is not None:
            party_type = str(payload["type"]).strip().lower()
            if party_type not in {"customer", "supplier"}:
                raise GhostBookError("type must be customer or supplier")
        normalized = normalize_phone(phone) or None
        conn.execute(
            "UPDATE customers SET name = ?, phone = ?, address = ?, party_type = ?,"
            " phone_normalized = ? WHERE id = ?",
            (name, phone, address, party_type, normalized, int(party_id)),
        )
        if phone:
            mobile.ensure_user(conn, int(party_id))
        events.emit(
            conn, "api", "ghostbook.party.updated",
            f"Updated {party_type} {name}", entity_type="customer", entity_id=int(party_id),
        )
    return get_party(conn, party_id)


def _delete_loan_rows(conn: sqlite3.Connection, loan_id: int) -> None:
    inst_ids = [int(r["id"]) for r in conn.execute(
        "SELECT id FROM installments WHERE loan_id = ?", (int(loan_id),)
    ).fetchall()]
    notif_ids: list[int] = []
    if inst_ids:
        marks = ",".join("?" for _ in inst_ids)
        notif_ids = [int(r["id"]) for r in conn.execute(
            f"SELECT id FROM notifications WHERE installment_id IN ({marks})", inst_ids
        ).fetchall()]
    if notif_ids:
        nmarks = ",".join("?" for _ in notif_ids)
        del_ids = [int(r["id"]) for r in conn.execute(
            f"SELECT id FROM deliveries WHERE notification_id IN ({nmarks})", notif_ids
        ).fetchall()]
        if del_ids:
            dmarks = ",".join("?" for _ in del_ids)
            conn.execute(f"DELETE FROM delivery_attempts WHERE delivery_id IN ({dmarks})", del_ids)
        conn.execute(f"DELETE FROM device_inbox WHERE notification_id IN ({nmarks})", notif_ids)
        conn.execute(f"DELETE FROM deliveries WHERE notification_id IN ({nmarks})", notif_ids)
        conn.execute(f"DELETE FROM notifications WHERE id IN ({nmarks})", notif_ids)
    conn.execute(
        "DELETE FROM payment_allocations WHERE payment_id IN"
        " (SELECT id FROM payments WHERE loan_id = ?)", (int(loan_id),)
    )
    if inst_ids:
        marks = ",".join("?" for _ in inst_ids)
        conn.execute(f"DELETE FROM payment_allocations WHERE installment_id IN ({marks})", inst_ids)
    conn.execute("DELETE FROM payments WHERE loan_id = ?", (int(loan_id),))
    conn.execute("DELETE FROM loan_charges WHERE loan_id = ?", (int(loan_id),))
    conn.execute("DELETE FROM installments WHERE loan_id = ?", (int(loan_id),))
    conn.execute("DELETE FROM loans WHERE id = ?", (int(loan_id),))


def delete_party(conn: sqlite3.Connection, party_id: int) -> dict:
    with _txn(conn):
        row = _party_row(conn, party_id)
        loan_ids = [int(r["id"]) for r in conn.execute(
            "SELECT id FROM loans WHERE customer_id = ?", (int(party_id),)
        ).fetchall()]
        for loan_id in loan_ids:
            _delete_loan_rows(conn, loan_id)
        conn.execute("DELETE FROM device_inbox WHERE customer_id = ?", (int(party_id),))
        notif_ids = [int(r["id"]) for r in conn.execute(
            "SELECT id FROM notifications WHERE customer_id = ?", (int(party_id),)
        ).fetchall()]
        if notif_ids:
            marks = ",".join("?" for _ in notif_ids)
            delivery_ids = [int(r["id"]) for r in conn.execute(
                f"SELECT id FROM deliveries WHERE notification_id IN ({marks})", notif_ids
            ).fetchall()]
            if delivery_ids:
                dmarks = ",".join("?" for _ in delivery_ids)
                conn.execute(
                    f"DELETE FROM delivery_attempts WHERE delivery_id IN ({dmarks})",
                    delivery_ids,
                )
            conn.execute(
                f"DELETE FROM deliveries WHERE notification_id IN ({marks})", notif_ids
            )
            conn.execute(f"DELETE FROM notifications WHERE id IN ({marks})", notif_ids)
        conn.execute("DELETE FROM devices WHERE customer_id = ?", (int(party_id),))
        conn.execute(
            "DELETE FROM mobile_sessions WHERE user_id IN"
            " (SELECT id FROM mobile_users WHERE customer_id = ?)", (int(party_id),)
        )
        conn.execute("DELETE FROM mobile_users WHERE customer_id = ?", (int(party_id),))
        conn.execute("DELETE FROM khata_entries WHERE customer_id = ?", (int(party_id),))
        conn.execute("DELETE FROM customers WHERE id = ?", (int(party_id),))
        events.emit(
            conn, "api", "ghostbook.party.deleted",
            f"Deleted {row['name']} with {len(loan_ids)} loan(s)",
            entity_type="customer", entity_id=int(party_id),
        )
    return {"deleted": True, "party_id": int(party_id), "loans_deleted": len(loan_ids)}


# ── khata entries ──────────────────────────────────────────────────────────
def _entry_row(conn: sqlite3.Connection, entry_id: int):
    row = conn.execute("SELECT * FROM khata_entries WHERE id = ?", (int(entry_id),)).fetchone()
    if not row:
        raise NotFound(f"no khata entry {entry_id}")
    return row


def create_entry(conn: sqlite3.Connection, party_id: int, payload: dict) -> dict:
    _party_row(conn, party_id)
    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in {"gave", "got"}:
        raise GhostBookError("kind must be gave or got")
    amount = _parse_minor(payload.get("amount_minor"), "amount_minor")
    note = str(payload.get("note") or "").strip()[:240] or None
    entry_date = _iso_date(payload.get("date") or _today(conn).isoformat(), "date")
    with _txn(conn):
        now = _now()
        cur = conn.execute(
            "INSERT INTO khata_entries (customer_id, kind, amount_minor, note, entry_date,"
            " source, created_at) VALUES (?, ?, ?, ?, ?, 'owner', ?)",
            (int(party_id), kind, amount, note, entry_date, now),
        )
        entry_id = int(cur.lastrowid)
        events.emit(
            conn, "api", "ghostbook.entry.created",
            f"Khata {kind} {_rupees(amount)} for customer #{party_id}",
            entity_type="khata_entry", entity_id=entry_id,
        )
    return _entry_dict(_entry_row(conn, entry_id))


def update_entry(conn: sqlite3.Connection, entry_id: int, payload: dict) -> dict:
    with _txn(conn):
        row = _entry_row(conn, entry_id)
        kind = row["kind"]
        amount = int(row["amount_minor"])
        note = row["note"]
        entry_date = row["entry_date"]
        if "kind" in payload and payload["kind"] is not None:
            kind = str(payload["kind"]).strip().lower()
            if kind not in {"gave", "got"}:
                raise GhostBookError("kind must be gave or got")
        if "amount_minor" in payload and payload["amount_minor"] is not None:
            amount = _parse_minor(payload["amount_minor"], "amount_minor")
        if "note" in payload and payload["note"] is not None:
            note = str(payload["note"]).strip()[:240] or None
        if "date" in payload and payload["date"] is not None:
            entry_date = _iso_date(payload["date"], "date")
        conn.execute(
            "UPDATE khata_entries SET kind = ?, amount_minor = ?, note = ?, entry_date = ?"
            " WHERE id = ?",
            (kind, amount, note, entry_date, int(entry_id)),
        )
        events.emit(
            conn, "api", "ghostbook.entry.updated",
            f"Updated khata entry #{entry_id}",
            entity_type="khata_entry", entity_id=int(entry_id),
        )
    return _entry_dict(_entry_row(conn, entry_id))


def delete_entry(conn: sqlite3.Connection, entry_id: int) -> dict:
    with _txn(conn):
        row = _entry_row(conn, entry_id)
        conn.execute("DELETE FROM khata_entries WHERE id = ?", (int(entry_id),))
        events.emit(
            conn, "api", "ghostbook.entry.deleted",
            f"Deleted khata entry #{entry_id}",
            entity_type="khata_entry", entity_id=int(entry_id),
        )
    return {"deleted": True, "entry_id": int(entry_id),
            "party_id": int(row["customer_id"])}


# ── loans: schedule, state, CRUD ───────────────────────────────────────────
def _loan_row(conn: sqlite3.Connection, loan_id: int):
    row = conn.execute(
        "SELECT l.*, c.name AS borrower_name, c.phone AS borrower_phone,"
        " c.address AS borrower_address, c.party_type AS borrower_type"
        " FROM loans l JOIN customers c ON c.id = l.customer_id WHERE l.id = ?",
        (int(loan_id),),
    ).fetchone()
    if not row:
        raise NotFound(f"no loan {loan_id}")
    return row


def _loan_terms(row, meta: dict) -> dict:
    rate_type = str(meta.get("rateType") or "").strip().lower()
    if rate_type not in {"flat", "reducing", "none"}:
        rate_type = "flat" if int(row["annual_rate_bps"] or 0) > 0 else "none"
    rate = meta.get("rate")
    rate_unit = str(meta.get("rateUnit") or "month").strip().lower()
    if rate is None:
        if rate_type == "none":
            rate = 0
        else:
            rate = bps_to_pct(row["annual_rate_bps"])
            if rate_unit == "month":
                rate = round(rate / 12.0, 4)
    try:
        rate = float(rate or 0)
    except (TypeError, ValueError):
        rate = 0.0
    rate_unit = rate_unit if rate_unit in {"month", "year"} else "month"
    freq = str(meta.get("freq") or "monthly").strip().lower()
    if freq not in {"monthly", "weekly", "daily"}:
        freq = "monthly"
    try:
        count = int(meta.get("count") or row["term_months"] or 0)
    except (TypeError, ValueError):
        count = int(row["term_months"] or 0)
    guarantor = meta.get("guarantor")
    if not isinstance(guarantor, dict):
        guarantor = None
    else:
        clean_g = _normalize_guarantor(guarantor)
        guarantor = clean_g if clean_g else None
    return {
        "rate_type": rate_type,
        "rate": rate,
        "rate_unit": rate_unit,
        "freq": freq,
        "count": count,
        "skip_sundays": bool(meta.get("skipSun")),
        "fee_minor": int(row["fee_minor"] or 0),
        "late_fee_minor": int(row["late_fee_minor"] or 0),
        "guarantor": guarantor,
        "collateral": str(meta.get("collateral") or ""),
        "notes": str(meta.get("notes") or ""),
        "loan_date": meta.get("date") or row["start_date"],
        "start_date": meta.get("start") or row["start_date"],
    }


def _loan_schedule_rows(conn: sqlite3.Connection, loan_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, seq, due_date, amount_minor, principal_minor, interest_minor"
        " FROM installments WHERE loan_id = ? ORDER BY seq", (int(loan_id),)
    ).fetchall()
    return [{
        "installment_id": int(r["id"]),
        "seq": int(r["seq"]),
        "due_date": r["due_date"],
        "amount_minor": int(r["amount_minor"]),
        "principal_minor": int(r["principal_minor"] or 0),
        "interest_minor": int(r["interest_minor"] or 0),
    } for r in rows]


def _loan_payments(conn: sqlite3.Connection, loan_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, amount_minor, method, note, paid_at,"
        " COALESCE(paid_on, substr(paid_at, 1, 10)) AS paid_on, created_at"
        " FROM payments WHERE loan_id = ?"
        " ORDER BY COALESCE(paid_on, substr(paid_at, 1, 10)) DESC, id DESC",
        (int(loan_id),),
    ).fetchall()
    return [{
        "id": int(r["id"]),
        "amount_minor": int(r["amount_minor"]),
        "method": r["method"] or "Cash",
        "note": r["note"] or "",
        "date": r["paid_on"],
        "paid_at": r["paid_at"],
        "created_at": r["created_at"],
    } for r in rows]


def _loan_charges(conn: sqlite3.Connection, loan_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, amount_minor, note, COALESCE(charge_date, substr(created_at, 1, 10))"
        " AS charge_date, created_at FROM loan_charges WHERE loan_id = ?"
        " ORDER BY COALESCE(charge_date, substr(created_at, 1, 10)) DESC, id DESC",
        (int(loan_id),),
    ).fetchall()
    return [{
        "id": int(r["id"]),
        "amount_minor": int(r["amount_minor"]),
        "note": r["note"] or "Late fee",
        "date": r["charge_date"],
        "created_at": r["created_at"],
    } for r in rows]


def _compute_state(row, schedule_rows: list[dict], payments: list[dict],
                   charges: list[dict], today: date) -> dict:
    paid = sum(int(p["amount_minor"]) for p in payments)
    charges_total = sum(int(c["amount_minor"]) for c in charges)
    waived = int(row["waived_minor"] or 0)
    closed = (row["status"] or "active") == "closed"
    cum = 0
    total_interest = 0
    overdue = 0
    due_today = 0
    over_count = 0
    interest_collected = 0
    first_over_due: str | None = None
    next_row: dict | None = None
    out_rows: list[dict] = []
    for r in schedule_rows:
        amount = int(r["amount_minor"])
        interest = int(r["interest_minor"])
        start = cum
        cum += amount
        total_interest += interest
        pp = max(0, min(amount, paid - start))
        if amount:
            interest_collected += js_round(pp * interest / amount)
        left = 0 if closed else amount - pp
        due = r["due_date"]
        if closed:
            st = "paid" if pp >= amount else "waived"
        elif left <= 0:
            st = "paid"
        elif due < today.isoformat():
            st = "overdue"
        elif due == today.isoformat():
            st = "today"
        elif pp > 0:
            st = "partial"
        else:
            st = "upcoming"
        if left > 0 and due < today.isoformat():
            overdue += left
            over_count += 1
            if first_over_due is None:
                first_over_due = due
        if left > 0 and due == today.isoformat():
            due_today += left
        item = {
            **r,
            "paid_minor": pp,
            "left_minor": left,
            "state": st,
        }
        if left > 0 and next_row is None:
            next_row = dict(item)
        out_rows.append(item)
    payable = cum + charges_total - waived
    outstanding = 0 if closed else max(0, payable - paid)
    charges_due = 0 if closed else max(0, charges_total - max(0, paid - cum))
    emi = int(schedule_rows[0]["amount_minor"]) if schedule_rows else 0
    pct = min(100, js_round(paid * 100 / payable)) if payable > 0 else 100
    days_over = 0
    if first_over_due:
        days_over = max(0, (today - date.fromisoformat(first_over_due)).days)
    if closed:
        badge = "Closed"
    elif overdue > 0:
        badge = f"Overdue {days_over}d"
    elif due_today > 0:
        badge = "Due today"
    else:
        badge = "Active"
    last_due = schedule_rows[-1]["due_date"] if schedule_rows else None
    return {
        "closed": closed,
        "total_minor": cum,
        "total_interest_minor": total_interest,
        "payable_minor": payable,
        "paid_minor": paid,
        "outstanding_minor": outstanding,
        "overdue_minor": overdue,
        "due_today_minor": due_today,
        "over_count": over_count,
        "days_over": days_over,
        "charges_minor": charges_total,
        "charges_due_minor": charges_due,
        "waived_minor": waived,
        "interest_collected_minor": interest_collected,
        "emi_minor": emi,
        "pct": pct,
        "charges_due": charges_total and charges_due,
        "next": next_row,
        "last_due_date": last_due,
        "badge": badge,
        "schedule": out_rows,
    }


def _fill_schedule_breakdown(principal_minor: int, terms: dict,
                             schedule_rows: list[dict]) -> None:
    """Fill missing principal/interest on legacy imported instalments when the
    stored amounts and due dates match the GhostBook schedule exactly."""
    if not schedule_rows or principal_minor <= 0:
        return
    if any(int(r["principal_minor"]) > 0 or int(r["interest_minor"]) > 0
           for r in schedule_rows):
        return
    try:
        computed = compute_schedule({
            "principal": int(principal_minor),
            "rateType": terms["rate_type"],
            "rate": terms["rate"],
            "rateUnit": terms["rate_unit"],
            "freq": terms["freq"],
            "count": terms["count"],
            "start": terms["start_date"],
            "skipSun": terms["skip_sundays"],
        })
    except ValueError:
        return
    if len(computed) != len(schedule_rows):
        return
    for stored, calc in zip(schedule_rows, computed):
        if (stored["due_date"] != calc["due_date"]
                or int(stored["amount_minor"]) != int(calc["amount_minor"])):
            return
    for stored, calc in zip(schedule_rows, computed):
        stored["principal_minor"] = int(calc["principal_minor"])
        stored["interest_minor"] = int(calc["interest_minor"])


def _settlement_preview(state: dict) -> dict:
    outstanding = int(state["outstanding_minor"])
    future_interest = 0
    for r in state["schedule"]:
        if int(r["left_minor"]) > 0:
            future_interest += js_round(
                int(r["left_minor"]) * int(r["interest_minor"])
                / max(1, int(r["amount_minor"]))
            )
    return {
        "outstanding_minor": outstanding,
        "future_interest_minor": future_interest,
        "principal_only_minor": max(0, outstanding - future_interest),
    }


def _serialize_loan(conn: sqlite3.Connection, row, today: date,
                    *, detail: bool = False) -> dict:
    meta = _json_load(row["gb_meta_json"])
    terms = _loan_terms(row, meta)
    schedule_rows = _loan_schedule_rows(conn, row["id"])
    _fill_schedule_breakdown(int(row["principal_minor"]), terms, schedule_rows)
    payments = _loan_payments(conn, row["id"])
    charges = _loan_charges(conn, row["id"])
    state = _compute_state(row, schedule_rows, payments, charges, today)
    closed_on = row["closed_on"] if "closed_on" in row.keys() and row["closed_on"] else None
    if not closed_on and (row["status"] or "active") == "closed":
        closed_on = meta.get("closedOn")
    result = {
        "id": int(row["id"]),
        "customer_id": int(row["customer_id"]),
        "borrower": {
            "id": int(row["customer_id"]),
            "name": row["borrower_name"],
            "phone": row["borrower_phone"] or "",
            "address": row["borrower_address"] or "",
        },
        "product": row["product"],
        "principal_minor": int(row["principal_minor"]),
        "principal": int(row["principal_minor"]) / 100.0,
        "loan_date": terms.pop("loan_date"),
        "start_date": terms.pop("start_date"),
        "first_due_date": schedule_rows[0]["due_date"] if schedule_rows else None,
        "last_due_date": state["last_due_date"],
        "status": row["status"] or "active",
        "closed_on": closed_on,
        "as_of": today.isoformat(),
        "waived_minor": state["waived_minor"],
        "terms": terms,
        "rate_type": terms["rate_type"],
        "rate": terms["rate"],
        "rate_unit": terms["rate_unit"],
        "freq": terms["freq"],
        "count": terms["count"],
        "skip_sundays": terms["skip_sundays"],
        "fee_minor": terms["fee_minor"],
        "late_fee_minor": terms["late_fee_minor"],
        "guarantor": terms["guarantor"],
        "collateral": terms["collateral"],
        "notes": terms["notes"],
        **{k: v for k, v in state.items() if k != "schedule"},
    }
    settings = _settings_raw(conn)
    result["message"] = _loan_message(conn, row, result, settings, today)
    if detail:
        result["schedule"] = state["schedule"]
        result["payments"] = payments
        result["charges"] = charges
        result["settlement"] = _settlement_preview(state)
        result["statement"] = _loan_statement(row, result, payments, settings)
    return result


def get_loan(conn: sqlite3.Connection, loan_id: int) -> dict:
    row = _loan_row(conn, loan_id)
    return _serialize_loan(conn, row, _today(conn), detail=True)


def list_loans(conn: sqlite3.Connection, filter_key: str = "active",
               q: str | None = None, customer_id: int | None = None) -> dict:
    if filter_key not in {"active", "overdue", "closed", "all"}:
        raise GhostBookError("filter must be active, overdue, closed or all")
    today = _today(conn)
    rows = conn.execute(
        "SELECT l.*, c.name AS borrower_name, c.phone AS borrower_phone,"
        " c.address AS borrower_address, c.party_type AS borrower_type"
        " FROM loans l JOIN customers c ON c.id = l.customer_id ORDER BY l.id DESC"
    ).fetchall()
    search = (q or "").strip().lower()
    all_items: list[dict] = []
    for row in rows:
        if customer_id is not None and int(row["customer_id"]) != int(customer_id):
            continue
        item = _serialize_loan(conn, row, today)
        if search:
            hay = f"{row['borrower_name'] or ''} {row['borrower_phone'] or ''}".lower()
            if search not in hay:
                continue
        all_items.append(item)
    counts = {
        "active": sum(1 for i in all_items if i["status"] != "closed"),
        "overdue": sum(1 for i in all_items
                       if i["status"] != "closed" and i["overdue_minor"] > 0),
        "closed": sum(1 for i in all_items if i["status"] == "closed"),
        "all": len(all_items),
    }
    if filter_key == "active":
        shown = [i for i in all_items if i["status"] != "closed"]
    elif filter_key == "overdue":
        shown = [i for i in all_items
                 if i["status"] != "closed" and i["overdue_minor"] > 0]
    elif filter_key == "closed":
        shown = [i for i in all_items if i["status"] == "closed"]
    else:
        shown = all_items
    if filter_key == "closed":
        shown.sort(key=lambda i: (i["closed_on"] or "", i["id"]), reverse=True)
    outstanding = sum(i["outstanding_minor"] for i in all_items if i["status"] != "closed")
    overdue = sum(i["overdue_minor"] for i in all_items if i["status"] != "closed")
    return {
        "rows": shown,
        "count": len(shown),
        "filter": filter_key,
        "counts": counts,
        "outstanding_minor": outstanding,
        "overdue_minor": overdue,
        "as_of": today.isoformat(),
    }


def _loan_meta_for_insert(payload: dict, loan_date: str, start: str,
                          rate_type: str, rate: float, rate_unit: str,
                          freq: str, count: int, skip_sun: bool,
                          fee: int, late_fee: int, guarantor: dict | None,
                          collateral: str, notes: str) -> dict:
    meta = {
        "pid": None,
        "principal": _parse_minor(payload.get("principal_minor"), "principal_minor"),
        "rateType": rate_type,
        "rate": rate,
        "rateUnit": rate_unit,
        "freq": freq,
        "count": count,
        "start": start,
        "date": loan_date,
        "skipSun": skip_sun,
        "fee": fee,
        "lateFee": late_fee,
        "guarantor": guarantor,
        "collateral": collateral,
        "notes": notes,
        "waived": 0,
        "status": "active",
        "closedOn": None,
        "created": int(datetime.now(timezone.utc).timestamp() * 1000),
    }
    if payload.get("src_id"):
        meta["srcId"] = str(payload["src_id"])
    return meta


def _suggest_start(loan_date: str, freq: str) -> str:
    day = date.fromisoformat(loan_date)
    if freq == "monthly":
        total = (day.year * 12 + day.month - 1) + 1
        year, month = divmod(total, 12)
        month += 1
        last = calendar.monthrange(year, month)[1]
        return date(year, month, min(day.day, last)).isoformat()
    if freq == "weekly":
        return (day + timedelta(days=7)).isoformat()
    return (day + timedelta(days=1)).isoformat()


def create_loan(conn: sqlite3.Connection, payload: dict) -> dict:
    customer_id = int(payload.get("customer_id") or payload.get("party_id") or 0)
    if customer_id < 1:
        raise GhostBookError("select a borrower")
    party = _party_row(conn, customer_id)
    if (party["party_type"] or "customer") != "customer":
        raise GhostBookError("loans can only be given to customers")
    principal = _parse_minor(payload.get("principal_minor"), "principal_minor")
    rate_type = str(payload.get("rate_type") or "flat").strip().lower()
    if rate_type not in {"flat", "reducing", "none"}:
        raise GhostBookError("rate_type must be flat, reducing or none")
    rate_unit = str(payload.get("rate_unit") or "month").strip().lower()
    if rate_unit not in {"month", "year"}:
        raise GhostBookError("rate_unit must be month or year")
    freq = str(payload.get("freq") or "monthly").strip().lower()
    if freq not in {"monthly", "weekly", "daily"}:
        raise GhostBookError("freq must be monthly, weekly or daily")
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count < 1 or count > 2000:
        raise GhostBookError("instalments must be between 1 and 2000")
    rate = 0.0
    if rate_type != "none":
        try:
            rate = float(payload.get("rate") if payload.get("rate") not in (None, "") else 0)
        except (TypeError, ValueError):
            raise GhostBookError("rate must be a number") from None
        if not math.isfinite(rate) or rate < 0:
            raise GhostBookError("rate must be zero or positive")
        if rate > 1000:
            raise GhostBookError("rate looks too high")
    loan_date = _iso_date(payload.get("loan_date") or _today(conn).isoformat(), "loan_date")
    start = payload.get("start_date") or _suggest_start(loan_date, freq)
    start = _iso_date(start, "start_date")
    if start < loan_date:
        raise GhostBookError("first due date is before the loan date")
    skip_sun = bool(payload.get("skip_sundays")) and freq == "daily"
    fee = _parse_minor(payload.get("fee_minor") or 0, "fee_minor", allow_zero=True)
    late_fee = _parse_minor(payload.get("late_fee_minor") or 0, "late_fee_minor",
                            allow_zero=True)
    if fee >= principal:
        raise GhostBookError("processing fee must be less than the loan amount")
    guarantor = _normalize_guarantor(
        payload.get("guarantor"),
        payload.get("guarantor_name"),
        payload.get("guarantor_phone"),
    )
    collateral = str(payload.get("collateral") or "").strip()[:240]
    notes = str(payload.get("notes") or "").strip()[:1000]
    terms_for_schedule = {
        "principal": principal,
        "rateType": rate_type,
        "rate": rate,
        "rateUnit": rate_unit,
        "freq": freq,
        "count": count,
        "start": start,
        "skipSun": skip_sun,
    }
    try:
        schedule_rows = compute_schedule(terms_for_schedule)
    except ValueError as exc:
        raise GhostBookError(str(exc)) from None
    annual_bps = pct_to_bps(round(annual_rate_pct(rate_type, rate, rate_unit), 4))
    meta = _loan_meta_for_insert(
        payload, loan_date, start, rate_type, rate, rate_unit, freq, count,
        skip_sun, fee, late_fee, guarantor, collateral, notes,
    )
    meta["pid"] = f"c{customer_id}"
    with _txn(conn):
        now = _now()
        cur = conn.execute(
            "INSERT INTO loans (customer_id, product, principal_minor, annual_rate_bps,"
            " term_months, start_date, currency, status, source, gb_meta_json,"
            " fee_minor, late_fee_minor, waived_minor, created_at)"
            " VALUES (?, 'ghostbook', ?, ?, ?, ?, 'INR', 'active', 'local', ?, ?, ?, 0, ?)",
            (customer_id, principal, annual_bps, count, loan_date, _json_dump(meta),
             fee, late_fee, now),
        )
        loan_id = int(cur.lastrowid)
        for row in schedule_rows:
            conn.execute(
                "INSERT INTO installments (loan_id, seq, due_date, amount_minor,"
                " principal_minor, interest_minor, currency, source)"
                " VALUES (?, ?, ?, ?, ?, ?, 'INR', 'owner')",
                (loan_id, row["seq"], row["due_date"], row["amount_minor"],
                 row["principal_minor"], row["interest_minor"]),
            )
        events.emit(
            conn, "api", "ghostbook.loan.created",
            f"Created loan #{loan_id} of {_rupees(principal)} for {party['name']}",
            entity_type="loan", entity_id=loan_id,
            data={"customer_id": customer_id, "principal_minor": principal,
                  "count": count, "freq": freq, "rate_type": rate_type},
        )
    return get_loan(conn, loan_id)


def update_loan(conn: sqlite3.Connection, loan_id: int, payload: dict) -> dict:
    with _txn(conn):
        row = _loan_row(conn, loan_id)
        meta = _json_load(row["gb_meta_json"])
        terms = _loan_terms(row, meta)
        late_fee = int(row["late_fee_minor"] or 0)
        if "late_fee_minor" in payload and payload["late_fee_minor"] is not None:
            late_fee = _parse_minor(payload["late_fee_minor"], "late_fee_minor",
                                    allow_zero=True)
        guarantor = terms["guarantor"]
        if ("guarantor" in payload and payload["guarantor"] is None
                and "guarantor_name" not in payload
                and "guarantor_phone" not in payload):
            guarantor = None
        elif any(k in payload for k in ("guarantor", "guarantor_name", "guarantor_phone")):
            guarantor = _normalize_guarantor(
                payload.get("guarantor"),
                payload.get("guarantor_name", (guarantor or {}).get("name")),
                payload.get("guarantor_phone", (guarantor or {}).get("phone")),
            )
        collateral = terms["collateral"]
        if "collateral" in payload and payload["collateral"] is not None:
            collateral = str(payload["collateral"]).strip()[:240]
        notes = terms["notes"]
        if "notes" in payload and payload["notes"] is not None:
            notes = str(payload["notes"]).strip()[:1000]
        meta.update({
            "lateFee": late_fee,
            "guarantor": guarantor,
            "collateral": collateral,
            "notes": notes,
        })
        conn.execute(
            "UPDATE loans SET late_fee_minor = ?, gb_meta_json = ? WHERE id = ?",
            (late_fee, _json_dump(meta), int(loan_id)),
        )
        events.emit(
            conn, "api", "ghostbook.loan.updated",
            f"Updated loan #{loan_id} details",
            entity_type="loan", entity_id=int(loan_id),
        )
    return get_loan(conn, loan_id)


def delete_loan(conn: sqlite3.Connection, loan_id: int) -> dict:
    with _txn(conn):
        row = _loan_row(conn, loan_id)
        _delete_loan_rows(conn, int(loan_id))
        events.emit(
            conn, "api", "ghostbook.loan.deleted",
            f"Deleted loan #{loan_id} for {row['borrower_name']}",
            entity_type="loan", entity_id=int(loan_id),
        )
    return {"deleted": True, "loan_id": int(loan_id)}


def _update_loan_flags(conn: sqlite3.Connection, loan_id: int, *,
                       status: str, closed_on: str | None, waived_minor: int) -> None:
    row = _loan_row(conn, loan_id)
    meta = _json_load(row["gb_meta_json"])
    meta["status"] = status
    meta["closedOn"] = closed_on
    meta["waived"] = int(waived_minor)
    conn.execute(
        "UPDATE loans SET status = ?, closed_on = ?, waived_minor = ?, gb_meta_json = ?"
        " WHERE id = ?",
        (status, closed_on, int(waived_minor), _json_dump(meta), int(loan_id)),
    )


def _auto_sync_status(conn: sqlite3.Connection, loan_id: int,
                      on_date: str | None = None) -> None:
    row = _loan_row(conn, loan_id)
    today = _today(conn)
    state = _compute_state(
        row, _loan_schedule_rows(conn, loan_id), _loan_payments(conn, loan_id),
        _loan_charges(conn, loan_id), today,
    )
    status = row["status"] or "active"
    waived = int(row["waived_minor"] or 0)
    diff = state["payable_minor"] - state["paid_minor"]
    if status != "closed" and diff <= 0:
        _update_loan_flags(conn, loan_id, status="closed",
                           closed_on=on_date or today.isoformat(), waived_minor=waived)
    elif status == "closed" and waived == 0 and diff > 0:
        _update_loan_flags(conn, loan_id, status="active",
                           closed_on=None, waived_minor=0)


# ── payments / charges / settlement ────────────────────────────────────────
def _payment_row(conn: sqlite3.Connection, payment_id: int):
    row = conn.execute(
        "SELECT * FROM payments WHERE id = ?", (int(payment_id),)
    ).fetchone()
    if not row:
        raise NotFound(f"no payment {payment_id}")
    return row


def _payment_date(conn: sqlite3.Connection, payload: dict) -> str:
    return _iso_date(payload.get("date") or _today(conn).isoformat(), "date")


def record_payment(conn: sqlite3.Connection, loan_id: int, payload: dict,
                   idempotency_key: str | None = None,
                   trace_id: str | None = None) -> dict:
    amount = _parse_minor(payload.get("amount_minor"), "amount_minor")
    method = str(payload.get("method") or "Cash").strip()[:32] or "Cash"
    note = str(payload.get("note") or "").strip()[:240] or None
    pay_date = _payment_date(conn, payload)
    with _txn(conn):
        row = _loan_row(conn, loan_id)
        today = _today(conn)
        replay = None
        if idempotency_key:
            existing = conn.execute(
                "SELECT id, loan_id FROM payments WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                if int(existing["loan_id"]) != int(loan_id):
                    raise GhostBookError("idempotency key belongs to another loan")
                replay = service._record_payment_in_txn(
                    conn, int(loan_id), amount, method, idempotency_key, "owner",
                    note, trace_id, paid_at=f"{pay_date}T12:00:00Z", paid_on=pay_date,
                    touch=False,
                )
        if replay is None:
            if (row["status"] or "active") == "closed":
                raise GhostBookError("this loan is closed")
            state = _compute_state(
                row, _loan_schedule_rows(conn, loan_id), _loan_payments(conn, loan_id),
                _loan_charges(conn, loan_id), today,
            )
            if amount > state["outstanding_minor"]:
                raise GhostBookError(
                    f"amount cannot exceed outstanding {_rupees(state['outstanding_minor'])}"
                )
            paid_at = (_now() if pay_date == today.isoformat()
                       else f"{pay_date}T12:00:00Z")
            replay = service._record_payment_in_txn(
                conn, int(loan_id), amount, method, idempotency_key, "owner",
                note, trace_id, paid_at=paid_at, paid_on=pay_date, touch=True,
            )
            if "error" in replay:
                raise GhostBookError(replay["error"])
            _auto_sync_status(conn, int(loan_id), on_date=pay_date)
        result = replay
        payment_id = int(result["payment_id"])
        if not result.get("idempotent_replay"):
            events.emit(
                conn, "api", "ghostbook.payment.recorded",
                f"Collected {_rupees(amount)} on loan #{loan_id}",
                trace_id=trace_id, entity_type="loan", entity_id=int(loan_id),
                data={"payment_id": payment_id, "amount_minor": amount,
                      "method": method, "date": pay_date},
            )
    loan = get_loan(conn, loan_id)
    settings = _settings_raw(conn)
    actual_amount = int(result["received_minor"])
    receipt = _receipt_message(loan, {
        "id": payment_id, "amount_minor": actual_amount, "method": method,
        "date": pay_date, "note": note or "",
    }, settings)
    return {"payment": result, "payment_id": payment_id, "loan": loan,
            "receipt_message": receipt}


def delete_payment(conn: sqlite3.Connection, payment_id: int) -> dict:
    with _txn(conn):
        row = _payment_row(conn, payment_id)
        loan_id = int(row["loan_id"])
        conn.execute("DELETE FROM payment_allocations WHERE payment_id = ?",
                     (int(payment_id),))
        conn.execute("DELETE FROM payments WHERE id = ?", (int(payment_id),))
        _auto_sync_status(conn, loan_id)
        events.emit(
            conn, "api", "ghostbook.payment.deleted",
            f"Deleted payment #{payment_id} from loan #{loan_id}",
            entity_type="loan", entity_id=loan_id,
        )
    return get_loan(conn, loan_id)


def add_charge(conn: sqlite3.Connection, loan_id: int, payload: dict) -> dict:
    amount = _parse_minor(payload.get("amount_minor"), "amount_minor")
    note = str(payload.get("note") or "Late fee").strip()[:240] or "Late fee"
    charge_date = _iso_date(payload.get("date") or _today(conn).isoformat(), "date")
    with _txn(conn):
        row = _loan_row(conn, loan_id)
        if (row["status"] or "active") == "closed":
            raise GhostBookError("this loan is closed")
        now = _now()
        cur = conn.execute(
            "INSERT INTO loan_charges (loan_id, amount_minor, note, charge_date,"
            " source, created_at) VALUES (?, ?, ?, ?, 'owner', ?)",
            (int(loan_id), amount, note, charge_date, now),
        )
        charge_id = int(cur.lastrowid)
        _auto_sync_status(conn, int(loan_id), on_date=charge_date)
        events.emit(
            conn, "api", "ghostbook.charge.added",
            f"Added charge {_rupees(amount)} on loan #{loan_id}",
            entity_type="loan", entity_id=int(loan_id),
            data={"charge_id": charge_id, "amount_minor": amount},
        )
    return {"charge_id": charge_id, "loan": get_loan(conn, loan_id)}


def delete_charge(conn: sqlite3.Connection, charge_id: int) -> dict:
    with _txn(conn):
        row = conn.execute("SELECT * FROM loan_charges WHERE id = ?",
                           (int(charge_id),)).fetchone()
        if not row:
            raise NotFound(f"no charge {charge_id}")
        loan_id = int(row["loan_id"])
        conn.execute("DELETE FROM loan_charges WHERE id = ?", (int(charge_id),))
        _auto_sync_status(conn, loan_id)
        events.emit(
            conn, "api", "ghostbook.charge.deleted",
            f"Deleted charge #{charge_id} from loan #{loan_id}",
            entity_type="loan", entity_id=loan_id,
        )
    return get_loan(conn, loan_id)


def settle_loan(conn: sqlite3.Connection, loan_id: int, payload: dict,
                trace_id: str | None = None) -> dict:
    method = str(payload.get("method") or "Cash").strip()[:32] or "Cash"
    settle_date = _payment_date(conn, payload)
    note = str(payload.get("note") or "Final settlement").strip()[:240] or "Final settlement"
    with _txn(conn):
        row = _loan_row(conn, loan_id)
        if (row["status"] or "active") == "closed":
            raise GhostBookError("this loan is already closed")
        today = _today(conn)
        state = _compute_state(
            row, _loan_schedule_rows(conn, loan_id), _loan_payments(conn, loan_id),
            _loan_charges(conn, loan_id), today,
        )
        preview = _settlement_preview(state)
        outstanding = preview["outstanding_minor"]
        if payload.get("amount_minor") in (None, ""):
            amount = outstanding
        else:
            amount = _parse_minor(payload.get("amount_minor"), "amount_minor",
                                  allow_zero=True)
        if amount > outstanding:
            raise GhostBookError("amount cannot exceed the outstanding amount")
        future_interest = preview["future_interest_minor"]
        principal_only = preview["principal_only_minor"]
        waiver = outstanding - amount
        payment_result = None
        if amount > 0:
            paid_at = (_now() if settle_date == today.isoformat()
                       else f"{settle_date}T12:00:00Z")
            payment_result = service._record_payment_in_txn(
                conn, int(loan_id), amount, method, None, "owner", note, trace_id,
                paid_at=paid_at, paid_on=settle_date, touch=True,
            )
            if "error" in payment_result:
                raise GhostBookError(payment_result["error"])
        waived_total = int(row["waived_minor"] or 0) + waiver
        _update_loan_flags(conn, loan_id, status="closed",
                           closed_on=settle_date, waived_minor=waived_total)
        events.emit(
            conn, "api", "ghostbook.loan.settled",
            f"Settled loan #{loan_id}: received {_rupees(amount)}, waived {_rupees(waiver)}",
            trace_id=trace_id, entity_type="loan", entity_id=int(loan_id),
            data={"amount_minor": amount, "waived_minor": waiver,
                  "future_interest_minor": future_interest},
        )
    loan = get_loan(conn, loan_id)
    settings = _settings_raw(conn)
    receipt = None
    if payment_result:
        receipt = _receipt_message(loan, {
            "id": payment_result["payment_id"], "amount_minor": amount,
            "method": method, "date": settle_date, "note": note,
        }, settings)
    return {
        "settlement": {
            "outstanding_before_minor": outstanding,
            "future_interest_minor": future_interest,
            "principal_only_minor": principal_only,
            "amount_received_minor": amount,
            "waived_minor": waiver,
            "date": settle_date,
        },
        "payment": payment_result,
        "loan": loan,
        "receipt_message": receipt,
    }


def reopen_loan(conn: sqlite3.Connection, loan_id: int) -> dict:
    with _txn(conn):
        row = _loan_row(conn, loan_id)
        if (row["status"] or "active") != "closed":
            raise GhostBookError("loan is not closed")
        _update_loan_flags(conn, loan_id, status="active", closed_on=None, waived_minor=0)
        events.emit(
            conn, "api", "ghostbook.loan.reopened",
            f"Reopened loan #{loan_id}",
            entity_type="loan", entity_id=int(loan_id),
        )
    return get_loan(conn, loan_id)


# ── messages / statements ──────────────────────────────────────────────────
def _khata_message(party, balance: int, settings: dict) -> str:
    upi = settings.get("upi") or ""
    up = f"\nUPI: {upi}" if upi else ""
    values = {
        "name": party["name"],
        "business": settings.get("business"),
        "amount": _rupees(balance),
        "upi": upi,
    }
    if settings.get("tplKhata"):
        return _fill(settings["tplKhata"], values)
    if balance > 0:
        return (f"Hi {party['name']}, a friendly reminder from {settings['business']}:"
                f" {_rupees(balance)} is pending on your account.{up}\n"
                "Please pay at your convenience. Thank you!")
    if balance < 0:
        return (f"Hi {party['name']}, {settings['business']} here. As per our records,"
                f" we owe you {_rupees(balance)}. We'll settle it soon.")
    return (f"Hi {party['name']}, {settings['business']} here. Your account with us"
            " is fully settled. Thank you!")


def _party_statement(party, entry_rows, balance: int, settings: dict) -> str:
    lines = []
    run = 0
    for entry in entry_rows:
        delta = int(entry["amount_minor"]) if entry["kind"] == "gave" else -int(entry["amount_minor"])
        run += delta
        suffix = " due" if run > 0 else " adv" if run < 0 else ""
        note = f" ({entry['note']})" if entry["note"] else ""
        lines.append(
            f"{_fmt_date(entry['entry_date'])}  "
            f"{'Gave' if entry['kind'] == 'gave' else 'Got '} "
            f"{_rupees(entry['amount_minor'])}{note}  | Bal {_rupees(run)}{suffix}"
        )
    phone = f" ({party['phone']})" if party["phone"] else ""
    if balance > 0:
        net = f"{party['name']} owes {_rupees(balance)}"
    elif balance < 0:
        net = f"We owe {_rupees(balance)}"
    else:
        net = "Settled"
    return (f"{settings['business']} — Account statement\n{party['name']}{phone}\n\n"
            f"{chr(10).join(lines) or 'No entries'}\n\nNet: {net}\n— GhostBook")


def _loan_message(conn: sqlite3.Connection, row, loan: dict, settings: dict,
                  today: date) -> str:
    upi = settings.get("upi") or ""
    up = f"\nUPI: {upi}" if upi else ""
    name = row["borrower_name"] or ""
    nxt = loan.get("next")
    values = {
        "name": name,
        "business": settings.get("business"),
        "overdue": _rupees(loan["overdue_minor"]),
        "outstanding": _rupees(loan["outstanding_minor"]),
        "due_amount": _rupees(nxt["left_minor"]) if nxt else "₹0",
        "due_date": _fmt_date(nxt["due_date"]) if nxt else "-",
        "instalment": f"{nxt['seq']} of {loan['count']}" if nxt else "-",
        "days": str(loan["days_over"]),
        "upi": upi,
    }
    if settings.get("tplLoan"):
        return _fill(settings["tplLoan"], values)
    if loan["closed"]:
        return (f"Hello {name}, your loan with {settings['business']} is fully"
                " settled. Thank you!")
    if loan["overdue_minor"] > 0:
        return (f"Hello {name}, this is a reminder from {settings['business']}. Your"
                f" payment of {_rupees(loan['overdue_minor'])} is overdue by"
                f" {_plural(loan['days_over'], 'day')}. Total outstanding:"
                f" {_rupees(loan['outstanding_minor'])}.{up}\n"
                "Please pay at the earliest. Thank you.")
    if nxt:
        due = date.fromisoformat(nxt["due_date"])
        return (f"Hello {name}, a reminder from {settings['business']}: instalment"
                f" {nxt['seq']} of {loan['count']} ({_rupees(nxt['left_minor'])}) is due"
                f" {_rel_day(nxt['due_date'], today)}, on {_fmt_date(nxt['due_date'])}."
                f" Outstanding: {_rupees(loan['outstanding_minor'])}.{up}\nThank you.")
    return (f"Hello {name}, {settings['business']} here. Outstanding on your loan:"
            f" {_rupees(loan['outstanding_minor'])}.{up}")


def _loan_statement(row, loan: dict, payments: list[dict], settings: dict) -> str:
    terms = loan["terms"]
    freq = {"monthly": "monthly", "weekly": "weekly", "daily": "daily"}.get(
        terms["freq"], "monthly")
    if terms["rate_type"] == "none":
        rate_text = "No interest"
    else:
        rate_text = (f"{terms['rate']}% "
                     f"{'flat' if terms['rate_type'] == 'flat' else 'reducing'} /"
                     f" {'year' if terms['rate_unit'] == 'year' else 'month'}")
    terms_text = (f"{_rupees(loan['principal_minor'])} · {rate_text} ·"
                  f" {_plural(terms['count'], freq.replace('ly', '') if terms['freq'] != 'daily' else 'day')}")
    ordered = sorted(payments, key=lambda p: (p["date"], p["id"]))
    pays = [
        f"{_fmt_date(p['date'])}  {_rupees(p['amount_minor'])}  {p['method'] or ''}"
        + (f" ({p['note']})" if p["note"] else "")
        for p in ordered
    ]
    phone = f" ({row['borrower_phone']})" if row["borrower_phone"] else ""
    charges = loan["charges_minor"]
    charge_text = f" (incl. {_rupees(charges)} charges)" if charges else ""
    overdue_text = (f"\nOverdue: {_rupees(loan['overdue_minor'])}"
                    if loan["overdue_minor"] else "")
    return (
        f"{settings['business']} — Loan statement\n{row['borrower_name']}{phone}\n\n"
        f"Loan date: {_fmt_date(loan['loan_date'])}\n"
        f"Amount: {_rupees(loan['principal_minor'])}\n"
        f"Terms: {terms_text}\n"
        f"Instalment: {_rupees(loan['emi_minor'])} {freq}\n"
        f"Total payable: {_rupees(loan['payable_minor'])}{charge_text}\n\n"
        f"Payments:\n{chr(10).join(pays) or 'None yet'}\n\n"
        f"Paid: {_rupees(loan['paid_minor'])}\n"
        f"Outstanding: {_rupees(loan['outstanding_minor'])}{overdue_text}\n"
        "— GhostBook"
    )


def _receipt_message(loan: dict, payment: dict, settings: dict) -> str:
    borrower = loan["borrower"]
    note = f" ref {payment['note']}" if payment.get("note") else ""
    tail = ("Your loan is now fully settled." if loan["closed"]
            else f"Remaining balance: {_rupees(loan['outstanding_minor'])}")
    return (
        f"Payment received\n{borrower['name']}, {settings['business']} received"
        f" {_rupees(payment['amount_minor'])} on {_fmt_date(payment['date'])}"
        f" ({payment['method'] or 'Cash'}){note}.\n"
        f"Total paid: {_rupees(loan['paid_minor'])}\n{tail}\nThank you!"
    )


def receipt_message(conn: sqlite3.Connection, payment_id: int) -> dict:
    payment = _payment_row(conn, payment_id)
    loan = get_loan(conn, int(payment["loan_id"]))
    info = {
        "id": int(payment["id"]),
        "amount_minor": int(payment["amount_minor"]),
        "method": payment["method"] or "Cash",
        "date": payment["paid_on"] or payment["paid_at"][:10],
        "note": payment["note"] or "",
    }
    return {"payment": info, "loan": loan,
            "message": _receipt_message(loan, info, _settings_raw(conn))}


# ── dashboard / collections / report / calculator ──────────────────────────
def dashboard(conn: sqlite3.Connection) -> dict:
    today = _today(conn)
    ym = today.isoformat()[:7]
    get_total = 0
    give_total = 0
    for row in conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN kind='gave' THEN amount_minor ELSE -amount_minor END), 0)"
        " AS bal FROM khata_entries GROUP BY customer_id"
    ).fetchall():
        bal = int(row["bal"])
        if bal > 0:
            get_total += bal
        elif bal < 0:
            give_total += -bal
    rows = conn.execute(
        "SELECT l.*, c.name AS borrower_name, c.phone AS borrower_phone,"
        " c.address AS borrower_address, c.party_type AS borrower_type"
        " FROM loans l JOIN customers c ON c.id = l.customer_id ORDER BY l.id DESC"
    ).fetchall()
    active = 0
    loans_out = 0
    loans_over = 0
    interest_collected = 0
    collected_month = 0
    due_list: list[dict] = []
    over_list: list[dict] = []
    for row in rows:
        item = _serialize_loan(conn, row, today)
        interest_collected += item["interest_collected_minor"]
        if item["status"] == "closed":
            continue
        active += 1
        loans_out += item["outstanding_minor"]
        loans_over += item["overdue_minor"]
        if item["overdue_minor"] > 0:
            over_list.append(item)
        if item["due_today_minor"] > 0:
            due_list.append(item)
    over_list.sort(key=lambda i: (i["days_over"], i["overdue_minor"]), reverse=True)
    due_list.sort(key=lambda i: i["id"])
    # Collections this month: all loan payments in the business month.
    for p in conn.execute(
        "SELECT COALESCE(paid_on, substr(paid_at, 1, 10)) AS d, amount_minor"
        " FROM payments"
    ).fetchall():
        if str(p["d"] or "").startswith(ym):
            collected_month += int(p["amount_minor"])
    # Last 6 months chart: loan payments plus khata 'got' from customers.
    months = []
    year, month = today.year, today.month
    for offset in range(5, -1, -1):
        total = month - offset
        y, m = year, total
        while m <= 0:
            m += 12
            y -= 1
        key = f"{y:04d}-{m:02d}"
        months.append({"key": key, "label": calendar.month_abbr[m], "value_minor": 0})
    month_index = {m["key"]: i for i, m in enumerate(months)}
    for p in conn.execute(
        "SELECT COALESCE(paid_on, substr(paid_at, 1, 10)) AS d, amount_minor"
        " FROM payments"
    ).fetchall():
        key = str(p["d"] or "")[:7]
        if key in month_index:
            months[month_index[key]]["value_minor"] += int(p["amount_minor"])
    for e in conn.execute(
        "SELECT e.entry_date AS d, e.amount_minor FROM khata_entries e"
        " JOIN customers c ON c.id = e.customer_id"
        " WHERE e.kind = 'got' AND c.party_type = 'customer'"
    ).fetchall():
        key = str(e["d"] or "")[:7]
        if key in month_index:
            months[month_index[key]]["value_minor"] += int(e["amount_minor"])
    customers = conn.execute("SELECT COUNT(*) AS n FROM customers").fetchone()["n"]
    loan_count = conn.execute("SELECT COUNT(*) AS n FROM loans").fetchone()["n"]
    settings = get_settings(conn)
    return {
        "as_of": today.isoformat(),
        "business": settings["business"],
        "first_run": int(customers) == 0 and int(loan_count) == 0,
        "active_loans": active,
        "loans_outstanding_minor": loans_out,
        "loans_overdue_minor": loans_over,
        "due_today_minor": sum(i["due_today_minor"] for i in due_list),
        "collected_month_minor": collected_month,
        "interest_earned_minor": interest_collected,
        "khata_get_minor": get_total,
        "khata_give_minor": give_total,
        "overdue": over_list,
        "due_today": due_list,
        "months": months,
    }


def collections(conn: sqlite3.Connection, days: int = 7) -> dict:
    days = max(1, min(90, int(days)))
    today = _today(conn)
    end = (today + timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT l.*, c.name AS borrower_name, c.phone AS borrower_phone,"
        " c.address AS borrower_address, c.party_type AS borrower_type"
        " FROM loans l JOIN customers c ON c.id = l.customer_id ORDER BY l.id DESC"
    ).fetchall()
    overdue: list[dict] = []
    due_today: list[dict] = []
    upcoming: list[dict] = []
    for row in rows:
        if (row["status"] or "active") == "closed":
            continue
        item = _serialize_loan(conn, row, today, detail=False)
        # Need schedule rows for upcoming/overdue instalment details.
        sched = _compute_state(
            row, _loan_schedule_rows(conn, row["id"]),
            _loan_payments(conn, row["id"]), _loan_charges(conn, row["id"]), today,
        )["schedule"]
        if item["overdue_minor"] > 0:
            overdue.append({**item, "amount_minor": item["overdue_minor"]})
        if item["due_today_minor"] > 0:
            today_rows = [r for r in sched if r["left_minor"] > 0
                          and r["due_date"] == today.isoformat()]
            due_today.append({
                **item, "amount_minor": item["due_today_minor"],
                "due_instalments": today_rows,
            })
        for r in sched:
            if r["left_minor"] > 0 and today.isoformat() < r["due_date"] <= end:
                upcoming.append({
                    "loan_id": item["id"],
                    "customer_id": item["customer_id"],
                    "borrower": item["borrower"],
                    "loan": item,
                    "installment": r,
                    "amount_minor": r["left_minor"],
                    "due_date": r["due_date"],
                    "relative_day": _rel_day(r["due_date"], today),
                })
    overdue.sort(key=lambda i: (i["days_over"], i["overdue_minor"]), reverse=True)
    upcoming.sort(key=lambda i: (i["due_date"], i["loan_id"], i["installment"]["seq"]))
    return {
        "as_of": today.isoformat(),
        "days": days,
        "overdue": overdue,
        "due_today": due_today,
        "upcoming": upcoming,
        "overdue_total_minor": sum(i["overdue_minor"] for i in overdue),
        "due_today_total_minor": sum(i["due_today_minor"] for i in due_today),
    }


def _range_dates(conn: sqlite3.Connection, range_key: str,
                 date_from: str | None, date_to: str | None) -> tuple[str, str, str]:
    today = _today(conn)
    if range_key == "today":
        start, end = today, today
    elif range_key == "week":
        start, end = today - timedelta(days=6), today
    elif range_key == "month":
        start, end = today.replace(day=1), today
    elif range_key == "last":
        first_this = today.replace(day=1)
        end = first_this - timedelta(days=1)
        start = end.replace(day=1)
    elif range_key == "all":
        start, end = date(1, 1, 1), date(9999, 12, 31)
    elif range_key == "custom":
        start = date.fromisoformat(_iso_date(date_from, "from")) if date_from else date(1, 1, 1)
        end = date.fromisoformat(_iso_date(date_to, "to")) if date_to else date(9999, 12, 31)
        if end < start:
            raise GhostBookError("to date must be on or after from date")
    else:
        raise GhostBookError("range must be today, week, month, last, all or custom")
    if range_key == "all":
        label = "All time"
    elif start == end:
        label = _fmt_date(start.isoformat())
    else:
        label = f"{_fmt_date(start.isoformat())} – {_fmt_date(end.isoformat())}"
    return start.isoformat(), end.isoformat(), label


def report(conn: sqlite3.Connection, range_key: str = "month",
           party_type: str = "all", date_from: str | None = None,
           date_to: str | None = None) -> dict:
    if party_type not in {"all", "customer", "supplier"}:
        raise GhostBookError("type must be all, customer or supplier")
    start, end, label = _range_dates(conn, range_key, date_from, date_to)
    today = _today(conn)
    settings = _settings_raw(conn)

    def in_range(day: str | None) -> bool:
        return bool(day) and start <= str(day)[:10] <= end

    lent = 0
    loans_count = 0
    collected = 0
    int_approx = 0
    waived = 0
    payment_rows: list[dict] = []
    loan_rows = conn.execute(
        "SELECT l.*, c.name AS borrower_name, c.phone AS borrower_phone,"
        " c.address AS borrower_address, c.party_type AS borrower_type"
        " FROM loans l JOIN customers c ON c.id = l.customer_id ORDER BY l.id"
    ).fetchall()
    for row in loan_rows:
        item = _serialize_loan(conn, row, today)
        if in_range(item["loan_date"]):
            lent += item["principal_minor"]
            loans_count += 1
        ratio = (item["total_interest_minor"] / item["total_minor"]
                 if item["total_minor"] else 0.0)
        for p in _loan_payments(conn, row["id"]):
            if not in_range(p["date"]):
                continue
            collected += p["amount_minor"]
            int_approx += js_round(p["amount_minor"] * ratio)
            payment_rows.append({
                "type": "loan_payment",
                "id": p["id"],
                "loan_id": item["id"],
                "party_id": item["customer_id"],
                "party_name": item["borrower"]["name"],
                "date": p["date"],
                "amount_minor": p["amount_minor"],
                "method": p["method"],
                "note": p["note"],
            })
        if item["status"] == "closed" and in_range(item["closed_on"]):
            waived += item["waived_minor"]
    payment_rows.sort(key=lambda r: (r["date"], r["id"]), reverse=True)

    entries_out: list[dict] = []
    gave = 0
    got = 0
    entry_rows = conn.execute(
        "SELECT e.*, c.name AS party_name, c.phone AS party_phone,"
        " c.party_type AS party_type FROM khata_entries e"
        " JOIN customers c ON c.id = e.customer_id"
        " ORDER BY e.entry_date DESC, e.id DESC"
    ).fetchall()
    for e in entry_rows:
        if party_type != "all" and (e["party_type"] or "customer") != party_type:
            continue
        if not in_range(e["entry_date"]):
            continue
        if e["kind"] == "gave":
            gave += int(e["amount_minor"])
        else:
            got += int(e["amount_minor"])
        entries_out.append({
            "type": "khata",
            "id": int(e["id"]),
            "party_id": int(e["customer_id"]),
            "party_name": e["party_name"],
            "party_type": e["party_type"] or "customer",
            "kind": e["kind"],
            "date": e["entry_date"],
            "amount_minor": int(e["amount_minor"]),
            "note": e["note"] or "",
        })
    count_tx = len(payment_rows) + len(entries_out)
    summary_text = (
        f"{settings['business']} — Report ({label})\n\n"
        f"LOANS\nLent: {_rupees(lent)} ({_plural(loans_count, 'loan')})\n"
        f"Collected: {_rupees(collected)}\n"
        f"Interest (approx.): {_rupees(int_approx)}\n"
        f"Waived: {_rupees(waived)}\n\n"
        f"KHATA\nGave/paid: {_rupees(gave)}\nGot/bought: {_rupees(got)}\n"
        "— GhostBook"
    )
    return {
        "range": range_key,
        "from": start,
        "to": end,
        "label": label,
        "type": party_type,
        "as_of": today.isoformat(),
        "loans": {
            "lent_minor": lent,
            "loans_count": loans_count,
            "collected_minor": collected,
            "interest_approx_minor": int_approx,
            "waived_minor": waived,
        },
        "khata": {"gave_minor": gave, "got_minor": got},
        "transactions": {"payments": payment_rows, "entries": entries_out,
                         "count": count_tx},
        "summary_text": summary_text,
    }


def calculate_emi(payload: dict) -> dict:
    principal = _parse_minor(payload.get("principal_minor"), "principal_minor")
    rate_type = str(payload.get("rate_type") or "flat").strip().lower()
    if rate_type not in {"flat", "reducing", "none"}:
        raise GhostBookError("rate_type must be flat, reducing or none")
    rate_unit = str(payload.get("rate_unit") or "month").strip().lower()
    if rate_unit not in {"month", "year"}:
        raise GhostBookError("rate_unit must be month or year")
    freq = str(payload.get("freq") or "monthly").strip().lower()
    if freq not in {"monthly", "weekly", "daily"}:
        raise GhostBookError("freq must be monthly, weekly or daily")
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count < 1 or count > 2000:
        raise GhostBookError("instalments must be between 1 and 2000")
    rate = 0.0
    if rate_type != "none":
        try:
            rate = float(payload.get("rate") or 0)
        except (TypeError, ValueError):
            raise GhostBookError("rate must be a number") from None
        if not math.isfinite(rate) or rate < 0:
            raise GhostBookError("rate must be zero or positive")
    start = str(payload.get("start_date") or date.today().isoformat())[:10]
    try:
        date.fromisoformat(start)
    except ValueError:
        raise GhostBookError("start_date must be YYYY-MM-DD") from None
    terms = {
        "principal": principal, "rateType": rate_type, "rate": rate,
        "rateUnit": rate_unit, "freq": freq, "count": count,
        "start": start, "skipSun": bool(payload.get("skip_sundays")),
    }
    try:
        rows = compute_schedule(terms)
    except ValueError as exc:
        raise GhostBookError(str(exc)) from None
    total = sum(r["amount_minor"] for r in rows)
    interest_total = sum(r["interest_minor"] for r in rows)
    result = {
        "principal_minor": principal,
        "rate_type": rate_type,
        "rate": rate,
        "rate_unit": rate_unit,
        "freq": freq,
        "count": count,
        "emi_minor": rows[0]["amount_minor"],
        "last_instalment_minor": rows[-1]["amount_minor"],
        "total_interest_minor": interest_total,
        "total_payable_minor": total,
        "principal_pct": round(principal * 100 / total) if total else 100,
        "interest_pct": max(0, 100 - (round(principal * 100 / total) if total else 100)),
        "schedule": rows,
    }
    if rate_type == "flat" and rate > 0:
        result["flat_to_reducing_annual_pct"] = round(flat_to_reducing(terms), 1)
    else:
        result["flat_to_reducing_annual_pct"] = None
    return result


# ── backup / restore / CSV / wipe ──────────────────────────────────────────
def _epoch_ms(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        dt = clock.parse_iso(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


_WIPE_ORDER = (
    "mobile_sessions", "device_inbox", "delivery_attempts", "deliveries",
    "notifications", "reminder_runs", "action_proposals", "agent_steps",
    "agent_runs", "domain_events", "payment_allocations", "payments",
    "installments", "loan_charges", "loans", "khata_entries", "devices",
    "mobile_users", "customers", "backup_imports",
)


def _wipe_tables(conn: sqlite3.Connection) -> None:
    for table in _WIPE_ORDER:
        conn.execute(f"DELETE FROM {table}")


def backup_payload(conn: sqlite3.Connection) -> dict:
    """Build a GhostBook v2 backup JSON envelope from the SQLite book."""
    settings = _settings_raw(conn)
    today = _today(conn)
    parties = []
    party_ids: dict[int, str] = {}
    for row in conn.execute(
        "SELECT id, name, phone, address, party_type, source_id, created_at"
        " FROM customers ORDER BY id"
    ).fetchall():
        pid = str(row["source_id"]) if row["source_id"] else f"p{row['id']}"
        party_ids[int(row["id"])] = pid
        parties.append({
            "id": pid,
            "name": row["name"],
            "phone": row["phone"] or "",
            "address": row["address"] or "",
            "type": row["party_type"] or "customer",
            "created": _epoch_ms(row["created_at"]),
        })
    entries = []
    for row in conn.execute("SELECT * FROM khata_entries ORDER BY id").fetchall():
        entries.append({
            "id": str(row["source_id"]) if row["source_id"] else f"k{row['id']}",
            "pid": party_ids.get(int(row["customer_id"]), f"p{row['customer_id']}"),
            "kind": row["kind"],
            "amount": int(row["amount_minor"]),
            "note": row["note"] or "",
            "date": row["entry_date"],
            "ts": _epoch_ms(row["created_at"]),
        })
    loans = []
    loan_rows = conn.execute(
        "SELECT l.*, c.name AS borrower_name, c.phone AS borrower_phone,"
        " c.address AS borrower_address, c.party_type AS borrower_type"
        " FROM loans l JOIN customers c ON c.id = l.customer_id ORDER BY l.id"
    ).fetchall()
    for row in loan_rows:
        meta = _json_load(row["gb_meta_json"])
        terms = _loan_terms(row, meta)
        schedule_rows = _loan_schedule_rows(conn, row["id"])
        payments = []
        for p in conn.execute(
            "SELECT * FROM payments WHERE loan_id = ? ORDER BY id", (row["id"],)
        ).fetchall():
            payments.append({
                "id": str(p["source_id"]) if p["source_id"] else f"pay{p['id']}",
                "amount": int(p["amount_minor"]),
                "date": p["paid_on"] or p["paid_at"][:10],
                "method": p["method"] or "Cash",
                "note": p["note"] or "",
                "ts": _epoch_ms(p["paid_at"]),
            })
        charges = []
        for c in conn.execute(
            "SELECT * FROM loan_charges WHERE loan_id = ? ORDER BY id", (row["id"],)
        ).fetchall():
            charges.append({
                "id": str(c["source_id"]) if c["source_id"] else f"chg{c['id']}",
                "amount": int(c["amount_minor"]),
                "note": c["note"] or "Late fee",
                "date": c["charge_date"] or c["created_at"][:10],
                "ts": _epoch_ms(c["created_at"]),
            })
        gu = terms["guarantor"] or {"name": "", "phone": ""}
        loans.append({
            "id": str(row["source_id"]) if row["source_id"] else f"l{row['id']}",
            "pid": party_ids.get(int(row["customer_id"]), f"p{row['customer_id']}"),
            "principal": int(row["principal_minor"]),
            "rateType": terms["rate_type"],
            "rate": terms["rate"],
            "rateUnit": terms["rate_unit"],
            "freq": terms["freq"],
            "count": terms["count"],
            "start": terms["start_date"],
            "date": terms["loan_date"],
            "skipSun": terms["skip_sundays"],
            "fee": terms["fee_minor"],
            "lateFee": terms["late_fee_minor"],
            "guarantor": gu if (gu.get("name") or gu.get("phone")) else None,
            "collateral": terms["collateral"],
            "notes": terms["notes"],
            "payments": payments,
            "charges": charges,
            "waived": int(row["waived_minor"] or 0),
            "status": row["status"] or "active",
            "closedOn": row["closed_on"],
            "created": _epoch_ms(row["created_at"]),
            "srcId": meta.get("srcId"),
        })
    return {
        "app": "GhostBook",
        "version": 2,
        "exported": _now(),
        "data": {
            "v": 2,
            "business": settings["business"],
            "pin": None,
            "tab": "customer",
            "parties": parties,
            "entries": entries,
            "loans": loans,
            "settings": {
                "upi": settings["upi"],
                "remind": settings["remind"],
                "remindAt": settings["remindAt"],
                "tplLoan": settings["tplLoan"],
                "tplKhata": settings["tplKhata"],
            },
        },
    }


def _find_customer_for_lenddesk(conn: sqlite3.Connection, name: str, phone: str):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    last10 = digits[-10:] if len(digits) >= 10 else digits
    if last10:
        for row in conn.execute(
            "SELECT id, name, phone, party_type FROM customers ORDER BY id"
        ).fetchall():
            cd = "".join(ch for ch in str(row["phone"] or "") if ch.isdigit())
            if len(cd) >= 10:
                cd = cd[-10:]
            if cd and cd == last10:
                return row
    if name:
        row = conn.execute(
            "SELECT id, name, phone, party_type FROM customers"
            " WHERE lower(name) = lower(?) ORDER BY id LIMIT 1", (name,)
        ).fetchone()
        if row:
            return row
    return None


def _import_lenddesk(conn: sqlite3.Connection, obj: dict,
                     trace_id: str | None = None) -> dict:
    loans_in = obj.get("loans") if isinstance(obj.get("loans"), list) else []
    valid = [l for l in loans_in if isinstance(l, dict)
             and str(l.get("name") or "").strip()
             and _safe_major(l.get("principal")) > 0]
    if not valid:
        raise GhostBookError("no loans found in that file")
    added = 0
    skipped = 0
    existing_src: set[str] = set()
    for row in conn.execute("SELECT gb_meta_json FROM loans WHERE gb_meta_json IS NOT NULL"):
        meta = _json_load(row["gb_meta_json"])
        if meta.get("srcId"):
            existing_src.add(str(meta["srcId"]))
    today = _today(conn).isoformat()
    matched_created: list[int] = []
    with _txn(conn):
        for item in valid:
            src_id = str(item.get("id") or "")
            if src_id and src_id in existing_src:
                skipped += 1
                continue
            name = str(item.get("name") or "").strip()[:120]
            phone = str(item.get("phone") or "").strip()[:40] or None
            try:
                months = int(item.get("months") or 0)
            except (TypeError, ValueError):
                months = 0
            if months < 1 or months > 2000:
                skipped += 1
                continue
            try:
                rate = float(item.get("rate") or 0)
            except (TypeError, ValueError):
                rate = 0.0
            if not math.isfinite(rate) or rate < 0 or rate > 1000:
                skipped += 1
                continue
            principal = _safe_major(item.get("principal"))
            start_raw = str(item.get("firstDue") or "")
            try:
                start_date = date.fromisoformat(start_raw[:10])
            except ValueError:
                start_date = date.fromisoformat(today)
            # Loan date is one instalment period before first due (monthly).
            total_m = (start_date.year * 12 + start_date.month - 1) - 1
            y, m = divmod(total_m, 12)
            m += 1
            loan_date = date(y, m, min(start_date.day, calendar.monthrange(y, m)[1])).isoformat()
            party = _find_customer_for_lenddesk(conn, name, phone or "")
            if party:
                customer_id = int(party["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO customers (name, email, phone, party_type,"
                    " phone_normalized, source, created_at)"
                    " VALUES (?, ?, ?, 'customer', ?, 'local', ?)",
                    (name, _unique_party_email(conn), phone, normalize_phone(phone) or None,
                     _now()),
                )
                customer_id = int(cur.lastrowid)
                if phone:
                    mobile.ensure_user(conn, customer_id)
            payload = {
                "customer_id": customer_id,
                "principal_minor": principal,
                "rate_type": "flat" if rate > 0 else "none",
                "rate": rate,
                "rate_unit": "month",
                "freq": "monthly",
                "count": months,
                "loan_date": loan_date,
                "start_date": start_date.isoformat(),
                "notes": str(item.get("notes") or ""),
                "src_id": src_id or None,
            }
            loan = create_loan(conn, payload)
            loan_id = int(loan["id"])
            last_pay_date = None
            for pay in item.get("payments") or []:
                if not isinstance(pay, dict):
                    continue
                amount = _safe_major(pay.get("amount"))
                if amount <= 0:
                    continue
                try:
                    pdate = date.fromisoformat(str(pay.get("date") or "")[:10]).isoformat()
                except ValueError:
                    pdate = today
                method = str(pay.get("method") or "Cash")
                if method == "Not specified":
                    method = "Cash"
                result = service._record_payment_in_txn(
                    conn, loan_id, amount, method, None, "owner", None, trace_id,
                    paid_at=f"{pdate}T12:00:00Z", paid_on=pdate, touch=True,
                )
                if "error" not in result:
                    last_pay_date = pdate
            if last_pay_date:
                _auto_sync_status(conn, loan_id, on_date=last_pay_date)
            matched_created.append(loan_id)
            added += 1
        events.emit(
            conn, "api", "ghostbook.lenddesk.imported",
            f"Imported {added} loan(s) from LendDesk backup",
            trace_id=trace_id, data={"added": added, "skipped": skipped},
        )
    return {"ok": True, "source": "lenddesk", "added": added, "skipped": skipped,
            "loan_ids": matched_created}


def _safe_major(value) -> int:
    if value in (None, ""):
        return 0
    try:
        return max(0, to_minor(str(value).replace(",", "").replace("₹", "").strip()))
    except ValueError:
        return 0


def restore_backup(conn: sqlite3.Connection, payload, *,
                   mode: str = "replace", filename: str | None = None,
                   trace_id: str | None = None) -> dict:
    """Restore a GhostBook backup (replace or merge) or import LendDesk loans."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            raise GhostBookError("backup is not valid JSON") from None
    if not isinstance(payload, dict):
        raise GhostBookError("backup must be a JSON object")
    # LendDesk v1 backups have loans and no parties envelope.
    if "parties" not in payload and isinstance(payload.get("loans"), list) and "app" not in payload:
        return _import_lenddesk(conn, payload, trace_id=trace_id)
    try:
        raw_payload, data = importer.validate_backup(payload)
    except ValueError as exc:
        raise GhostBookError(str(exc)) from None
    if mode not in {"replace", "merge"}:
        raise GhostBookError("mode must be replace or merge")
    with _txn(conn):
        if mode == "replace":
            _wipe_tables(conn)
            conn.execute("DELETE FROM meta WHERE key = ?", (PIN_KEY,))
        result = importer.import_ghostbook(
            conn, raw_payload, filename=filename, trace_id=trace_id,
        )
        if mode == "replace":
            settings = _settings_raw(conn)
            if str(data.get("business") or "").strip():
                settings["business"] = str(data["business"]).strip()[:120]
            backup_settings = data.get("settings")
            if isinstance(backup_settings, dict):
                for key in ("upi", "remind", "remindAt", "tplLoan", "tplKhata"):
                    if key in backup_settings and backup_settings[key] is not None:
                        settings[key] = backup_settings[key]
                if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(settings.get("remindAt") or "")):
                    settings["remindAt"] = "09:00"
                settings["remind"] = bool(settings.get("remind"))
            clock.set_setting(
                conn, SETTINGS_KEY, json.dumps(settings, ensure_ascii=False, sort_keys=True)
            )
    result["restore_mode"] = mode
    return result


def wipe_all(conn: sqlite3.Connection, trace_id: str | None = None) -> dict:
    """Delete every customer, loan, entry and snapshot; keep business settings."""
    with _txn(conn):
        counts = {}
        for table in ("customers", "loans", "khata_entries", "payments"):
            counts[table] = int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
        _wipe_tables(conn)
        events.emit(
            conn, "api", "ghostbook.wiped",
            "Deleted all GhostBook data (settings kept)",
            trace_id=trace_id, data=counts,
        )
    return {"deleted": True, "counts": counts}


def export_csv(conn: sqlite3.Connection, kind: str) -> tuple[str, str]:
    if kind not in {"loans", "payments", "khata"}:
        raise GhostBookError("kind must be loans, payments or khata")
    today = _today(conn)

    def money(minor: int) -> str:
        return f"{int(minor) / 100:.2f}"

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    if kind == "loans":
        writer.writerow([
            "Borrower", "Phone", "Loan date", "Principal", "Interest type",
            "Rate %", "Rate per", "Frequency", "Instalments", "Instalment amount",
            "Total payable", "Paid", "Outstanding", "Overdue", "Days overdue",
            "Status", "Guarantor", "Collateral", "Notes",
        ])
        rows = conn.execute(
            "SELECT l.*, c.name AS borrower_name, c.phone AS borrower_phone,"
            " c.address AS borrower_address, c.party_type AS borrower_type"
            " FROM loans l JOIN customers c ON c.id = l.customer_id ORDER BY l.id"
        ).fetchall()
        for row in rows:
            item = _serialize_loan(conn, row, today)
            terms = item["terms"]
            gu = terms["guarantor"]
            guarantor = f"{gu['name']} {gu['phone']}".strip() if gu else ""
            writer.writerow([
                item["borrower"]["name"], item["borrower"]["phone"], item["loan_date"],
                money(item["principal_minor"]), terms["rate_type"], terms["rate"],
                terms["rate_unit"], terms["freq"], terms["count"],
                money(item["emi_minor"]), money(item["payable_minor"]),
                money(item["paid_minor"]), money(item["outstanding_minor"]),
                money(item["overdue_minor"]), item["days_over"], item["status"],
                guarantor, item["collateral"], item["notes"],
            ])
        filename = f"GhostBook-loans-{today.isoformat()}.csv"
    elif kind == "payments":
        writer.writerow([
            "Date", "Borrower", "Phone", "Loan date", "Loan amount", "Amount",
            "Method", "Note",
        ])
        rows = conn.execute(
            "SELECT p.amount_minor, p.method, p.note,"
            " COALESCE(p.paid_on, substr(p.paid_at, 1, 10)) AS paid_on,"
            " l.principal_minor, l.start_date, c.name, c.phone"
            " FROM payments p JOIN loans l ON l.id = p.loan_id"
            " JOIN customers c ON c.id = l.customer_id"
            " ORDER BY paid_on, p.id"
        ).fetchall()
        for row in rows:
            writer.writerow([
                row["paid_on"], row["name"], row["phone"] or "", row["start_date"],
                money(row["principal_minor"]), money(row["amount_minor"]),
                row["method"] or "", row["note"] or "",
            ])
        filename = f"GhostBook-payments-{today.isoformat()}.csv"
    else:
        writer.writerow(["Date", "Name", "Type", "Phone", "Gave/Paid", "Got/Bought", "Note"])
        rows = conn.execute(
            "SELECT e.entry_date, e.kind, e.amount_minor, e.note, c.name, c.party_type,"
            " c.phone FROM khata_entries e JOIN customers c ON c.id = e.customer_id"
            " ORDER BY e.entry_date, e.id"
        ).fetchall()
        for row in rows:
            writer.writerow([
                row["entry_date"], row["name"], row["party_type"] or "customer",
                row["phone"] or "",
                money(row["amount_minor"]) if row["kind"] == "gave" else "",
                money(row["amount_minor"]) if row["kind"] == "got" else "",
                row["note"] or "",
            ])
        filename = f"GhostBook-khata-{today.isoformat()}.csv"
    return filename, "\ufeff" + buffer.getvalue()
