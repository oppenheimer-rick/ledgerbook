"""Idempotent GhostBook v2 backup importer.

A GhostBook backup is a JSON object::

    {
      "app": "GhostBook",
      "version": 2,
      "exported": "2026-12-15T10:00:00.000Z",
      "data": {
        "business": "My Business",
        "parties": [{"id", "name", "phone", "type", "created", "address"}],
        "entries": [{"id", "pid", "kind", "amount", "note", "date", "ts"}],
        "loans": [{
          "id", "pid", "principal", "rateType", "rate", "rateUnit", "freq",
          "count", "start", "date", "skipSun", "fee", "lateFee", "guarantor",
          "collateral", "notes", "payments": [...], "charges": [...],
          "waived", "status", "created", "closedOn"
        }]
      }
    }

Money in the backup is already integer paise.  Client ``date`` fields are
date-only facts and ``ts``/``created`` fields are epoch milliseconds, converted
to UTC ``Z`` ISO timestamps.  The raw backup is stored once per content hash in
``backup_imports`` alongside ``exported_at``, ``received_at``, ``imported_at``
and ``data_updated_at``.  Every imported entity keeps ``source='ghostbook'``
and its original ``source_id`` so re-importing the same backup (or a later
export with overlapping rows) updates instead of duplicating.  Payments go
through the service layer's FIFO allocator, so ledger balances remain derived
facts.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone

from . import clock, events, mobile, service
from .db import add_months
from .money import from_minor, pct_to_bps
from .phone import normalize_phone

SOURCE = "ghostbook"


# ── parsing / validation ───────────────────────────────────────────────────
def _js_round(value: float) -> int:
    """JavaScript ``Math.round`` for non-negative values (half up)."""
    return int(math.floor(float(value) + 0.5))


def parse_epoch_ms(value) -> str | None:
    """Convert an epoch-millisecond (or second) client stamp to UTC ``…Z``."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, bool):
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    if number > 1e11:
        seconds = number / 1000.0
    elif number > 1e9:
        seconds = number
    else:
        # Tiny numbers are not plausible epoch stamps; treat as ms anyway.
        seconds = number / 1000.0
    try:
        dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return clock.to_iso(dt)


