"""Mobile (LedgerBook Khata) accounts, sessions and read-only dashboard.

Imported GhostBook parties become mobile users automatically.  A user signs in
with their phone number and either their configured credential or (until the
operator sets one) the last four digits of their phone number.  Sessions are
random bearer tokens stored in SQLite; the dashboard only ever exposes the
signed-in customer's own loans, khata entries and delivered messages.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import timedelta

from . import clock, service
from .money import from_minor, format_minor
from .phone import digits_only, normalize_phone, phone_candidates

SESSION_DAYS = 30


class AccountExistsError(ValueError):
    """Raised when a self-service signup targets an already-activated account."""


# ── credentials / sessions ─────────────────────────────────────────────────
def _new_salt() -> str:
    return secrets.token_hex(12)


def _hash_credential(credential: str, salt: str) -> str:
    material = f"{salt}:{credential}".encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", material, bytes.fromhex(salt), 50_000).hex()


def _verify_hash(credential: str, salt: str | None, expected: str | None) -> bool:
    if not salt or not expected:
        return False
    return secrets.compare_digest(_hash_credential(credential, salt), expected)


def _customer_row(conn: sqlite3.Connection, customer_id: int):
    return conn.execute(
        "SELECT id, name, email, phone, party_type, address, phone_normalized,"
        " source, source_id, created_at FROM customers WHERE id = ?",
        (int(customer_id),),
    ).fetchone()


def _user_dict(row) -> dict:
    return {
        "id": row["id"],
        "customer_id": row["customer_id"],
        "phone": row["phone"],
        "phone_normalized": row["phone_normalized"],
        "display_name": row["display_name"],
        "role": row["role"],
        "credential_set": bool(row["credential_hash"]),
        "created_at": row["created_at"],
    }


def ensure_user(conn: sqlite3.Connection, customer_id: int) -> int | None:
    """Create (or return) the mobile account for a customer with a phone."""
    customer = _customer_row(conn, customer_id)
    if not customer:
        return None
    normalized = normalize_phone(customer["phone"]) or normalize_phone(customer["phone_normalized"])
    if not normalized:
        return None
    existing = conn.execute(
        "SELECT id FROM mobile_users WHERE customer_id = ?", (int(customer_id),)
    ).fetchone()
    if existing:
        return int(existing["id"])
    conflict = conn.execute(
        "SELECT id, customer_id FROM mobile_users WHERE phone_normalized = ?", (normalized,)
    ).fetchone()
    if conflict:
        if int(conflict["customer_id"]) == int(customer_id):
            return int(conflict["id"])
        # Another account already owns this number (dedupe should prevent it);
        # do not silently attach one customer's identity to another.
        return None
    now = clock.now_iso()
    cur = conn.execute(
        "INSERT INTO mobile_users (customer_id, phone, phone_normalized, display_name,"
        " role, created_at, updated_at) VALUES (?, ?, ?, ?, 'customer', ?, ?)",
        (int(customer_id), customer["phone"], normalized, customer["name"], now, now),
    )
    conn.execute(
        "UPDATE customers SET phone_normalized = ? WHERE id = ? AND"
        " (phone_normalized IS NULL OR phone_normalized = '')",
        (normalized, int(customer_id)),
    )
    return int(cur.lastrowid)


def _find_customer_by_phone(conn: sqlite3.Connection, phone: str):
    normalized = normalize_phone(phone)
    if not normalized:
        return None
    row = conn.execute(
        "SELECT c.* FROM customers c JOIN mobile_users u ON u.customer_id = c.id"
        " WHERE u.phone_normalized = ? LIMIT 1", (normalized,)
    ).fetchone()
    if row:
        return row
    row = conn.execute(
        "SELECT * FROM customers WHERE phone_normalized = ? LIMIT 1", (normalized,)
    ).fetchone()
    if row:
        return row
    # Fallback for rows created by older code without a stored normalised phone.
    for candidate in conn.execute(
        "SELECT * FROM customers WHERE phone IS NOT NULL AND phone != '' ORDER BY id"
    ).fetchall():
        if normalize_phone(candidate["phone"]) == normalized:
            return candidate
    return None


def _default_credential_ok(customer, credential: str) -> bool:
    entered = str(credential or "").strip()
    if not entered:
        return False
    accepted = set()
    for value in (customer["phone"], customer["phone_normalized"]):
        accepted |= phone_candidates(value)
    entered_digits = digits_only(entered)
    return entered in accepted or (entered_digits and entered_digits in accepted)


def _create_session_payload(conn: sqlite3.Connection, user_id: int,
                            customer: sqlite3.Row) -> dict:
    """Create a bearer session for an authenticated mobile user."""
    user = conn.execute("SELECT * FROM mobile_users WHERE id = ?", (int(user_id),)).fetchone()
    now = clock.now_iso()
    expires = clock.to_iso(clock.now_utc() + timedelta(days=SESSION_DAYS))
    token = "mob_" + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO mobile_sessions (token, user_id, created_at, expires_at, last_seen_at)"
        " VALUES (?, ?, ?, ?, ?)", (token, user_id, now, expires, now),
    )
    conn.commit()
    user_payload = _user_dict(user)
    customer_payload = {k: customer[k] for k in (
        "id", "name", "email", "phone", "party_type", "address", "source", "source_id"
    ) if k in customer.keys()}
    return {
        "ok": True,
        "token": token,
        "session_token": token,
        "access_token": token,
        "expires_at": expires,
        "user": user_payload,
        "customer": customer_payload,
    }


def login(conn: sqlite3.Connection, phone: str, credential: str) -> dict | None:
    """Validate phone + credential and create a bearer session."""
    customer = _find_customer_by_phone(conn, phone)
    if not customer:
        return None
    user_id = ensure_user(conn, int(customer["id"]))
    if not user_id:
        return None
    user = conn.execute("SELECT * FROM mobile_users WHERE id = ?", (user_id,)).fetchone()
    entered = str(credential or "").strip()
    if not entered:
        return None
    if user["credential_hash"]:
        ok = _verify_hash(entered, user["credential_salt"], user["credential_hash"])
    else:
        ok = _default_credential_ok(customer, entered)
    if not ok:
        return None
    return _create_session_payload(conn, user_id, customer)


def _unique_signup_email(conn: sqlite3.Connection, normalized: str) -> str:
    base = f"mobile.{normalized}@signup.local"
    email = base
    suffix = 1
    while conn.execute("SELECT 1 FROM customers WHERE email = ?", (email,)).fetchone():
        suffix += 1
        email = f"mobile.{normalized}.{suffix}@signup.local"
    return email


def signup(conn: sqlite3.Connection, *, name: str, phone: str, credential: str) -> dict:
    """Create (or activate) a LedgerBook (Khata) account and sign in immediately.

    If the phone already belongs to an imported GhostBook customer that has no
    PIN yet, signup activates that customer with the chosen PIN so imported
    rows appear on the dashboard.  A brand-new phone gets a fresh customer row
    that can later absorb a GhostBook backup by phone dedupe.
    """
    clean_name = str(name or "").strip()[:120]
    raw_phone = str(phone or "").strip()
    normalized = normalize_phone(raw_phone)
    entered = str(credential or "").strip()
    if len(digits_only(normalized)) < 7:
        raise ValueError("enter a valid phone number (at least 7 digits)")
    if len(entered) < 4:
        raise ValueError("PIN / credential must be at least 4 characters")
    if len(entered) > 128:
        raise ValueError("PIN / credential is too long")

    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        now = clock.now_iso()
        customer = _find_customer_by_phone(conn, raw_phone)
        activated = False
        if customer:
            user_id = ensure_user(conn, int(customer["id"]))
            if not user_id:
                raise ValueError("could not create a mobile account for this phone")
            user = conn.execute(
                "SELECT * FROM mobile_users WHERE id = ?", (user_id,)
            ).fetchone()
            if user["credential_hash"]:
                raise AccountExistsError("An account already exists for this phone. Sign in instead.")
            if not clean_name:
                clean_name = customer["name"]
            activated = True
        else:
            if not clean_name:
                raise ValueError("name is required to create a new account")
            cur = conn.execute(
                "INSERT INTO customers (name, email, phone, party_type, phone_normalized,"
                " source, created_at) VALUES (?, ?, ?, 'customer', ?, 'signup', ?)",
                (clean_name, _unique_signup_email(conn, normalized), raw_phone,
                 normalized, now),
            )
            customer_id = int(cur.lastrowid)
            user_id = ensure_user(conn, customer_id)
            if not user_id:
                raise ValueError("could not create a mobile account for this phone")
        salt = _new_salt()
        conn.execute(
            "UPDATE mobile_users SET display_name = ?, credential_salt = ?,"
            " credential_hash = ?, updated_at = ? WHERE id = ?",
            (clean_name or None, salt, _hash_credential(entered, salt), now, user_id),
        )
        if clean_name and activated:
            # Keep the imported customer's ledger name, but let the login show
            # the name the user typed if the imported one is missing.
            pass
        customer = conn.execute(
            "SELECT * FROM customers WHERE id = (SELECT customer_id FROM mobile_users WHERE id = ?)",
            (user_id,),
        ).fetchone()
        payload = _create_session_payload(conn, user_id, customer)
        payload["signup"] = True
        payload["activated_existing"] = activated
        return payload
    except Exception:
        if owns:
            conn.rollback()
        raise


def ensure_demo_account(conn: sqlite3.Connection, *, phone: str = "9000000001",
                        credential: str = "1234",
                        name: str | None = None) -> dict:
    """Provision a ready-to-use synthetic demo login on a demo database.

    It reuses the first seeded customer that has a loan so the dashboard shows
    real calculated numbers, and attaches a clean demo phone + PIN.
    """
    normalized = normalize_phone(phone)
    if len(digits_only(normalized)) < 7:
        raise ValueError("demo phone must contain at least 7 digits")
    now = clock.now_iso()
    customer = _find_customer_by_phone(conn, phone)
    if not customer:
        row = conn.execute(
            "SELECT c.* FROM customers c WHERE EXISTS ("
            " SELECT 1 FROM loans l WHERE l.customer_id = c.id)"
            " ORDER BY c.id LIMIT 1"
        ).fetchone()
        if not row:
            email = _unique_signup_email(conn, normalized)
            cur = conn.execute(
                "INSERT INTO customers (name, email, phone, party_type, phone_normalized,"
                " source, created_at) VALUES (?, ?, ?, 'customer', ?, 'demo', ?)",
                (name or "Demo Customer", email, phone, normalized, now),
            )
            customer_id = int(cur.lastrowid)
        else:
            customer_id = int(row["id"])
            conn.execute(
                "UPDATE customers SET phone = ?, phone_normalized = ?,"
                " source = CASE WHEN source = 'local' THEN 'demo' ELSE source END"
                " WHERE id = ?", (phone, normalized, customer_id),
            )
        customer = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    user_id = ensure_user(conn, int(customer["id"]))
    if not user_id:
        raise ValueError("could not create demo mobile account")
    salt = _new_salt()
    display = name or customer["name"] or "Demo Customer"
    conn.execute(
        "UPDATE mobile_users SET display_name = ?, credential_salt = ?,"
        " credential_hash = ?, updated_at = ? WHERE id = ?",
        (display, salt, _hash_credential(credential, salt), now, user_id),
    )
    conn.commit()
    return {
        "ok": True,
        "phone": phone,
        "phone_normalized": normalized,
        "credential": credential,
        "customer_id": int(customer["id"]),
        "user_id": user_id,
        "name": display,
    }


def resolve_session(conn: sqlite3.Connection, token: str | None) -> dict | None:
    if not token:
        return None
    row = conn.execute(
        "SELECT s.token, s.created_at, s.expires_at, s.last_seen_at,"
        " u.id AS user_id, u.customer_id, u.phone AS user_phone,"
        " u.phone_normalized, u.display_name, u.role, u.credential_hash,"
        " u.created_at AS user_created_at,"
        " c.id AS customer_id, c.name, c.email, c.phone, c.party_type, c.address,"
        " c.source, c.source_id"
        " FROM mobile_sessions s JOIN mobile_users u ON u.id = s.user_id"
        " JOIN customers c ON c.id = u.customer_id WHERE s.token = ?",
        (token,),
    ).fetchone()
    if not row:
        return None
    if row["expires_at"]:
        try:
            if clock.parse_iso(row["expires_at"]) < clock.now_utc():
                conn.execute("DELETE FROM mobile_sessions WHERE token = ?", (token,))
                conn.commit()
                return None
        except ValueError:
            pass
    return {
        "token": row["token"],
        "session": {
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "last_seen_at": row["last_seen_at"],
        },
        "user": {
            "id": row["user_id"],
            "customer_id": row["customer_id"],
            "phone": row["user_phone"],
            "phone_normalized": row["phone_normalized"],
            "display_name": row["display_name"],
            "role": row["role"],
            "credential_set": bool(row["credential_hash"]),
            "created_at": row["user_created_at"],
        },
        "customer": {
            "id": row["customer_id"],
            "name": row["name"],
            "email": row["email"],
            "phone": row["phone"],
            "party_type": row["party_type"],
            "address": row["address"],
            "source": row["source"],
            "source_id": row["source_id"],
        },
    }


def logout(conn: sqlite3.Connection, token: str | None) -> bool:
    if not token:
        return False
    cur = conn.execute("DELETE FROM mobile_sessions WHERE token = ?", (token,))
    conn.commit()
    return cur.rowcount > 0


def list_users(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT u.*, c.name AS customer, c.party_type, c.source, c.source_id,"
        " (SELECT MAX(s.last_seen_at) FROM mobile_sessions s WHERE s.user_id = u.id)"
        "   AS last_login_at,"
        " (SELECT COUNT(*) FROM mobile_sessions s WHERE s.user_id = u.id)"
        "   AS login_count,"
        " (SELECT COUNT(*) FROM loans l WHERE l.customer_id = c.id) AS loan_count,"
        " (SELECT COALESCE(SUM(p.amount_minor), 0) FROM payments p"
        "   JOIN loans l ON l.id = p.loan_id WHERE l.customer_id = c.id)"
        "   AS loan_paid_minor,"
        " (SELECT COALESCE(SUM(k.amount_minor), 0) FROM khata_entries k"
        "   WHERE k.customer_id = c.id AND k.kind = 'got') AS khata_got_minor,"
        " (SELECT COALESCE(SUM(k.amount_minor), 0) FROM khata_entries k"
        "   WHERE k.customer_id = c.id AND k.kind = 'gave') AS khata_gave_minor"
        " FROM mobile_users u JOIN customers c ON c.id = u.customer_id"
        " ORDER BY u.created_at DESC, u.id DESC"
    ).fetchall()
    out = []
    for row in rows:
        item = _user_dict(row)
        item["customer"] = row["customer"]
        item["party_type"] = row["party_type"]
        item["source"] = row["source"]
        item["source_id"] = row["source_id"]
        # Onboarding/activity fields for the Business control room.
        item["joined_at"] = row["created_at"]
        item["date_joined"] = row["created_at"]
        item["last_login_at"] = row["last_login_at"]
        item["login_count"] = int(row["login_count"] or 0)
        item["loan_count"] = int(row["loan_count"] or 0)
        if str(row["party_type"] or "customer") == "supplier":
            item["amount_transferred_minor"] = int(row["khata_gave_minor"] or 0)
        else:
            item["amount_transferred_minor"] = (
                int(row["loan_paid_minor"] or 0) + int(row["khata_got_minor"] or 0)
            )
        digits = digits_only(row["phone_normalized"] or row["phone"])
        item["default_credential_hint"] = ("last 4 digits" if len(digits) >= 4 else "phone digits")
        item["default_credential_last4"] = digits[-4:] if not row["credential_hash"] and len(digits) >= 4 else None
        out.append(item)
    return out


def set_credential(conn: sqlite3.Connection, *, phone: str | None = None,
                   user_id: int | None = None, credential: str) -> dict:
    credential = str(credential or "").strip()
    if len(credential) < 3:
        raise ValueError("credential must be at least 3 characters")
    user = None
    if user_id is not None:
        user = conn.execute("SELECT * FROM mobile_users WHERE id = ?", (int(user_id),)).fetchone()
    elif phone:
        customer = _find_customer_by_phone(conn, phone)
        if customer:
            ensure_user(conn, int(customer["id"]))
            user = conn.execute(
                "SELECT u.* FROM mobile_users u WHERE u.customer_id = ?", (int(customer["id"]),)
            ).fetchone()
    if not user:
        raise ValueError("mobile account not found")
    salt = _new_salt()
    now = clock.now_iso()
    conn.execute(
        "UPDATE mobile_users SET credential_salt = ?, credential_hash = ?, updated_at = ?"
        " WHERE id = ?", (salt, _hash_credential(credential, salt), now, user["id"]),
    )
    conn.commit()
    return {"ok": True, "user_id": user["id"], "customer_id": user["customer_id"],
            "credential_set": True, "updated_at": now}


# ── dashboard ──────────────────────────────────────────────────────────────
def _money_fields(minor: int, prefix: str) -> dict:
    return {
        f"{prefix}_minor": int(minor),
        prefix: from_minor(minor),
        f"{prefix}_display": format_minor(minor),
    }


def dashboard(conn: sqlite3.Connection, customer_id: int, days_ahead: int = 7) -> dict | None:
    """Everything the signed-in Khata user should see for their own account."""
    from . import importer  # local import avoids a module cycle

    ledger = service.customer_ledger(conn, int(customer_id), days_ahead=days_ahead)
    if "error" in ledger:
        return None
    customer = ledger["customer"]
    loans = ledger["loans"]
    loan_paid_minor = int(conn.execute(
        "SELECT COALESCE(SUM(p.amount_minor), 0) AS n FROM payments p"
        " JOIN loans l ON l.id = p.loan_id WHERE l.customer_id = ?", (int(customer_id),)
    ).fetchone()["n"])
    loan_principal_minor = sum(int(loan["principal_minor"]) for loan in loans)
    outstanding_minor = sum(int(loan["outstanding_minor"]) for loan in loans)
    overdue_minor = 0
    settled = 0
    open_inst = 0
    next_due = None
    for loan in loans:
        for inst in loan["instalments"]:
            due = inst["due_date"]
            if inst["balance_minor"] <= 0:
                settled += 1
                continue
            open_inst += 1
            if inst["state"] == "overdue":
                overdue_minor += int(inst["balance_minor"])
            if next_due is None or due < next_due["due_date"]:
                next_due = {
                    "loan_id": loan["loan_id"],
                    "installment_id": inst["installment_id"],
                    "seq": inst["seq"],
                    "due_date": due,
                    "balance_minor": int(inst["balance_minor"]),
                    "balance": from_minor(inst["balance_minor"]),
                    "state": inst["state"],
                }

    khata_rows = conn.execute(
        "SELECT id, kind, amount_minor, note, entry_date, source, source_id,"
        " data_updated_at FROM khata_entries WHERE customer_id = ?"
        " ORDER BY entry_date, id", (int(customer_id),)
    ).fetchall()
    khata_entries = []
    gave_minor = 0
    got_minor = 0
    for row in khata_rows:
        amount = int(row["amount_minor"])
        if row["kind"] == "gave":
            gave_minor += amount
        else:
            got_minor += amount
        khata_entries.append({
            "id": row["id"],
            "kind": row["kind"],
            "amount_minor": amount,
            "amount": from_minor(amount),
            "amount_display": format_minor(amount),
            "note": row["note"],
            "date": row["entry_date"],
            "entry_date": row["entry_date"],
            "source": row["source"],
            "source_id": row["source_id"],
            "data_updated_at": row["data_updated_at"],
        })
    khata_balance_minor = gave_minor - got_minor
    party_type = str(customer.get("party_type") or "customer")

    if party_type == "supplier":
        # Money the business transferred to this supplier.
        amount_transferred_minor = gave_minor
    else:
        # Money this customer transferred to the business: loan receipts + khata received.
        amount_transferred_minor = loan_paid_minor + got_minor

    if overdue_minor > 0:
        account_state = "overdue"
    elif open_inst > 0:
        account_state = "due" if any(
            inst["state"] in {"due", "grace"}
            for loan in loans for inst in loan["instalments"]
            if inst["balance_minor"] > 0
        ) else "on_track"
    else:
        account_state = "settled"

    total_obligation_minor = loan_principal_minor + gave_minor
    progress_pct = (
        round(min(100.0, (loan_paid_minor + got_minor) * 100.0 / total_obligation_minor), 1)
        if total_obligation_minor > 0 else (100.0 if amount_transferred_minor >= 0 else 0.0)
    )
    freshness = importer.freshness(conn)
    summary = {
        **_money_fields(amount_transferred_minor, "amount_transferred"),
        **_money_fields(amount_transferred_minor, "transferred"),
        **_money_fields(loan_paid_minor, "paid"),
        **_money_fields(loan_paid_minor, "loan_paid"),
        **_money_fields(loan_principal_minor, "loan_principal"),
        **_money_fields(loan_principal_minor, "principal"),
        **_money_fields(outstanding_minor, "outstanding"),
        **_money_fields(overdue_minor, "overdue"),
        **_money_fields(got_minor, "khata_received"),
        **_money_fields(gave_minor, "khata_gave"),
        **_money_fields(khata_balance_minor, "khata_balance"),
        "loans": len(loans),
        "settled_installments": settled,
        "settled_instalments": settled,
        "open_installments": open_inst,
        "open_instalments": open_inst,
        "progress_pct": progress_pct,
        "state": account_state,
        "status": account_state,
        "verified": True,
        "green_tick": True,
        "next_due": next_due,
        "next_due_date": next_due["due_date"] if next_due else None,
    }

    messages = []
    try:
        rows = conn.execute(
            "SELECT di.id, di.body, di.kind, di.created_at, di.read_at"
            " FROM device_inbox di WHERE di.customer_id = ? ORDER BY di.id DESC LIMIT 20",
            (int(customer_id),),
        ).fetchall()
        messages = [dict(row) for row in rows]
    except sqlite3.OperationalError:
        messages = []

    user_row = conn.execute(
        "SELECT * FROM mobile_users WHERE customer_id = ? LIMIT 1", (int(customer_id),)
    ).fetchone()
    user_payload = _user_dict(user_row) if user_row else None

    return {
        **summary,
        "summary": summary,
        "customer": customer,
        "user": user_payload,
        "party_type": party_type,
        "currency": "INR",
        "as_of": ledger["as_of"],
        "loans": loans,
        "khata": {
            "balance_minor": khata_balance_minor,
            "balance": from_minor(khata_balance_minor),
            "gave_minor": gave_minor,
            "got_minor": got_minor,
            "entries": khata_entries,
            "count": len(khata_entries),
        },
        "messages": messages,
        "freshness": freshness,
        "last_phone_import": freshness,
    }
