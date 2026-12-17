"""Deterministic ledger rules: what is due, what is paid, what may be sent.

No LLM lives here.  An instalment's state is computed from its allocations and
the business date on every read:

    paid      balance == 0
    overdue   balance > 0 and more than GRACE_DAYS past due
    grace     balance > 0, past due but still inside the grace period
    due       balance > 0 and due today / inside the requested horizon
    upcoming  balance > 0 and further out than the horizon

Payments are idempotent commands.  Money is allocated oldest-first inside one
``BEGIN IMMEDIATE`` transaction; overpayment stays as an unapplied credit.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from . import clock, events
from .money import bps_to_pct, from_minor, to_minor

GRACE_DAYS = 3

_BALANCE_CTE = """
WITH paid AS (
    SELECT installment_id, SUM(amount_minor) AS paid_minor
    FROM payment_allocations GROUP BY installment_id
)
"""

_BALANCE_SELECT = """
SELECT i.id AS installment_id, i.loan_id, i.seq, i.due_date, i.amount_minor, i.currency,
       COALESCE(p.paid_minor, 0) AS paid_minor,
       i.amount_minor - COALESCE(p.paid_minor, 0) AS balance_minor,
       l.customer_id, l.product, l.principal_minor, l.annual_rate_bps, l.term_months,
       c.name AS customer, c.email, c.phone
