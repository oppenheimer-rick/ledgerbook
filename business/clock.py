"""Central clock, timezone and business-date/schedule policy.

Two kinds of time live in the book:

* **Wall-clock time (UTC)** — every stored timestamp (``created_at``,
  ``paid_at``, ``delivered_at``, ``scheduled_for`` …) is generated here as
  timezone-aware UTC ISO-8601 with a trailing ``Z``.  SQLite rows therefore do
  not silently disagree because two processes had different local timezones.
* **Business date** — due dates are date-only facts.  By default the business
  date is the *real current date* in the configured timezone.  The demo can
  pin/advance an explicit override in ``meta.business_date`` without sleeping.

Reminder schedule settings also live in ``meta`` so the database itself is
aware of the timezone, lead time and local send hour:

    timezone            IANA name, default Asia/Kolkata (or $LEDGER_TIMEZONE)
    reminder_lead_days  days before due date, default 1
    reminder_send_time  local HH:MM, default 09:00
    auto_schedule       "1" / "0", default "1"
"""
from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BUSINESS_DATE_KEY = "business_date"
TIMEZONE_KEY = "timezone"
LEAD_DAYS_KEY = "reminder_lead_days"
SEND_TIME_KEY = "reminder_send_time"
AUTO_SCHEDULE_KEY = "auto_schedule"

DEFAULT_TIMEZONE = os.environ.get("LEDGER_TIMEZONE", "Asia/Kolkata")
DEFAULT_LEAD_DAYS = 1
DEFAULT_SEND_TIME = "09:00"