def parse_date(value) -> str | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def parse_exported(value) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return parse_epoch_ms(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return clock.to_iso(clock.parse_iso(text))
    except ValueError as exc:
        raise ValueError(f"invalid backup exported timestamp: {value!r}") from exc


def validate_backup(payload) -> tuple[dict, dict]:
    """Validate the exact GhostBook v2 backup envelope and return (raw, data)."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError) as exc:
            raise ValueError("backup is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("backup must be a JSON object")
    # Accept a small wrapper used by HTTP/form uploads without hiding the shape.
    if "app" not in payload and "data" not in payload:
        for key in ("backup", "payload", "ghostbook"):
            if isinstance(payload.get(key), dict):
                payload = payload[key]
                break
    app = str(payload.get("app") or "").strip()
    if app.lower() != "ghostbook":
        raise ValueError("not a GhostBook backup: app must be GhostBook")
    version_raw = payload.get("version")
    try:
        version = int(version_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("not a GhostBook backup: missing version") from exc
    if version != 2:
        raise ValueError(f"unsupported GhostBook backup version: {version}")
    if "exported" not in payload:
        raise ValueError("not a GhostBook backup: missing exported timestamp")
    parse_exported(payload.get("exported"))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("not a GhostBook backup: data object is missing")
    for field in ("parties", "entries", "loans"):
        if field not in data or not isinstance(data[field], list):
            raise ValueError(f"not a GhostBook backup: data.{field} must be a list")
    return payload, data


def _parse_money(value, *, allow_zero: bool = False) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            text = value.strip().replace(",", "")
            number = float(text) if any(c in text for c in ".eE") else int(text)
        else:
            number = value
        if isinstance(number, float):
            if not math.isfinite(number):
                return None
            # GhostBook stores integer paise; tolerate a JSON number like 1200.0.
            if abs(number - round(number)) > 1e-6:
                return None
            number = int(round(number))
        number = int(number)
    except (TypeError, ValueError):
        return None
    if number < 0 or (number == 0 and not allow_zero):
        return None
    return number


# ── GhostBook loan schedule (ported from its JS rule engine) ───────────────
def _period_rate(loan: dict) -> float:
    rate_type = str(loan.get("rateType") or "flat").lower()
    if rate_type == "none":
        return 0.0
    try:
        rate = float(loan.get("rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    r = rate / 100.0
    if str(loan.get("rateUnit") or "month").lower() == "year":
        r /= 12.0
    freq = str(loan.get("freq") or "monthly").lower()
    if freq == "weekly":
        r = r * 12.0 / 52.0
    elif freq == "daily":
        r = r * 12.0 / 365.0
    return r


def _dow(day: date) -> int:
    return (day.weekday() + 1) % 7  # Python Monday=0; JS Sunday=0


def _due_dates(loan: dict) -> list[date]:
    start = date.fromisoformat(str(loan.get("start"))[:10])
    count = int(loan.get("count") or 0)
    freq = str(loan.get("freq") or "monthly").lower()
    skip_sun = bool(loan.get("skipSun"))
    out: list[date] = []
    cur = start
    if freq == "daily" and skip_sun and _dow(cur) == 0:
        cur = cur + timedelta(days=1)
    for k in range(count):
        if freq == "monthly":
            out.append(add_months(start, k))
        elif freq == "weekly":
            out.append(start + timedelta(days=7 * k))
        else:
            if k > 0:
                cur = cur + timedelta(days=1)
                if skip_sun and _dow(cur) == 0:
                    cur = cur + timedelta(days=1)
            out.append(cur)
    return out


def compute_schedule(loan: dict) -> list[dict]:
    """Derive the ledger instalment rows from a GhostBook loan's terms.

    Matches GhostBook's own ``computeSchedule``: rules are rounded the same way
    and the final row absorbs any rounding remainder so the total equals the
    payable amount.  All output amounts are integer paise.
    """
    principal = _parse_money(loan.get("principal"))
    try:
        count = int(loan.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if not principal or count < 1 or count > 5000:
        raise ValueError("invalid GhostBook loan terms")
    start = parse_date(loan.get("start"))
    if not start:
        raise ValueError("invalid GhostBook loan start date")
    clean_loan = dict(loan)
    clean_loan["start"] = start
    clean_loan["count"] = count
    n = max(1, count)
    rate_type = str(loan.get("rateType") or "flat").lower()
    r = _period_rate(clean_loan)
    dates = _due_dates(clean_loan)
    rows: list[dict] = []
    if rate_type == "reducing" and r > 0:
        f = (1.0 + r) ** n
        emi = max(100, _js_round(principal * r * f / (f - 1.0) / 100.0) * 100)
        bal = principal
        for k in range(n):
            interest = _js_round(bal * r)
            if k == n - 1:
                pr = bal
            else:
                pr = min(bal, max(0, emi - interest))
            bal -= pr
            amount = pr + interest
            rows.append({
                "seq": k + 1, "due_date": dates[k].isoformat(),
                "principal_minor": int(pr), "interest_minor": int(interest),
                "amount_minor": int(amount),
            })
    else:
        interest_total = (
            _js_round(principal * r * n) if rate_type == "flat" and r > 0 else 0
        )
        total = principal + interest_total
        each = _js_round(total / n / 100.0) * 100
        if each * (n - 1) > total or each <= 0:
            each = total // n
        each_interest = _js_round(interest_total / n)
        acc_total = 0
        acc_interest = 0
        for k in range(n):
            if k == n - 1:
                amount = total - acc_total
                interest = interest_total - acc_interest
            else:
                amount = min(each, total - acc_total)
                interest = each_interest
            amount = max(0, int(amount))
            interest = max(0, min(int(interest), amount))
            acc_total += amount
            acc_interest += interest
            rows.append({
                "seq": k + 1, "due_date": dates[k].isoformat(),
                "principal_minor": amount - interest,
                "interest_minor": interest,
                "amount_minor": amount,
            })
    return rows


# ── helpers ────────────────────────────────────────────────────────────────
def _source_id(value, fallback: str) -> str:
    if value is None or str(value).strip() == "":
        return fallback
    return str(value).strip()


def _unique_email(conn: sqlite3.Connection, source_id: str) -> str:
    slug = "".join(ch for ch in source_id.lower() if ch.isalnum())[:28] or "party"
    base = f"ghostbook.{slug}@import.local"
    email = base
    suffix = 1
    while conn.execute("SELECT 1 FROM customers WHERE email = ?", (email,)).fetchone():
        suffix += 1
        email = f"ghostbook.{slug}.{suffix}@import.local"
    return email


def _customer_id_for_party(conn: sqlite3.Connection, party: dict, provenance: dict,
                           stats: dict) -> int | None:
    sid = _source_id(party.get("id"), "")
    if not sid:
        stats["skipped"]["parties"] += 1
        return None
    name = str(party.get("name") or "").strip()
    if not name:
        stats["skipped"]["parties"] += 1
        return None
    phone = str(party.get("phone") or "").strip() or None
    normalized = normalize_phone(phone) or None
    party_type = str(party.get("type") or "customer").strip().lower()
    if party_type not in {"customer", "supplier"}:
        party_type = "customer"
    address = str(party.get("address") or "").strip() or None
    created_iso = parse_epoch_ms(party.get("created")) or provenance["imported_at"]

    existing = conn.execute(
        "SELECT id, source, source_id, name FROM customers"
        " WHERE source = ? AND source_id = ?",
        (SOURCE, sid),
    ).fetchone()
    matched_by_phone = False
    if not existing and normalized:
        existing = conn.execute(
            "SELECT id, source, source_id, name FROM customers WHERE phone_normalized = ?"
            " ORDER BY id LIMIT 1", (normalized,)
        ).fetchone()
        if not existing:
            for row in conn.execute(
                "SELECT id, source, source_id, name, phone FROM customers"
                " WHERE phone IS NOT NULL AND phone != '' ORDER BY id"
            ).fetchall():
                if normalize_phone(row["phone"]) == normalized:
                    existing = row
                    break
        if existing:
            matched_by_phone = True

    if existing:
        customer_id = int(existing["id"])
        new_source, new_sid, new_name = SOURCE, sid, name
        # Two GhostBook parties can share a phone number.  They map to one
        # customer, but the first reference id/name is kept stable so
        # re-imports do not churn provenance.
        if matched_by_phone and existing["source_id"]:
            new_source = existing["source"]
            new_sid = existing["source_id"]
            new_name = existing["name"] or name
        conn.execute(
            "UPDATE customers SET name = ?, phone = COALESCE(?, phone),"
            " party_type = ?, address = COALESCE(?, address),"
            " phone_normalized = COALESCE(?, phone_normalized),"
            " source = ?, source_id = ?, exported_at = ?, received_at = ?,"
            " imported_at = ?, data_updated_at = ? WHERE id = ?",
            (new_name, phone, party_type, address, normalized, new_source, new_sid,
             provenance["exported_at"], provenance["received_at"],
             provenance["imported_at"], created_iso, customer_id),
        )
        stats["updated"]["customers"] += 1
        if matched_by_phone:
            stats["deduped"]["customers"] += 1
        else:
            stats["existing"]["customers"] += 1
        return customer_id

    email = _unique_email(conn, sid)
    cur = conn.execute(
        "INSERT INTO customers (name, email, phone, party_type, address, phone_normalized,"
        " source, source_id, exported_at, received_at, imported_at, data_updated_at,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, email, phone, party_type, address, normalized, SOURCE, sid,
         provenance["exported_at"], provenance["received_at"],
         provenance["imported_at"], created_iso, created_iso),
    )
    stats["created"]["customers"] += 1
    return int(cur.lastrowid)


def _loan_meta_json(loan: dict) -> str:
    meta = {k: v for k, v in loan.items() if k not in {"payments", "charges"}}
    return json.dumps(meta, ensure_ascii=False, sort_keys=True, default=str)


def _upsert_loan(conn: sqlite3.Connection, loan: dict, customer_id: int,
                 provenance: dict, stats: dict) -> int | None:
    sid = _source_id(loan.get("id"), "")
    if not sid:
        stats["skipped"]["loans"] += 1
        return None
    principal_minor = _parse_money(loan.get("principal"))
    if not principal_minor:
        stats["skipped"]["loans"] += 1
        return None
    try:
        schedule_rows = compute_schedule(loan)
    except (ValueError, KeyError, TypeError):
        stats["skipped"]["loans"] += 1
        return None
    if not schedule_rows or any(row["amount_minor"] <= 0 for row in schedule_rows):
        stats["skipped"]["loans"] += 1
        return None
    try:
        count = int(loan.get("count") or len(schedule_rows))
    except (TypeError, ValueError):
        stats["skipped"]["loans"] += 1
        return None
    rate_type = str(loan.get("rateType") or "flat").strip().lower()
    try:
        rate_value = float(loan.get("rate") or 0)
    except (TypeError, ValueError):
        rate_value = 0.0
    if rate_type == "none":
        annual_pct = 0.0
    else:
        annual_pct = rate_value * 12.0 if str(loan.get("rateUnit") or "month").lower() == "month" else rate_value
    annual_bps = max(0, pct_to_bps(round(annual_pct, 4))) if annual_pct else 0
    loan_date = parse_date(loan.get("date")) or parse_date(loan.get("start")) or provenance["imported_at"][:10]
    status_raw = str(loan.get("status") or "active").strip().lower()
    status = "closed" if status_raw in {"closed", "settled"} else "active"
    fee_minor = _parse_money(loan.get("fee"), allow_zero=True) or 0
    late_fee_minor = _parse_money(loan.get("lateFee"), allow_zero=True) or 0
    waived_minor = _parse_money(loan.get("waived"), allow_zero=True) or 0
    created_candidates = [parse_epoch_ms(loan.get("created"))]
    for pay in loan.get("payments") or []:
        if isinstance(pay, dict):
            created_candidates.append(parse_epoch_ms(pay.get("ts")))
    for charge in loan.get("charges") or []:
        if isinstance(charge, dict):
            created_candidates.append(parse_epoch_ms(charge.get("ts")))
    stamps = [s for s in created_candidates if s]
    created_iso = parse_epoch_ms(loan.get("created")) or provenance["imported_at"]
    data_updated_at = max(stamps) if stamps else created_iso
    meta_json = _loan_meta_json(loan)

    existing = conn.execute(
        "SELECT id FROM loans WHERE source = ? AND source_id = ?", (SOURCE, sid)
    ).fetchone()
    if existing:
        loan_id = int(existing["id"])
        conn.execute(
            "UPDATE loans SET customer_id = ?, product = ?, principal_minor = ?,"
            " annual_rate_bps = ?, term_months = ?, start_date = ?, status = ?,"
            " source = ?, source_id = ?, gb_meta_json = ?, fee_minor = ?,"
            " late_fee_minor = ?, waived_minor = ?, exported_at = ?, received_at = ?,"
            " imported_at = ?, data_updated_at = ? WHERE id = ?",
            (customer_id, "ghostbook", principal_minor, annual_bps, count, loan_date,
             status, SOURCE, sid, meta_json, fee_minor, late_fee_minor, waived_minor,
             provenance["exported_at"], provenance["received_at"],
             provenance["imported_at"], data_updated_at, loan_id),
        )
        stats["updated"]["loans"] += 1
        stats["existing"]["loans"] += 1
    else:
        cur = conn.execute(
            "INSERT INTO loans (customer_id, product, principal_minor, annual_rate_bps,"
            " term_months, start_date, currency, status, source, source_id, gb_meta_json,"
            " fee_minor, late_fee_minor, waived_minor, exported_at, received_at,"
            " imported_at, data_updated_at, created_at)"
            " VALUES (?, 'ghostbook', ?, ?, ?, ?, 'INR', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (customer_id, principal_minor, annual_bps, count, loan_date, status,
             SOURCE, sid, meta_json, fee_minor, late_fee_minor, waived_minor,
             provenance["exported_at"], provenance["received_at"],
             provenance["imported_at"], data_updated_at, created_iso),
        )
        loan_id = int(cur.lastrowid)
        stats["created"]["loans"] += 1

    # Derived instalments are upserted by (loan_id, seq) and keep provenance.
    existing_inst = {
        int(row["seq"]): int(row["id"])
        for row in conn.execute(
            "SELECT seq, id FROM installments WHERE loan_id = ?", (loan_id,)
        ).fetchall()
    }
    for row in schedule_rows:
        seq = int(row["seq"])
        inst_sid = f"{sid}:inst:{seq}"
        if seq in existing_inst:
            conn.execute(
                "UPDATE installments SET due_date = ?, amount_minor = ?, source = ?,"
                " source_id = ?, exported_at = ?, received_at = ?, imported_at = ?,"
                " data_updated_at = ? WHERE id = ?",
                (row["due_date"], row["amount_minor"], SOURCE, inst_sid,
                 provenance["exported_at"], provenance["received_at"],
                 provenance["imported_at"], data_updated_at, existing_inst[seq]),
            )
            stats["updated"]["installments"] += 1
        else:
            conn.execute(
                "INSERT INTO installments (loan_id, seq, due_date, amount_minor, currency,"
                " source, source_id, exported_at, received_at, imported_at, data_updated_at)"
                " VALUES (?, ?, ?, ?, 'INR', ?, ?, ?, ?, ?, ?)",
                (loan_id, seq, row["due_date"], row["amount_minor"], SOURCE,
                 inst_sid, provenance["exported_at"], provenance["received_at"],
                 provenance["imported_at"], data_updated_at),
            )
            stats["created"]["installments"] += 1

    # Preserve loan charges (late fees etc.) as provenance rows.
    for index, charge in enumerate(loan.get("charges") or []):
        if not isinstance(charge, dict):
            stats["skipped"]["charges"] += 1
            continue
        charge_sid = _source_id(charge.get("id"), f"{sid}:charge:{index + 1}")
        amount = _parse_money(charge.get("amount"))
        if not amount:
            stats["skipped"]["charges"] += 1
            continue
        charge_date = parse_date(charge.get("date")) or loan_date
        charge_ts = parse_epoch_ms(charge.get("ts")) or data_updated_at
        existing_charge = conn.execute(
            "SELECT id FROM loan_charges WHERE source = ? AND source_id = ?",
            (SOURCE, charge_sid),
        ).fetchone()
        if existing_charge:
            conn.execute(
                "UPDATE loan_charges SET loan_id = ?, amount_minor = ?, note = ?,"
                " charge_date = ?, exported_at = ?, received_at = ?, imported_at = ?,"
                " data_updated_at = ? WHERE id = ?",
                (loan_id, amount, str(charge.get("note") or "").strip() or None,
                 charge_date, provenance["exported_at"], provenance["received_at"],
                 provenance["imported_at"], charge_ts, existing_charge["id"]),
            )
            stats["updated"]["charges"] += 1
            stats["existing"]["charges"] += 1
        else:
            conn.execute(
                "INSERT INTO loan_charges (loan_id, amount_minor, note, charge_date,"
                " source, source_id, exported_at, received_at, imported_at,"
                " data_updated_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (loan_id, amount, str(charge.get("note") or "").strip() or None,
                 charge_date, SOURCE, charge_sid, provenance["exported_at"],
                 provenance["received_at"], provenance["imported_at"], charge_ts,
                 charge_ts or provenance["imported_at"]),
            )
            stats["created"]["charges"] += 1

    # Payments become receipts + FIFO allocations through the service rule.
    for index, pay in enumerate(loan.get("payments") or []):
        if not isinstance(pay, dict):
            stats["skipped"]["payments"] += 1
            continue
        pay_sid = _source_id(pay.get("id"), f"{sid}:payment:{index + 1}")
        amount = _parse_money(pay.get("amount"))
        if not amount:
            stats["skipped"]["payments"] += 1
            continue
        pay_date = parse_date(pay.get("date"))
        pay_ts = parse_epoch_ms(pay.get("ts"))
        if not pay_ts:
            if pay_date:
                pay_ts = f"{pay_date}T00:00:00Z"
            else:
                pay_ts = provenance["imported_at"]
        if not pay_date:
            pay_date = pay_ts[:10]
        idem = f"ghostbook:{sid}:pay:{pay_sid}"
        existing_payment = conn.execute(
            "SELECT id FROM payments WHERE idempotency_key = ?", (idem,)
        ).fetchone()
        if existing_payment:
            stats["existing"]["payments"] += 1
            stats["updated"]["payments"] += 1
            continue
        result = service.record_imported_payment(
            conn, loan_id, amount,
            method=str(pay.get("method") or "ghostbook").strip() or "ghostbook",
            paid_at=pay_ts,
            source=SOURCE,
            source_id=pay_sid,
            idempotency_key=idem,
            note=str(pay.get("note") or "").strip() or None,
            provenance={
                "exported_at": provenance["exported_at"],
                "received_at": provenance["received_at"],
                "imported_at": provenance["imported_at"],
                "data_updated_at": pay_ts,
            },
            trace_id=provenance.get("trace_id"),
            touch=False,
        )
        if "error" in result:
            stats["skipped"]["payments"] += 1
            continue
        stats["created"]["payments"] += 1
    return loan_id


def _upsert_khata_entry(conn: sqlite3.Connection, entry: dict, party_map: dict[str, int],
                        provenance: dict, stats: dict) -> None:
    sid = _source_id(entry.get("id"), "")
    if not sid:
        stats["skipped"]["khata_entries"] += 1
        return
    pid = _source_id(entry.get("pid"), "")
    customer_id = party_map.get(pid)
    if customer_id is None:
        stats["skipped"]["khata_entries"] += 1
        return
    kind = str(entry.get("kind") or "").strip().lower()
    if kind not in {"gave", "got"}:
        stats["skipped"]["khata_entries"] += 1
        return
    amount = _parse_money(entry.get("amount"))
    if not amount:
        stats["skipped"]["khata_entries"] += 1
        return
    entry_date = parse_date(entry.get("date"))
    if not entry_date:
        stats["skipped"]["khata_entries"] += 1
        return
    entry_ts = parse_epoch_ms(entry.get("ts")) or f"{entry_date}T00:00:00Z"
    existing = conn.execute(
        "SELECT id FROM khata_entries WHERE source = ? AND source_id = ?", (SOURCE, sid)
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE khata_entries SET customer_id = ?, party_source_id = ?, kind = ?,"
            " amount_minor = ?, note = ?, entry_date = ?, exported_at = ?,"
            " received_at = ?, imported_at = ?, data_updated_at = ? WHERE id = ?",
            (customer_id, pid, kind, amount, str(entry.get("note") or "").strip() or None,
             entry_date, provenance["exported_at"], provenance["received_at"],
             provenance["imported_at"], entry_ts, existing["id"]),
        )
        stats["updated"]["khata_entries"] += 1
        stats["existing"]["khata_entries"] += 1
    else:
        conn.execute(
            "INSERT INTO khata_entries (customer_id, party_source_id, kind, amount_minor,"
            " note, entry_date, source, source_id, exported_at, received_at, imported_at,"
            " data_updated_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (customer_id, pid, kind, amount, str(entry.get("note") or "").strip() or None,
             entry_date, SOURCE, sid, provenance["exported_at"], provenance["received_at"],
             provenance["imported_at"], entry_ts, entry_ts),
        )
        stats["created"]["khata_entries"] += 1


# ── public importer ────────────────────────────────────────────────────────
def import_ghostbook(conn: sqlite3.Connection, payload, *, filename: str | None = None,
                     raw_text: str | None = None, received_at: str | None = None,
                     imported_at: str | None = None,
                     trace_id: str | None = None) -> dict:
    """Validate, snapshot and idempotently import a GhostBook v2 backup."""
    raw_payload, data = validate_backup(payload)
    received_stamp = clock.to_iso(clock.parse_iso(received_at)) if received_at else clock.now_iso()
    exported_at = parse_exported(raw_payload.get("exported"))
    if raw_text is None:
        raw_text = json.dumps(raw_payload, ensure_ascii=False, separators=(",", ":"))
    content_sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    provenance = {
        "source": SOURCE,
        "exported_at": exported_at,
        "received_at": received_stamp,
        "imported_at": received_stamp,  # filled with the commit-time stamp below
        "trace_id": trace_id,
    }
    stats = {
        "created": {"customers": 0, "loans": 0, "installments": 0, "payments": 0,
                    "khata_entries": 0, "charges": 0, "mobile_users": 0},
        "updated": {"customers": 0, "loans": 0, "installments": 0, "payments": 0,
                    "khata_entries": 0, "charges": 0},
        "existing": {"customers": 0, "loans": 0, "payments": 0, "khata_entries": 0,
                     "charges": 0},
        "deduped": {"customers": 0},
        "skipped": {"parties": 0, "loans": 0, "payments": 0, "khata_entries": 0,
                    "charges": 0},
    }
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        # The commit-time import stamp is generated before writing rows so all
        # entities from one backup share one auditable timestamp.
        import_stamp = clock.to_iso(clock.parse_iso(imported_at)) if imported_at else clock.now_iso()
        provenance["imported_at"] = import_stamp

        stamp_candidates: list[str] = []
        party_map: dict[str, int] = {}
        customer_ids: list[int] = []
        for party in data["parties"]:
            if not isinstance(party, dict):
                stats["skipped"]["parties"] += 1
                continue
            party_ts = parse_epoch_ms(party.get("created"))
            if party_ts:
                stamp_candidates.append(party_ts)
            customer_id = _customer_id_for_party(conn, party, provenance, stats)
            if customer_id is None:
                continue
            pid = _source_id(party.get("id"), "")
            party_map[pid] = customer_id
            if customer_id not in customer_ids:
                customer_ids.append(customer_id)

        for loan in data["loans"]:
            if not isinstance(loan, dict):
                stats["skipped"]["loans"] += 1
                continue
            pid = _source_id(loan.get("pid"), "")
            customer_id = party_map.get(pid)
            if customer_id is None:
                stats["skipped"]["loans"] += 1
                continue
            loan_ts_candidates = [parse_epoch_ms(loan.get("created"))]
            for pay in loan.get("payments") or []:
                if isinstance(pay, dict):
                    loan_ts_candidates.append(parse_epoch_ms(pay.get("ts")))
            for charge in loan.get("charges") or []:
                if isinstance(charge, dict):
                    loan_ts_candidates.append(parse_epoch_ms(charge.get("ts")))
            stamp_candidates.extend(s for s in loan_ts_candidates if s)
            _upsert_loan(conn, loan, customer_id, provenance, stats)

        for entry in data["entries"]:
            if not isinstance(entry, dict):
                stats["skipped"]["khata_entries"] += 1
                continue
            if parse_epoch_ms(entry.get("ts")):
                stamp_candidates.append(parse_epoch_ms(entry.get("ts")))
            _upsert_khata_entry(conn, entry, party_map, provenance, stats)

        # Mobile accounts are provisioned for imported parties with a phone.
        for party in data["parties"]:
            if not isinstance(party, dict):
                continue
            customer_id = party_map.get(_source_id(party.get("id"), ""))
            if customer_id is None:
                continue
            before = conn.execute(
                "SELECT id FROM mobile_users WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            if mobile.ensure_user(conn, customer_id) and not before:
                stats["created"]["mobile_users"] += 1

        data_updated_at = max(stamp_candidates) if stamp_candidates else exported_at
        business_name = str(data.get("business") or "").strip() or None
        imported_at_final = import_stamp

        result = {
            "ok": True,
            "source": SOURCE,
            "filename": filename,
            "business": business_name,
            "exported_at": exported_at,
            "received_at": received_stamp,
            "imported_at": imported_at_final,
            "data_updated_at": data_updated_at,
            "provenance": {
                "source": SOURCE,
                "exported_at": exported_at,
                "received_at": received_stamp,
                "imported_at": imported_at_final,
                "data_updated_at": data_updated_at,
                "filename": filename,
            },
            "counts": {
                "parties": len(data["parties"]),
                "entries": len(data["entries"]),
                "loans": len(data["loans"]),
                "payments": sum(len(l.get("payments") or []) for l in data["loans"] if isinstance(l, dict)),
                "charges": sum(len(l.get("charges") or []) for l in data["loans"] if isinstance(l, dict)),
            },
            "created": stats["created"],
            "updated": stats["updated"],
            "existing": stats["existing"],
            "deduped": stats["deduped"],
            "skipped": stats["skipped"],
            # Convenient flat aliases for callers/tests.
            "customers": stats["created"]["customers"],
            "loans": stats["created"]["loans"],
            "installments": stats["created"]["installments"],
            "payments": stats["created"]["payments"],
            "khata_entries": stats["created"]["khata_entries"],
            "charges": stats["created"]["charges"],
            "mobile_users": stats["created"]["mobile_users"],
            "skipped_total": sum(stats["skipped"].values()),
            "idempotent_replay": all(v == 0 for v in stats["created"].values()),
        }

        # Snapshot one row per content hash; a re-import refreshes timestamps
        # while preserving the exact raw backup bytes.
        existing_snapshot = conn.execute(
            "SELECT id FROM backup_imports WHERE content_sha256 = ? ORDER BY id LIMIT 1",
            (content_sha,),
        ).fetchone()
        stats_json = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str)
        if existing_snapshot:
            backup_import_id = int(existing_snapshot["id"])
            conn.execute(
                "UPDATE backup_imports SET app = ?, version = ?, filename = COALESCE(?, filename),"
                " business = ?, exported_at = ?, received_at = ?, imported_at = ?,"
                " data_updated_at = ?, stats_json = ?, raw_json = ? WHERE id = ?",
                (str(raw_payload.get("app") or "GhostBook"), int(raw_payload.get("version") or 2),
                 filename, business_name, exported_at, received_stamp, imported_at_final,
                 data_updated_at, stats_json, raw_text, backup_import_id),
            )
            snapshot_reused = True
        else:
            cur = conn.execute(
                "INSERT INTO backup_imports (source, app, version, filename, content_sha256,"
                " business, exported_at, received_at, imported_at, data_updated_at,"
                " stats_json, raw_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (SOURCE, str(raw_payload.get("app") or "GhostBook"),
                 int(raw_payload.get("version") or 2), filename, content_sha,
                 business_name, exported_at, received_stamp, imported_at_final,
                 data_updated_at, stats_json, raw_text, imported_at_final),
            )
            backup_import_id = int(cur.lastrowid)
            snapshot_reused = False
        result["backup_import_id"] = backup_import_id
        result["import_id"] = backup_import_id
        result["content_sha256"] = content_sha
        result["snapshot_reused"] = snapshot_reused
        result["provenance"]["backup_import_id"] = backup_import_id

        # Refresh shadow meta fields (clock.last_updated + ghostbook freshness).
        clock.touch_data(conn, f"ghostbook:{filename or exported_at or content_sha[:12]}",
                         now=imported_at_final)
        for key, value in (
            ("ghostbook_last_imported_at", imported_at_final),
            ("ghostbook_received_at", received_stamp),
            ("ghostbook_exported_at", exported_at or ""),
            ("ghostbook_data_updated_at", data_updated_at or ""),
            ("ghostbook_last_file", filename or ""),
            ("ghostbook_business", business_name or ""),
            ("ghostbook_last_import_id", backup_import_id),
        ):
            clock.set_setting(conn, key, value)
        clock.set_setting(conn, "last_import_at", imported_at_final)
        clock.set_setting(conn, "last_import_source", filename or "ghostbook-backup")

        summary = (
            f"Imported GhostBook backup: {result['customers']} new customer(s),"
            f" {result['loans']} loan(s), {result['payments']} payment(s),"
            f" {result['khata_entries']} khata entry(ies)"
            + (f" from {filename}" if filename else "")
        )
        event_data = {
            "source": SOURCE,
            "filename": filename,
            "exported_at": exported_at,
            "received_at": received_stamp,
            "imported_at": imported_at_final,
            "data_updated_at": data_updated_at,
            "created": stats["created"],
            "skipped": stats["skipped"],
            "backup_import_id": backup_import_id,
            "idempotent_replay": result["idempotent_replay"],
        }
        events.emit(conn, "db", "data.imported", summary,
                    trace_id=trace_id, entity_type="ghostbook_backup",
                    entity_id=backup_import_id, data=event_data)
        events.emit(conn, "db", "ghostbook.imported", summary,
                    trace_id=trace_id, entity_type="ghostbook_backup",
                    entity_id=backup_import_id, data=event_data)

        if owns:
            conn.commit()
        return result
    except Exception:
        if owns:
            conn.rollback()
        raise


# ── freshness / status ─────────────────────────────────────────────────────
def freshness(conn: sqlite3.Connection) -> dict:
    """Latest phone-export freshness metadata for the control room/mobile app."""
    try:
        row = conn.execute(
            "SELECT id, source, app, version, filename, business, exported_at,"
            " received_at, imported_at, data_updated_at, content_sha256"
            " FROM backup_imports ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row:
        return {
            "source": None,
            "app": None,
            "version": None,
            "filename": None,
            "business": None,
            "exported_at": None,
            "received_at": None,
            "imported_at": None,
            "data_updated_at": None,
            "backup_import_id": None,
            "label": "No phone backup imported yet",
            "display": "No phone backup imported yet",
        }
    exported = row["exported_at"] or row["data_updated_at"]
    label = (
        f"Data as of phone export {exported or 'unknown'} · imported at server time"
        f" {row['imported_at']}"
    )
    return {
        "source": row["source"],
        "app": row["app"],
        "version": row["version"],
        "filename": row["filename"],
        "business": row["business"],
        "exported_at": row["exported_at"],
        "received_at": row["received_at"],
        "imported_at": row["imported_at"],
        "data_updated_at": row["data_updated_at"],
        "backup_import_id": row["id"],
        "content_sha256": row["content_sha256"],
        "label": label,
        "display": label,
        # Explicit pairing used by the UI copy.
        "exported_at_iso": row["exported_at"],
        "imported_at_iso": row["imported_at"],
        "server_time_is_import_time": True,
    }


def last_import(conn: sqlite3.Connection) -> dict | None:
    """Return the latest import metadata plus its raw snapshot size."""
    info = freshness(conn)
    if not info.get("backup_import_id"):
        return None
    row = conn.execute(
        "SELECT id, source, app, version, filename, content_sha256, business,"
        " exported_at, received_at, imported_at, data_updated_at, stats_json,"
        " raw_json FROM backup_imports WHERE id = ?",
        (info["backup_import_id"],),
    ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["raw_bytes"] = len((row["raw_json"] or "").encode("utf-8"))
    try:
        item["stats"] = json.loads(row["stats_json"] or "{}")
    except (TypeError, ValueError):
        item["stats"] = {}
    item.pop("raw_json", None)
    item.update({k: info[k] for k in ("label", "display")})
    return item
