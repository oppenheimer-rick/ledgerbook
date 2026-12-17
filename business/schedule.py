"""GhostBook-compatible loan schedule engine.

The original GhostBook app calculated instalments in JavaScript on the phone.
This module is the same rule set expressed once, in Python, so the backup
importer, the owner API and the EMI calculator all agree to the paisa.

Inputs use GhostBook's field names and integer paise::

    {"principal": 5000000, "rateType": "flat", "rate": 2, "rateUnit": "month",
     "freq": "monthly", "count": 10, "start": "2026-09-20", "skipSun": False}

Output rows are dictionaries with ``seq``, ``due_date``, ``principal_minor``,
``interest_minor`` and ``amount_minor``.  The final row absorbs any rounding
remainder so the sum of the schedule is exactly the total payable.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

VALID_RATE_TYPES = {"flat", "reducing", "none"}
VALID_RATE_UNITS = {"month", "year"}
VALID_FREQS = {"monthly", "weekly", "daily"}


def js_round(value: float) -> int:
    """JavaScript ``Math.round`` for the non-negative amounts used here."""
    return int(math.floor(float(value) + 0.5))


def parse_minor(value, *, allow_zero: bool = False) -> int | None:
    """Parse a GhostBook paise value, tolerating numeric strings."""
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
            if abs(number - round(number)) > 1e-6:
                return None
            number = int(round(number))
        number = int(number)
    except (TypeError, ValueError):
        return None
    if number < 0 or (number == 0 and not allow_zero):
        return None
    return number


def add_months(day: date, months: int) -> date:
    """Calendar month addition, clamped to the target month's last day."""
    total = (day.year * 12 + day.month - 1) + int(months)
    year, month = divmod(total, 12)
    month += 1
    # calendar.monthrange without importing the module twice.
    if month == 12:
        last = 31
    else:
        last = (date(year, month + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(day.day, last))


def dow(day: date) -> int:
    """Sunday=0 ... Saturday=6, matching JavaScript ``getUTCDay``."""
    return (day.weekday() + 1) % 7


def period_rate(loan: dict) -> float:
    rate_type = str(loan.get("rateType") or "flat").strip().lower()
    if rate_type == "none":
        return 0.0
    try:
        rate = float(loan.get("rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    r = rate / 100.0
    if str(loan.get("rateUnit") or "month").strip().lower() == "year":
        r /= 12.0
    freq = str(loan.get("freq") or "monthly").strip().lower()
    if freq == "weekly":
        r = r * 12.0 / 52.0
    elif freq == "daily":
        r = r * 12.0 / 365.0
    return r


def due_dates(loan: dict) -> list[date]:
    start = date.fromisoformat(str(loan.get("start"))[:10])
    try:
        count = int(loan.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count < 1:
        return []
    freq = str(loan.get("freq") or "monthly").strip().lower()
    skip_sun = bool(loan.get("skipSun"))
    out: list[date] = []
    cur = start
    if freq == "daily" and skip_sun and dow(cur) == 0:
        cur = cur + timedelta(days=1)
    for k in range(count):
        if freq == "monthly":
            out.append(add_months(start, k))
        elif freq == "weekly":
            out.append(start + timedelta(days=7 * k))
        else:
            if k > 0:
                cur = cur + timedelta(days=1)
                if skip_sun and dow(cur) == 0:
                    cur = cur + timedelta(days=1)
            out.append(cur)
    return out


def compute_schedule(loan: dict) -> list[dict]:
    """Derive instalment rows from a GhostBook-style loan dict.

    Raises ``ValueError`` for invalid terms so callers can return a useful
    validation message instead of writing a half-built loan.
    """
    principal = parse_minor(loan.get("principal"))
    try:
        count = int(loan.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if not principal or count < 1 or count > 2000:
        raise ValueError("invalid loan terms: principal and 1–2000 instalments are required")
    start = loan.get("start")
    if isinstance(start, date):
        start = start.isoformat()
    try:
        date.fromisoformat(str(start)[:10])
    except (TypeError, ValueError):
        raise ValueError("invalid loan start date") from None

    clean_loan = dict(loan)
    clean_loan["start"] = str(start)[:10]
    clean_loan["count"] = count
    n = count
    rate_type = str(loan.get("rateType") or "flat").strip().lower()
    if rate_type not in VALID_RATE_TYPES:
        raise ValueError("rateType must be flat, reducing or none")
    if str(loan.get("freq") or "monthly").strip().lower() not in VALID_FREQS:
        raise ValueError("freq must be monthly, weekly or daily")
    if str(loan.get("rateUnit") or "month").strip().lower() not in VALID_RATE_UNITS:
        raise ValueError("rateUnit must be month or year")
    r = period_rate(clean_loan)
    dates = due_dates(clean_loan)
    if len(dates) != n:
        raise ValueError("invalid schedule dates")

    rows: list[dict] = []
    if rate_type == "reducing" and r > 0:
        factor = (1.0 + r) ** n
        emi = max(100, js_round(principal * r * factor / (factor - 1.0) / 100.0) * 100)
        balance = principal
        for k in range(n):
            interest = js_round(balance * r)
            if k == n - 1:
                principal_part = balance
            else:
                principal_part = min(balance, max(0, emi - interest))
            balance -= principal_part
            amount = principal_part + interest
            rows.append({
                "seq": k + 1,
                "due_date": dates[k].isoformat(),
                "principal_minor": int(principal_part),
                "interest_minor": int(interest),
                "amount_minor": int(amount),
            })
    else:
        interest_total = (
            js_round(principal * r * n) if rate_type == "flat" and r > 0 else 0
        )
        total = principal + interest_total
        each = js_round(total / n / 100.0) * 100
        if each * (n - 1) > total or each <= 0:
            each = total // n
        each_interest = js_round(interest_total / n)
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
                "seq": k + 1,
                "due_date": dates[k].isoformat(),
                "principal_minor": amount - interest,
                "interest_minor": interest,
                "amount_minor": amount,
            })
    if any(row["amount_minor"] <= 0 for row in rows):
        raise ValueError("loan terms produce a zero-value instalment")
    return rows


def flat_to_reducing(loan: dict) -> float:
    """Annual reducing-equivalent rate for a flat-rate loan (display only)."""
    rows = compute_schedule(loan)
    if not rows:
        return 0.0
    emi = sum(row["amount_minor"] for row in rows) / len(rows)
    n = len(rows)
    principal = int(loan.get("principal") or 0)
    if principal <= 0:
        return 0.0
    per_year = {"monthly": 12, "weekly": 52, "daily": 365}.get(
        str(loan.get("freq") or "monthly").strip().lower(), 12
    )
    lo, hi = 0.0, 5.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        r = mid / per_year
        factor = (1.0 + r) ** n
        value = principal * r * factor / (factor - 1.0) if r else principal / n
        if value > emi:
            hi = mid
        else:
            lo = mid
    return lo * 100.0


def annual_rate_pct(rate_type: str, rate: float, rate_unit: str) -> float:
    """Convert a GhostBook period rate to a nominal annual percentage."""
    if str(rate_type or "").strip().lower() == "none":
        return 0.0
    value = max(0.0, float(rate or 0.0))
    if str(rate_unit or "month").strip().lower() == "month":
        return value * 12.0
    return value