# ── UTC wall-clock helpers ────────────────────────────────────────────────
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    """Normalise an aware datetime to UTC with a trailing Z."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return to_iso(now_utc())


def parse_iso(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ── settings stored in meta ───────────────────────────────────────────────
def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return str(row["value"]) if row and row["value"] is not None else None


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    value = _meta(conn, key)
    return default if value is None or value == "" else value


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def timezone_name(conn: sqlite3.Connection) -> str:
    return str(get_setting(conn, TIMEZONE_KEY, DEFAULT_TIMEZONE))


def tzinfo(conn: sqlite3.Connection):
    name = timezone_name(conn)
    try:
        return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc, "UTC"


def now_local(conn: sqlite3.Connection) -> datetime:
    zone, _ = tzinfo(conn)
    return now_utc().astimezone(zone)


def set_timezone(conn: sqlite3.Connection, name: str) -> str:
    try:
        ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {name}") from exc
    clean = str(name)
    set_setting(conn, TIMEZONE_KEY, clean)
    return clean


def _parse_hhmm(value: str) -> time:
    parts = str(value or DEFAULT_SEND_TIME).strip().split(":")
    if len(parts) != 2:
        raise ValueError("send_time must be HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("send_time must be between 00:00 and 23:59")
    return time(hour=hour, minute=minute)


def reminder_lead_days(conn: sqlite3.Connection) -> int:
    try:
        value = int(get_setting(conn, LEAD_DAYS_KEY, str(DEFAULT_LEAD_DAYS)) or DEFAULT_LEAD_DAYS)
    except (TypeError, ValueError):
        value = DEFAULT_LEAD_DAYS
    return max(0, min(90, value))


def reminder_send_time(conn: sqlite3.Connection) -> str:
    raw = str(get_setting(conn, SEND_TIME_KEY, DEFAULT_SEND_TIME) or DEFAULT_SEND_TIME)
    try:
        parsed = _parse_hhmm(raw)
    except ValueError:
        parsed = _parse_hhmm(DEFAULT_SEND_TIME)
    return parsed.strftime("%H:%M")


def auto_schedule_enabled(conn: sqlite3.Connection) -> bool:
    raw = str(get_setting(conn, AUTO_SCHEDULE_KEY, "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def configure_schedule(conn: sqlite3.Connection, *, timezone_name_value: str | None = None,
                       lead_days: int | None = None, send_time: str | None = None,
                       auto_schedule: bool | None = None) -> dict:
    """Persist validated schedule settings and return the new schedule view."""
    if timezone_name_value is not None:
        set_timezone(conn, timezone_name_value)
    if lead_days is not None:
        value = int(lead_days)
        if not 0 <= value <= 90:
            raise ValueError("lead_days must be between 0 and 90")
        set_setting(conn, LEAD_DAYS_KEY, value)
    if send_time is not None:
        parsed = _parse_hhmm(send_time)
        set_setting(conn, SEND_TIME_KEY, parsed.strftime("%H:%M"))
    if auto_schedule is not None:
        set_setting(conn, AUTO_SCHEDULE_KEY, "1" if auto_schedule else "0")
    return schedule_view(conn)


# ── business date ─────────────────────────────────────────────────────────
def today(conn: sqlite3.Connection) -> date:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (BUSINESS_DATE_KEY,)).fetchone()
    if row and row["value"]:
        try:
            return date.fromisoformat(str(row["value"])[:10])
        except ValueError:
            pass
    return now_local(conn).date()


def has_business_date_override(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (BUSINESS_DATE_KEY,)).fetchone()
    return bool(row and row["value"])


def set_business_date(conn: sqlite3.Connection, value: date | str) -> str:
    iso = value.isoformat() if isinstance(value, date) else date.fromisoformat(str(value)[:10]).isoformat()
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (BUSINESS_DATE_KEY, iso),
    )
    return iso


def advance_days(conn: sqlite3.Connection, days: int) -> str:
    return set_business_date(conn, today(conn) + timedelta(days=int(days)))


def clear_business_date(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", (BUSINESS_DATE_KEY,))


# ── reminder trigger schedule ─────────────────────────────────────────────
def as_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def scheduled_send_at(conn: sqlite3.Connection, due_date: str | date) -> datetime:
    """UTC instant ~`lead_days` before due date at the configured local hour."""
    due = as_date(due_date)
    zone, _ = tzinfo(conn)
    local_day = due - timedelta(days=reminder_lead_days(conn))
    hour, minute = [int(p) for p in reminder_send_time(conn).split(":")]
    local_dt = datetime(local_day.year, local_day.month, local_day.day,
                        hour, minute, tzinfo=zone)
    return local_dt.astimezone(timezone.utc)


def scheduled_for_iso(conn: sqlite3.Connection, due_date: str | date) -> str:
    return to_iso(scheduled_send_at(conn, due_date))


def trigger_date(conn: sqlite3.Connection, due_date: str | date) -> date:
    return as_date(due_date) - timedelta(days=reminder_lead_days(conn))


# ── data freshness metadata ────────────────────────────────────────────────
DATA_UPDATED_KEY = "data_updated_at"
DATA_SOURCE_KEY = "data_updated_source"


def touch_data(conn: sqlite3.Connection, source: str, now: str | None = None) -> str:
    """Record when the local book last changed, in UTC wall-clock time."""
    stamp = now or now_iso()
    set_setting(conn, DATA_UPDATED_KEY, stamp)
    set_setting(conn, DATA_SOURCE_KEY, str(source)[:120])
    return stamp


def last_updated(conn: sqlite3.Connection) -> dict:
    """Best-known freshness timestamp for the UI/API (meta or latest event)."""
    stamp = _meta(conn, DATA_UPDATED_KEY)
    source = _meta(conn, DATA_SOURCE_KEY)
    if not stamp:
        try:
            row = conn.execute("SELECT ts FROM domain_events ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            row = None
        stamp = str(row["ts"]) if row and row["ts"] else None
        source = source or "events"
    return {"updated_at": stamp, "updated_source": source or "local-db"}


def schedule_view(conn: sqlite3.Connection, now: datetime | None = None) -> dict:
    """Current real-time state + scheduler settings for API/UI/CLI."""
    moment = (now or now_utc())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    zone, zone_name = tzinfo(conn)
    local = moment.astimezone(zone)
    business_today = today(conn)
    return {
        "now_utc": to_iso(moment),
        "now_local": local.isoformat(timespec="seconds"),
        "now_local_display": local.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": zone_name,
        "business_date": business_today.isoformat(),
        "business_date_override": has_business_date_override(conn),
        "reminder_lead_days": reminder_lead_days(conn),
        "reminder_send_time": reminder_send_time(conn),
        "auto_schedule": auto_schedule_enabled(conn),
        **last_updated(conn),
    }