FROM installments i
JOIN loans l ON l.id = i.loan_id
JOIN customers c ON c.id = l.customer_id
LEFT JOIN paid p ON p.installment_id = i.id
"""


def _as_date(value: str | date | None) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value or "")[:10])


def _today(conn: sqlite3.Connection, today: date | None) -> date:
    return today or clock.today(conn)


def installments_with_balance(conn: sqlite3.Connection, loan_id: int | None = None) -> list[dict]:
    sql = _BALANCE_CTE + _BALANCE_SELECT
    params: tuple = ()
    if loan_id is not None:
        sql += " WHERE i.loan_id = ?"
        params = (int(loan_id),)
    sql += " ORDER BY i.loan_id, i.seq"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def classify(balance_minor: int, due: date, today: date, grace_days: int = GRACE_DAYS,
             horizon_days: int | None = None) -> str:
    if balance_minor <= 0:
        return "paid"
    if (today - due).days > grace_days:
        return "overdue"
    if due < today:
        return "grace"
    if due == today or (horizon_days is not None and due <= today + timedelta(days=horizon_days)):
        return "due"
    return "upcoming"


def mark_status(conn: sqlite3.Connection, today: date | None = None,
                grace_days: int = GRACE_DAYS) -> int:
    """Compatibility shim: state is derived, so this only counts overdue rows."""
    return len(due_list(conn, days_ahead=0, today=today, scope="overdue", grace_days=grace_days))


def due_list(conn: sqlite3.Connection, days_ahead: int = 7,
             today: date | None = None, scope: str = "all",
             grace_days: int = GRACE_DAYS) -> list[dict]:
    """Unpaid instalments that need attention, ordered by urgency.

    ``scope`` is ``all``, ``overdue`` (past the grace period) or ``upcoming``
    (inside grace or due within the horizon, but not yet overdue).
    """
    if scope not in {"all", "overdue", "upcoming"}:
        raise ValueError("scope must be all, overdue or upcoming")
    today = _today(conn, today)
    days_ahead = max(0, int(days_ahead))
    horizon = today + timedelta(days=days_ahead)
    out: list[dict] = []
    for row in installments_with_balance(conn):
        balance = int(row["balance_minor"])
        if balance <= 0:
            continue
        due = _as_date(row["due_date"])
        state = classify(balance, due, today, grace_days, horizon_days=days_ahead)
        if state in {"paid", "upcoming"}:
            continue
        item_scope = "overdue" if state == "overdue" else "upcoming"
        if scope != "all" and scope != item_scope:
            continue
        days_late = max(0, (today - due).days)
        days_until = max(0, (due - today).days)
        out.append({
            "installment_id": row["installment_id"],
            "loan_id": row["loan_id"],
            "customer_id": row["customer_id"],
            "customer": row["customer"],
            "email": row["email"],
            "phone": row["phone"],
            "product": row["product"],
            "seq": row["seq"],
            "due_date": row["due_date"],
            "installment_amount": from_minor(row["amount_minor"]),
            "installment_amount_minor": int(row["amount_minor"]),
            "paid_minor": int(row["paid_minor"]),
            "amount": from_minor(balance),
            "amount_minor": balance,
            "currency": row["currency"],
            "days_overdue": days_late if days_late else 0,
            "days_until_due": days_until if days_until else 0,
            "state": state,
            "scope": item_scope,
            "is_overdue": state == "overdue",
        })
    order = {"overdue": 0, "grace": 1, "due": 2}
    out.sort(key=lambda r: (order.get(r["state"], 9), r["due_date"], r["installment_id"]))
    return out


def customer_ledger(conn: sqlite3.Connection, customer_id: int,
                    today: date | None = None, days_ahead: int = 7,
                    grace_days: int = GRACE_DAYS) -> dict:
    """Full book for one customer: loans, instalments with balances, payments."""
    customer = conn.execute(
        "SELECT id, name, email, phone, party_type, address, source, source_id, created_at"
        " FROM customers WHERE id = ?", (customer_id,)
    ).fetchone()
    if not customer:
        return {"error": f"no customer {customer_id}"}
    today = _today(conn, today)
    rows = conn.execute(_BALANCE_CTE + _BALANCE_SELECT +
                        " WHERE l.customer_id = ? ORDER BY i.loan_id, i.seq", (customer_id,)
                        ).fetchall()
    loans = conn.execute(
        "SELECT id, product, principal_minor, annual_rate_bps, term_months, start_date,"
        " currency, status FROM loans WHERE customer_id = ? ORDER BY id", (customer_id,)
    ).fetchall()

    inst_by_loan: dict[int, list[dict]] = {}
    for row in rows:
        due = _as_date(row["due_date"])
        balance = int(row["balance_minor"])
        state = classify(balance, due, today, grace_days, horizon_days=days_ahead)
        inst_by_loan.setdefault(int(row["loan_id"]), []).append({
            "id": row["installment_id"],
            "installment_id": row["installment_id"],
            "seq": row["seq"],
            "due_date": row["due_date"],
            "amount": from_minor(row["amount_minor"]),
            "amount_minor": int(row["amount_minor"]),
            "paid_minor": int(row["paid_minor"]),
            "balance_minor": balance,
            "balance": from_minor(balance),
            "state": state,
            "days_overdue": max(0, (today - due).days) if balance > 0 else 0,
        })

    books = []
    for loan in loans:
        paid = conn.execute(
            "SELECT COALESCE(SUM(a.amount_minor), 0) AS n FROM payment_allocations a"
            " JOIN payments p ON p.id = a.payment_id WHERE p.loan_id = ?", (loan["id"],)
        ).fetchone()["n"]
        insts = inst_by_loan.get(int(loan["id"]), [])
        outstanding = sum(i["balance_minor"] for i in insts)
        books.append({
            "loan_id": loan["id"],
            "id": loan["id"],
            "product": loan["product"],
            "principal": from_minor(loan["principal_minor"]),
            "principal_minor": int(loan["principal_minor"]),
            "annual_rate_pct": bps_to_pct(loan["annual_rate_bps"]),
            "annual_rate_bps": int(loan["annual_rate_bps"]),
            "term_months": loan["term_months"],
            "start_date": loan["start_date"],
            "currency": loan["currency"],
            "status": loan["status"],
            "paid_to_date": from_minor(paid),
            "paid_to_date_minor": int(paid),
            "outstanding": from_minor(outstanding),
            "outstanding_minor": outstanding,
            "instalments": insts,
            "installments": insts,  # US spelling used by API/legacy clients
        })
    total_outstanding = sum(b["outstanding_minor"] for b in books)
    return {
        "customer": dict(customer),
        "loans": books,
        "total_outstanding": from_minor(total_outstanding),
        "total_outstanding_minor": total_outstanding,
        "as_of": today.isoformat(),
    }


def portfolio_summary(conn: sqlite3.Connection, today: date | None = None,
                      days_ahead: int = 7, grace_days: int = GRACE_DAYS) -> dict:
    today = _today(conn, today)
    rows = installments_with_balance(conn)
    billed = sum(int(r["amount_minor"]) for r in rows)
    collected = sum(int(r["paid_minor"]) for r in rows)
    overdue = 0
    due_horizon = 0
    overdue_count = 0
    due_count = 0
    horizon = today + timedelta(days=days_ahead)
    for row in rows:
        balance = int(row["balance_minor"])
        if balance <= 0:
            continue
        due = _as_date(row["due_date"])
        state = classify(balance, due, today, grace_days, horizon_days=days_ahead)
        if state == "overdue":
            overdue += balance
            overdue_count += 1
        elif due <= horizon and state in {"grace", "due"}:
            due_horizon += balance
            due_count += 1
    customers = conn.execute("SELECT COUNT(*) AS n FROM customers").fetchone()["n"]
    loans = conn.execute("SELECT COUNT(*) AS n FROM loans").fetchone()["n"]
    outstanding = billed - collected
    open_instalments = sum(1 for r in rows if int(r["balance_minor"]) > 0)
    settled_instalments = len(rows) - open_instalments
    recovery_rate = round(collected * 100 / billed, 1) if billed else 0.0
    return {
        "as_of": today.isoformat(),
        "grace_days": grace_days,
        "days_ahead": days_ahead,
        "customers": customers,
        "loans": loans,
        "instalments": len(rows),
        "installments": len(rows),
        "settled_instalments": settled_instalments,
        "open_instalments": open_instalments,
        "overdue_instalments": overdue_count,
        "due_instalments": due_count,
        "billed": from_minor(billed),
        "collected": from_minor(collected),
        "outstanding": from_minor(outstanding),
        "recovered": from_minor(collected),
        "to_recover": from_minor(outstanding),
        "overdue_amount": from_minor(overdue),
        "due_within_horizon": from_minor(due_horizon),
        "billed_minor": billed,
        "collected_minor": collected,
        "outstanding_minor": outstanding,
        "recovered_minor": collected,
        "to_recover_minor": outstanding,
        "recovery_rate_pct": recovery_rate,
        "overdue_minor": overdue,
        "due_within_horizon_minor": due_horizon,
        "currency": "INR",
    }


def _existing_payment_result(conn: sqlite3.Connection, payment: sqlite3.Row) -> dict:
    loan = conn.execute("SELECT customer_id FROM loans WHERE id = ?", (payment["loan_id"],)).fetchone()
    allocations = conn.execute(
        "SELECT a.installment_id, a.amount_minor, i.seq, i.amount_minor AS installment_amount"
        " FROM payment_allocations a JOIN installments i ON i.id = a.installment_id"
        " WHERE a.payment_id = ? ORDER BY i.seq", (payment["id"],)
    ).fetchall()
    applied_total = sum(int(a["amount_minor"]) for a in allocations)
    applied = [{
        "installment_id": a["installment_id"],
        "seq": a["seq"],
        "applied_minor": int(a["amount_minor"]),
        "settled": int(a["amount_minor"]) >= int(a["installment_amount"]),
    } for a in allocations]
    return {
        "payment_id": payment["id"],
        "loan_id": payment["loan_id"],
        "customer_id": loan["customer_id"],
        "received": from_minor(payment["amount_minor"]),
        "received_minor": int(payment["amount_minor"]),
        "method": payment["method"],
        "paid_on": payment["paid_on"] if "paid_on" in payment.keys() else None,
        "applied_minor": applied_total,
        "unapplied": from_minor(int(payment["amount_minor"]) - applied_total),
        "unapplied_minor": int(payment["amount_minor"]) - applied_total,
        "applied": applied,
        "idempotent_replay": True,
    }


def _record_payment_in_txn(conn: sqlite3.Connection, loan_id: int, amount_minor: int,
                           method: str, idempotency_key: str | None, source: str,
                           note: str | None, trace_id: str | None,
                           *, paid_at: str | None = None, paid_on: str | None = None,
                           source_id: str | None = None,
                           provenance: dict | None = None, touch: bool = True) -> dict:
    if idempotency_key:
        existing = conn.execute(
            "SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if existing:
            return _existing_payment_result(conn, existing)
    loan = conn.execute(
        "SELECT id, customer_id, currency FROM loans WHERE id = ?", (int(loan_id),)
    ).fetchone()
    if not loan:
        return {"error": f"no loan {loan_id}"}

    now = clock.now_iso()
    prov = provenance or {}
    stamp_paid_at = paid_at or now
    date_fact = paid_on or stamp_paid_at[:10]
    cur = conn.execute(
        "INSERT INTO payments (loan_id, amount_minor, currency, method, paid_at, paid_on,"
        " idempotency_key, source, source_id, note, exported_at, received_at,"
        " imported_at, data_updated_at, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (loan["id"], amount_minor, loan["currency"], method,
         stamp_paid_at, date_fact, idempotency_key, source, source_id, note,
         prov.get("exported_at"), prov.get("received_at"), prov.get("imported_at"),
         prov.get("data_updated_at"), now),
    )
    payment_id = int(cur.lastrowid)
    remaining = amount_minor
    applied = []
    rows = conn.execute(_BALANCE_CTE + _BALANCE_SELECT +
                        " WHERE i.loan_id = ? AND (i.amount_minor - COALESCE(p.paid_minor, 0)) > 0"
                        " ORDER BY i.seq", (loan["id"],)).fetchall()
    for row in rows:
        if remaining <= 0:
            break
        balance = int(row["balance_minor"])
        take = min(remaining, balance)
        conn.execute(
            "INSERT INTO payment_allocations (payment_id, installment_id, amount_minor, created_at)"
            " VALUES (?, ?, ?, ?)", (payment_id, row["installment_id"], take, now),
        )
        remaining -= take
        applied.append({
            "installment_id": row["installment_id"],
            "seq": row["seq"],
            "applied_minor": take,
            "settled": take == balance,
            "balance_after_minor": balance - take,
            "balance_after": from_minor(balance - take),
            "state_after": classify(balance - take, _as_date(row["due_date"]),
                                     clock.today(conn)),
        })
    result = {
        "payment_id": payment_id,
        "loan_id": loan["id"],
        "customer_id": loan["customer_id"],
        "received": from_minor(amount_minor),
        "received_minor": amount_minor,
        "method": method,
        "paid_on": date_fact,
        "applied_minor": amount_minor - remaining,
        "unapplied": from_minor(remaining),
        "unapplied_minor": remaining,
        "applied": applied,
        "idempotent_replay": False,
    }
    events.emit(
        conn, "service", "payment.recorded",
        f"Payment #{payment_id} of {from_minor(amount_minor):,.2f} applied to loan #{loan['id']}",
        trace_id=trace_id, entity_type="payment", entity_id=payment_id,
        data={"loan_id": loan["id"], "applied_minor": result["applied_minor"],
              "unapplied_minor": remaining, "instalments": len(applied)},
    )
    if touch:
        clock.touch_data(conn, f"payment:{payment_id}", now=now)
    return result


def record_payment(conn: sqlite3.Connection, loan_id: int, amount: float,
                   method: str = "upi", today: date | None = None,
                   idempotency_key: str | None = None, source: str = "manual",
                   note: str | None = None, trace_id: str | None = None) -> dict:
    """Apply a payment FIFO against the oldest outstanding instalments of a loan.

    Exact payment amounts should be passed as Decimal/str/int major units or
    via ``record_payment_minor``.  A retry with the same idempotency key returns
    the original payment and never allocates twice.
    """
    try:
        amount_minor = to_minor(amount)
    except ValueError as exc:
        return {"error": str(exc)}
    if amount_minor <= 0:
        return {"error": "amount must be positive"}
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        result = _record_payment_in_txn(
            conn, int(loan_id), amount_minor, method or "upi", idempotency_key,
            source, note, trace_id,
        )
        if owns:
            if "error" in result:
                conn.rollback()
            else:
                conn.commit()
        return result
    except Exception:
        if owns:
            conn.rollback()
        raise


def record_imported_payment(conn: sqlite3.Connection, loan_id: int, amount_minor: int,
                            *, method: str = "ghostbook", paid_at: str | None = None,
                            paid_on: str | None = None,
                            source: str = "ghostbook", source_id: str | None = None,
                            idempotency_key: str | None = None, note: str | None = None,
                            provenance: dict | None = None, trace_id: str | None = None,
                            touch: bool = False) -> dict:
    """Record a payment imported from a backup, preserving its original timestamp.

    The caller owns the surrounding transaction (the importer wraps the whole
    backup in one transaction), so this never commits on its own.
    """
    if int(amount_minor) <= 0:
        return {"error": "amount must be positive"}
    return _record_payment_in_txn(
        conn, int(loan_id), int(amount_minor), method or "ghostbook",
        idempotency_key, source, note, trace_id,
        paid_at=paid_at, paid_on=paid_on, source_id=source_id,
        provenance=provenance, touch=touch,
    )


def record_payment_minor(conn: sqlite3.Connection, loan_id: int, amount_minor: int,
                         method: str = "upi", idempotency_key: str | None = None,
                         source: str = "manual", trace_id: str | None = None) -> dict:
    if int(amount_minor) <= 0:
        return {"error": "amount must be positive"}
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        result = _record_payment_in_txn(
            conn, int(loan_id), int(amount_minor), method or "upi", idempotency_key,
            source, None, trace_id,
        )
        if owns:
            if "error" in result:
                conn.rollback()
            else:
                conn.commit()
        return result
    except Exception:
        if owns:
            conn.rollback()
        raise


def installment_balance(conn: sqlite3.Connection, installment_id: int,
                        today: date | None = None) -> dict | None:
    row = conn.execute(
        _BALANCE_CTE + _BALANCE_SELECT + " WHERE i.id = ?", (int(installment_id),)
    ).fetchone()
    if not row:
        return None
    today = _today(conn, today)
    due = _as_date(row["due_date"])
    balance = int(row["balance_minor"])
    state = classify(balance, due, today, horizon_days=7)
    return {
        "installment_id": row["installment_id"],
        "loan_id": row["loan_id"],
        "customer_id": row["customer_id"],
        "seq": row["seq"],
        "due_date": row["due_date"],
        "amount_minor": int(row["amount_minor"]),
        "paid_minor": int(row["paid_minor"]),
        "balance_minor": balance,
        "balance": from_minor(balance),
        "currency": row["currency"],
        "state": state,
    }


def query(conn: sqlite3.Connection, sql: str) -> list[dict]:
    """Read-only SQL for the agent/inspector: one SELECT, enforced by SQLite."""
    cleaned = (sql or "").strip().rstrip(";")
    if not cleaned or not cleaned.lower().startswith(("select", "with")):
        raise ValueError("only SELECT/WITH queries are allowed")
    if ";" in cleaned:
        raise ValueError("only one statement per call")
    lowered = f" {cleaned.lower()} "
    forbidden = (" insert ", " update ", " delete ", " drop ", " alter ", " attach ",
                 " detach ", " pragma ", " vacuum ", " reindex ", " replace ")
    if any(word in lowered for word in forbidden):
        raise ValueError("write statements are not allowed through this tool")
    conn.execute("PRAGMA query_only = ON")
    try:
        try:
            cursor = conn.execute(cleaned)
            return [dict(row) for row in cursor.fetchall()]
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"read-only query failed: {exc}") from exc
    finally:
        conn.execute("PRAGMA query_only = OFF")
