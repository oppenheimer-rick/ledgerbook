"""SQLite persistence for the ledger and its delivery pipeline.

The schema is deliberately normalized around facts that do not lie:

    customers -> loans -> installments <- payment_allocations -> payments

An instalment's balance and state are *derived* from allocations and the
business date; there is no mutable ``status`` column to drift.  Reminder
intents, delivery attempts, the local device inbox, agent proposals and the
local domain-event log all live here as well, so one SQLite file is the whole
book for the prototype.

Version 1 databases (REAL money, stored status, JSONL-only outbox) are migrated
in place to version 2 on first connect.  Existing rows are preserved.
"""
from __future__ import annotations

import calendar
import csv
import os
import secrets
import sqlite3
import subprocess
import threading
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from random import Random

from . import clock, events
from .money import bps_to_pct, emi, emi_minor, from_minor, pct_to_bps, to_minor

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
DEFAULT_DB = DATA_DIR / "ledger.sqlite3"
DEFAULT_LEGACY_OUTBOX = DATA_DIR / "notification_outbox.jsonl"

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS customers (
    id               INTEGER PRIMARY KEY,
    name             TEXT NOT NULL,
    email            TEXT NOT NULL UNIQUE,
    phone            TEXT,
    party_type       TEXT NOT NULL DEFAULT 'customer',
    address          TEXT,
    phone_normalized TEXT,
    source           TEXT NOT NULL DEFAULT 'local',
    source_id        TEXT,
    exported_at      TEXT,
    received_at      TEXT,
    imported_at      TEXT,
    data_updated_at  TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS loans (
    id              INTEGER PRIMARY KEY,
    customer_id     INTEGER NOT NULL REFERENCES customers(id),
    product         TEXT NOT NULL,
    principal_minor INTEGER NOT NULL CHECK (principal_minor > 0),
    annual_rate_bps INTEGER NOT NULL CHECK (annual_rate_bps >= 0),
    term_months     INTEGER NOT NULL CHECK (term_months > 0),
    start_date      TEXT NOT NULL,
    currency        TEXT NOT NULL DEFAULT 'INR',
    status          TEXT NOT NULL DEFAULT 'active',
    source          TEXT NOT NULL DEFAULT 'local',
    source_id       TEXT,
    gb_meta_json    TEXT,
    fee_minor       INTEGER NOT NULL DEFAULT 0,
    late_fee_minor  INTEGER NOT NULL DEFAULT 0,
    waived_minor    INTEGER NOT NULL DEFAULT 0,
    exported_at     TEXT,
    received_at     TEXT,
    imported_at     TEXT,
    data_updated_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS installments (
    id            INTEGER PRIMARY KEY,
    loan_id       INTEGER NOT NULL REFERENCES loans(id),
    seq           INTEGER NOT NULL,
    due_date      TEXT NOT NULL,
    amount_minor  INTEGER NOT NULL CHECK (amount_minor > 0),
    currency      TEXT NOT NULL DEFAULT 'INR',
    source        TEXT NOT NULL DEFAULT 'local',
    source_id     TEXT,
    exported_at   TEXT,
    received_at   TEXT,
    imported_at   TEXT,
    data_updated_at TEXT,
    UNIQUE (loan_id, seq)
);

CREATE TABLE IF NOT EXISTS payments (
    id              INTEGER PRIMARY KEY,
    loan_id         INTEGER NOT NULL REFERENCES loans(id),
    amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),
    currency        TEXT NOT NULL DEFAULT 'INR',
    method          TEXT NOT NULL DEFAULT 'upi',
    paid_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    idempotency_key TEXT UNIQUE,
    source          TEXT NOT NULL DEFAULT 'manual',
    source_id       TEXT,
    note            TEXT,
    exported_at     TEXT,
    received_at     TEXT,
    imported_at     TEXT,
    data_updated_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS payment_allocations (
    id             INTEGER PRIMARY KEY,
    payment_id     INTEGER NOT NULL REFERENCES payments(id),
    installment_id INTEGER NOT NULL REFERENCES installments(id),
    amount_minor   INTEGER NOT NULL CHECK (amount_minor > 0),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (payment_id, installment_id)
);

CREATE TABLE IF NOT EXISTS reminder_runs (
    id           INTEGER PRIMARY KEY,
    as_of        TEXT NOT NULL,
    days_ahead   INTEGER NOT NULL,
    scope        TEXT NOT NULL,
    channel      TEXT NOT NULL,
    candidates   INTEGER NOT NULL DEFAULT 0,
    created      INTEGER NOT NULL DEFAULT 0,
    skipped      INTEGER NOT NULL DEFAULT 0,
    created_by   TEXT NOT NULL DEFAULT 'manual',
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS notifications (
    id             INTEGER PRIMARY KEY,
    customer_id    INTEGER NOT NULL REFERENCES customers(id),
    installment_id INTEGER NOT NULL REFERENCES installments(id),
    kind           TEXT NOT NULL,
    channel        TEXT NOT NULL DEFAULT 'inbox',
    recipient      TEXT,
    body           TEXT NOT NULL,
    state          TEXT NOT NULL DEFAULT 'queued',
    dedupe_key     TEXT NOT NULL UNIQUE,
    origin         TEXT NOT NULL DEFAULT 'manual',
    created_by     TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    approved_at    TEXT,
    updated_at     TEXT
);

CREATE TABLE IF NOT EXISTS deliveries (
    id              INTEGER PRIMARY KEY,
    notification_id INTEGER NOT NULL UNIQUE REFERENCES notifications(id),
    channel         TEXT NOT NULL,
    recipient       TEXT,
    state           TEXT NOT NULL DEFAULT 'queued',
    attempt_count   INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL DEFAULT 3,
    scheduled_for   TEXT,
    next_attempt_at TEXT NOT NULL,
    claimed_at      TEXT,
    claimed_by      TEXT,
    delivered_at    TEXT,
    last_error      TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS delivery_attempts (
    id          INTEGER PRIMARY KEY,
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    attempt_no  INTEGER NOT NULL,
    outcome     TEXT NOT NULL,
    detail      TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS device_inbox (
    id             INTEGER PRIMARY KEY,
    delivery_id    INTEGER NOT NULL UNIQUE REFERENCES deliveries(id),
    customer_id    INTEGER NOT NULL REFERENCES customers(id),
    notification_id INTEGER NOT NULL REFERENCES notifications(id),
    body           TEXT NOT NULL,
    kind           TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    read_at        TEXT
);

CREATE TABLE IF NOT EXISTS devices (
    id          INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL UNIQUE REFERENCES customers(id),
    token       TEXT NOT NULL UNIQUE,
    label       TEXT NOT NULL DEFAULT 'Demo phone',
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS khata_entries (
    id              INTEGER PRIMARY KEY,
    customer_id     INTEGER NOT NULL REFERENCES customers(id),
    party_source_id TEXT,
    kind            TEXT NOT NULL CHECK (kind IN ('gave', 'got')),
    amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),
    note            TEXT,
    entry_date      TEXT NOT NULL,
    source          TEXT NOT NULL DEFAULT 'local',
    source_id       TEXT,
    exported_at     TEXT,
    received_at     TEXT,
    imported_at     TEXT,
    data_updated_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS loan_charges (
    id              INTEGER PRIMARY KEY,
    loan_id         INTEGER NOT NULL REFERENCES loans(id),
    amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),
    note            TEXT,
    charge_date     TEXT,
    source          TEXT NOT NULL DEFAULT 'local',
    source_id       TEXT,
    exported_at     TEXT,
    received_at     TEXT,
    imported_at     TEXT,
    data_updated_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS backup_imports (
    id              INTEGER PRIMARY KEY,
    source          TEXT NOT NULL,
    app             TEXT,
    version         INTEGER,
    filename        TEXT,
    content_sha256  TEXT NOT NULL,
    business        TEXT,
    exported_at     TEXT,
    received_at     TEXT NOT NULL,
    imported_at     TEXT NOT NULL,
    data_updated_at TEXT,
    stats_json      TEXT NOT NULL DEFAULT '{}',
    raw_json        TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS mobile_users (
    id               INTEGER PRIMARY KEY,
    customer_id      INTEGER NOT NULL UNIQUE REFERENCES customers(id),
    phone            TEXT,
    phone_normalized TEXT NOT NULL UNIQUE,
    display_name     TEXT,
    role             TEXT NOT NULL DEFAULT 'customer',
    credential_salt  TEXT,
    credential_hash  TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS mobile_sessions (
    token        TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES mobile_users(id),
    created_at   TEXT NOT NULL,
    expires_at   TEXT,
    last_seen_at TEXT
);

CREATE TABLE IF NOT EXISTS domain_events (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    trace_id    TEXT,
    stage       TEXT NOT NULL,
    kind        TEXT NOT NULL,
    summary     TEXT NOT NULL,
    entity_type TEXT,
    entity_id   TEXT,
    data_json   TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS agent_runs (
    id           INTEGER PRIMARY KEY,
    task         TEXT NOT NULL,
    model_mode   TEXT NOT NULL DEFAULT 'scripted',
    state        TEXT NOT NULL DEFAULT 'queued',
    final_message TEXT,
    stop_reason  TEXT,
    steps        INTEGER NOT NULL DEFAULT 0,
    tool_calls   INTEGER NOT NULL DEFAULT 0,
    error        TEXT,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    finished_at  TEXT
);

CREATE TABLE IF NOT EXISTS agent_steps (
    id          INTEGER PRIMARY KEY,
    run_id      INTEGER NOT NULL REFERENCES agent_runs(id),
    seq         INTEGER NOT NULL,
    type        TEXT NOT NULL,
    name        TEXT,
    args_json   TEXT,
    result_text TEXT,
    ok          INTEGER,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS action_proposals (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER REFERENCES agent_runs(id),
    kind         TEXT NOT NULL,
    summary      TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'pending',
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    decided_at   TEXT,
    executed_at  TEXT,
    result_json  TEXT,
    error        TEXT
);

CREATE INDEX IF NOT EXISTS idx_installments_due   ON installments (due_date);
CREATE INDEX IF NOT EXISTS idx_installments_loan  ON installments (loan_id);
CREATE INDEX IF NOT EXISTS idx_loans_customer     ON loans (customer_id);
CREATE INDEX IF NOT EXISTS idx_alloc_installment  ON payment_allocations (installment_id);
CREATE INDEX IF NOT EXISTS idx_alloc_payment      ON payment_allocations (payment_id);
CREATE INDEX IF NOT EXISTS idx_notifications_cust ON notifications (customer_id);
CREATE INDEX IF NOT EXISTS idx_deliveries_state   ON deliveries (state, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_deliveries_scheduled ON deliveries (state, scheduled_for);
CREATE INDEX IF NOT EXISTS idx_inbox_customer     ON device_inbox (customer_id);
CREATE INDEX IF NOT EXISTS idx_events_id          ON domain_events (id);
CREATE INDEX IF NOT EXISTS idx_customers_phone_norm ON customers (phone_normalized);
CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_source_ref
    ON customers (source, source_id) WHERE source_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_loans_source_ref
    ON loans (source, source_id) WHERE source_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_payments_source_ref
    ON payments (source, source_id);
CREATE INDEX IF NOT EXISTS idx_khata_customer     ON khata_entries (customer_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_khata_source_ref
    ON khata_entries (source, source_id) WHERE source_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_loan_charges_loan  ON loan_charges (loan_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_loan_charges_source_ref
    ON loan_charges (source, source_id) WHERE source_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_backup_imports_hash ON backup_imports (content_sha256);
CREATE INDEX IF NOT EXISTS idx_mobile_sessions_user ON mobile_sessions (user_id);
"""

BUSINESS_TABLES = (
    "delivery_attempts", "device_inbox", "deliveries", "notifications",
    "reminder_runs", "action_proposals", "agent_steps", "agent_runs",
    "domain_events", "payment_allocations", "payments", "installments",
    "loans", "devices", "customers", "khata_entries", "loan_charges",
    "backup_imports", "mobile_sessions", "mobile_users",
)

_FIRST_NAMES = ["Asha", "Vikram", "Meera", "Rahul", "Fatima", "Joseph", "Nisha",
                "Karan", "Leela", "Samir", "Priya", "Omar"]
_LAST_INITIALS = ["R", "K", "S", "M", "A", "D"]


# ── connection / migrations ────────────────────────────────────────────────
class _LibsqlRow(tuple):
    """Tuple row with sqlite3.Row-style named access (libsql returns tuples)."""

    def __new__(cls, values, cols):
        obj = super().__new__(cls, values)
        obj._cols = tuple(cols)
        return obj

    def keys(self):
        return list(self._cols)

    def __getitem__(self, key):
        if isinstance(key, str):
            return super().__getitem__(self._cols.index(key))
        return super().__getitem__(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except (ValueError, IndexError, KeyError):
            return default


class _LibsqlCursor:
    """Cursor wrapper mapping libsql tuple rows to _LibsqlRow."""

    def __init__(self, cursor):
        self._cursor = cursor

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    @property
    def description(self):
        return self._cursor.description

    def _map(self, row):
        if row is None or not self._cursor.description:
            return row
        return _LibsqlRow(row, [d[0] for d in self._cursor.description])

    def fetchone(self):
        return self._map(self._cursor.fetchone())

    def fetchall(self):
        return [self._map(r) for r in self._cursor.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


class _LibsqlConnection:
    """sqlite3.Connection-shaped wrapper over a libsql connection.

    Transaction semantics mirror sqlite3's legacy mode (implicit BEGIN on
    DML, explicit BEGIN IMMEDIATE supported).  When a Turso sync URL is
    configured the local replica syncs after every commit/script, so data
    survives container restarts and redeploys.
    """

    def _txn_acquire(self) -> None:
        global _TXN_OWNER
        ident = threading.get_ident()
        if _TXN_OWNER == ident:
            return
        if not _TXN_LOCK.acquire(timeout=30):
            raise TimeoutError("shared Turso connection busy (lock timeout)")
        _TXN_OWNER = ident

    def _txn_release_if_owner(self) -> None:
        global _TXN_OWNER
        if _TXN_OWNER == threading.get_ident():
            _TXN_OWNER = None
            try:
                _TXN_LOCK.release()
            except RuntimeError:
                pass

    def __init__(self, raw, sync: bool, remote: bool = False, shared: bool = False):
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_sync_enabled", sync)
        object.__setattr__(self, "_remote", remote)
        object.__setattr__(self, "_shared", shared)
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "row_factory", None)

    # -- sync ---------------------------------------------------------------
    def sync(self):
        if self._sync_enabled:
            try:
                self._raw.sync()
            except Exception:
                pass

    # -- DB-API surface used by the ledger ----------------------------------
    def execute(self, sql, parameters=()):
        if self._shared:
            head = str(sql).strip().upper()
            if head.startswith("BEGIN"):
                self._txn_acquire()
            elif head.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")) \
                    and _TXN_OWNER != threading.get_ident():
                self._txn_acquire()
        if self._remote and str(sql).strip().upper().startswith("BEGIN"):
            # Hrana remote transactions begin implicitly on first DML;
            # a no-op keeps BEGIN IMMEDIATE call sites working unchanged.
            cur = _LibsqlCursor(self._raw.execute("SELECT 1"))
            cur.fetchone()
            return cur
        return _LibsqlCursor(self._raw.execute(sql, parameters))

    def executemany(self, sql, seq_of_parameters):
        if self._shared and _TXN_OWNER != threading.get_ident():
            self._txn_acquire()
        return _LibsqlCursor(self._raw.executemany(sql, seq_of_parameters))

    def executescript(self, script):
        if self._remote:
            # Remote Hrana has no executescript; run statements one by one.
            last = None
            buf = ""
            for line in str(script).splitlines(keepends=True):
                buf += line
                if sqlite3.complete_statement(buf):
                    stmt = buf.strip()
                    buf = ""
                    if stmt:
                        last = self._raw.execute(stmt)
            if buf.strip():
                last = self._raw.execute(buf.strip())
            self.commit()
            return _LibsqlCursor(last) if last is not None else self.execute("SELECT 1")
        if self._shared:
            self._txn_acquire()
        cur = _LibsqlCursor(self._raw.executescript(script))
        if self._shared:
            if self._raw.in_transaction:
                self._raw.commit()
            self.sync()
            self._txn_release_if_owner()
            return cur
        self.sync()
        return cur

    def commit(self):
        self._raw.commit()
        self.sync()
        if self._shared:
            self._txn_release_if_owner()

    def rollback(self):
        self._raw.rollback()
        if self._shared:
            self._txn_release_if_owner()

    def close(self):
        if self._shared:
            if not self._closed:
                object.__setattr__(self, "_closed", True)
                if _TXN_OWNER == threading.get_ident() and self._raw.in_transaction:
                    try:
                        self._raw.rollback()
                    except Exception:
                        pass
                    self._txn_release_if_owner()
            return
        self._raw.close()

    @property
    def in_transaction(self):
        return self._raw.in_transaction

    @property
    def isolation_level(self):
        return self._raw.isolation_level

    @isolation_level.setter
    def isolation_level(self, value):
        self._raw.isolation_level = value

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


def _probe_turso(sync_url: str, auth_token: str) -> tuple[bool, str]:
    """Prove Turso reachability + auth + schema from a killable subprocess.

    libsql's native calls can block for minutes on a bad port and hold the
    GIL, so they cannot be guarded by a thread.  A short-lived child process
    performing a remote connect + schema ensure gives the same signal:
    success there means in-process remote connects will be fast and the
    schema is ready, so requests never pay schema setup on the hot path.
    """
    code = (
        "import os, sys\n"
        "sys.path.insert(0, os.getcwd())\n"
        "import libsql\n"
        "from business.db import _LibsqlConnection, _ensure_schema\n"
        "raw = libsql.connect(database=os.environ['TURSO_DATABASE_URL'], "
        "auth_token=os.environ['TURSO_AUTH_TOKEN'], timeout=5.0)\n"
        "conn = _LibsqlConnection(raw, sync=False, remote=True)\n"
        "_ensure_schema(conn)\n"
        "conn.commit()\n"
        "conn.execute('SELECT 1').fetchone()\n"
        "conn.close()\n"
    )
    env = dict(os.environ)
    env["TURSO_DATABASE_URL"] = sync_url
    env["TURSO_AUTH_TOKEN"] = auth_token
    try:
        result = subprocess.run(
            [sys.executable, "-c", code], timeout=25,
            capture_output=True, text=True, env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "probe timed out after 25s"
    except Exception as exc:
        return False, f"{exc.__class__.__name__}: {exc}"[:200]
    if result.returncode == 0:
        return True, ""
    tail = (result.stderr or result.stdout or "").strip().splitlines()
    lines = [ln for ln in tail if ln.strip()]
    return False, (lines[-1] if lines else "probe failed")[:200]


def turso_config() -> tuple[str, str] | None:
    """(sync_url, auth_token) when Turso/libsql mode is configured, else None.

    Enabled by LEDGER_DB_DRIVER=libsql (local replica only, no sync) or by
    TURSO_DATABASE_URL + TURSO_AUTH_TOKEN (embedded-replica sync to Turso).
    """
    url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if url and token:
        return url, token
    if os.environ.get("LEDGER_DB_DRIVER", "").strip().lower() == "libsql":
        return "", ""
    return None


_LAST_TURSO_ERROR: str | None = None
_TURSO_DOWN_UNTIL: float = 0.0
_TURSO_PROBED_OK: bool = False
_TURSO_SCHEMA_OK: bool = False
# One long-lived libsql connection reused by every connect() in this
# process, serialized by an RLock held from connect() to close().  This is
# the documented Turso pattern for SQLite-shaped apps: reads are local
# (embedded replica), writes sync on commit.  Opening a fresh replica per
# request (sync + schema check each time) made /health take seconds and
# flapped under Render's health checks.
_SHARED_RAW = None
_SHARED_KEY: tuple | None = None
_SHARED_SCHEMA_KEY: tuple | None = None
_CREATE_LOCK = threading.Lock()
# Serializes write transactions on the shared connection.  Acquired at
# BEGIN/implicit-DML, released at commit/rollback — never for a whole
# connection lifetime, so the long-lived worker connection cannot starve
# request handlers (reads on the local replica stay lock-free).
_TXN_LOCK = threading.RLock()
_TXN_OWNER: int | None = None


def db_backend() -> str:
    """Backend in use: 'turso-libsql' / 'libsql-local' / 'sqlite-file', or
    'sqlite-fallback' when Turso is configured but currently unreachable."""
    if _LAST_TURSO_ERROR:
        return "sqlite-fallback"
    cfg = turso_config()
    if cfg is None:
        return "sqlite-file"
    return "turso-libsql" if cfg[0] else "libsql-local"


def _open_shared_libsql(path, sync_url: str, auth_token: str):
    """Return the process-wide shared libsql raw connection (creating and
    schema-ensuring it on first use per path/URL)."""
    global _SHARED_RAW, _SHARED_KEY, _SHARED_SCHEMA_KEY
    key = (str(path), sync_url or "")
    if _SHARED_RAW is not None and _SHARED_KEY == key:
        return _SHARED_RAW, key == _SHARED_SCHEMA_KEY
    with _CREATE_LOCK:
        if _SHARED_RAW is not None and _SHARED_KEY == key:
            return _SHARED_RAW, key == _SHARED_SCHEMA_KEY
        import libsql

        if _SHARED_RAW is not None:
            try:
                _SHARED_RAW.close()
            except Exception:
                pass
            _SHARED_RAW = None
            _SHARED_KEY = _SHARED_SCHEMA_KEY = None
        kwargs = {"timeout": 5.0, "_check_same_thread": False}
        if sync_url:
            kwargs["sync_url"] = sync_url
            kwargs["auth_token"] = auth_token
        raw = libsql.connect(database=str(path), **kwargs)
        conn = _LibsqlConnection(raw, sync=bool(sync_url), shared=True)
        conn.sync()
        for pragma in ("PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 5000",
                       "PRAGMA journal_mode = WAL"):
            try:
                conn.execute(pragma).fetchall()
            except Exception:
                pass
        _ensure_schema(conn)
        if conn.in_transaction:
            conn.commit()
        _SHARED_RAW, _SHARED_KEY, _SHARED_SCHEMA_KEY = raw, key, key
        return raw, True


def connect(db_path: str | Path | None = None):
    global _LAST_TURSO_ERROR, _TURSO_DOWN_UNTIL, _TURSO_PROBED_OK, _TURSO_SCHEMA_OK, _SHARED_SCHEMA_KEY
    path = Path(db_path) if db_path else DEFAULT_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = turso_config()
    if cfg is not None and time.monotonic() >= _TURSO_DOWN_UNTIL:
        sync_url, auth_token = cfg
        if sync_url and not _TURSO_PROBED_OK:
            ok, detail = _probe_turso(sync_url, auth_token)
            if not ok:
                _LAST_TURSO_ERROR = detail
                _TURSO_DOWN_UNTIL = time.monotonic() + 60.0
                print(f"[ledgerbook] Turso/libSQL unavailable ({detail}); "
                      f"falling back to local SQLite",
                      file=sys.stderr, flush=True)
            else:
                _TURSO_PROBED_OK = True
                _TURSO_SCHEMA_OK = True
        if not sync_url or _TURSO_PROBED_OK:
            try:
                raw, _ready = _open_shared_libsql(path, sync_url, auth_token)
            except Exception as exc:
                _LAST_TURSO_ERROR = f"{exc.__class__.__name__}: {exc}"[:200]
                _TURSO_DOWN_UNTIL = time.monotonic() + 60.0
                print(f"[ledgerbook] Turso/libSQL unavailable "
                      f"({_LAST_TURSO_ERROR}); falling back to local SQLite",
                      file=sys.stderr, flush=True)
            else:
                _LAST_TURSO_ERROR = None
                return _LibsqlConnection(raw, sync=bool(sync_url), shared=True)
    sqlite_conn = sqlite3.connect(path, timeout=10.0)
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_conn.execute("PRAGMA foreign_keys = ON")
    sqlite_conn.execute("PRAGMA busy_timeout = 5000")
    try:
        sqlite_conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        pass
    _ensure_schema(sqlite_conn)
    return sqlite_conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }


def _ensure_schema(conn: sqlite3.Connection) -> None:
    tables = _table_names(conn)
    if "meta" in tables and "schema_migrations" in tables:
        _migrate_to_v3(conn)
        _migrate_to_v4(conn)
        return
    if "customers" in tables:  # version 1 database: preserve and migrate
        _migrate_v1(conn)
        return
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (?, ?)",
        (2, "normalized_minor_units_outbox_proposals"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (?, ?)",
        (3, "realtime_scheduling_scheduled_for"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (?, ?)",
        (4, "ghostbook_import_provenance_khata_mobile"),
    )
    conn.commit()


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    """Add explicit UTC ``deliveries.scheduled_for`` to a v2 database in place."""
    current = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations"
    ).fetchone()["v"]
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(deliveries)").fetchall()
    }
    if int(current) >= 3 and "scheduled_for" in columns:
        if int(current) >= 4:
            return
        return
    if "scheduled_for" not in columns:
        try:
            conn.execute("ALTER TABLE deliveries ADD COLUMN scheduled_for TEXT")
        except sqlite3.OperationalError:
            if "scheduled_for" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(deliveries)").fetchall()
            }:
                raise
    conn.execute(
        "UPDATE deliveries SET scheduled_for = COALESCE(scheduled_for, next_attempt_at,"
        " created_at) WHERE scheduled_for IS NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_deliveries_scheduled"
        " ON deliveries (state, scheduled_for)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (3, ?)",
        ("realtime_scheduling_scheduled_for",),
    )
    conn.commit()


_V4_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS khata_entries (
    id              INTEGER PRIMARY KEY,
    customer_id     INTEGER NOT NULL REFERENCES customers(id),
    party_source_id TEXT,
    kind            TEXT NOT NULL CHECK (kind IN ('gave', 'got')),
    amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),
    note            TEXT,
    entry_date      TEXT NOT NULL,
    source          TEXT NOT NULL DEFAULT 'local',
    source_id       TEXT,
    exported_at     TEXT,
    received_at     TEXT,
    imported_at     TEXT,
    data_updated_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS loan_charges (
    id              INTEGER PRIMARY KEY,
    loan_id         INTEGER NOT NULL REFERENCES loans(id),
    amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),
    note            TEXT,
    charge_date     TEXT,
    source          TEXT NOT NULL DEFAULT 'local',
    source_id       TEXT,
    exported_at     TEXT,
    received_at     TEXT,
    imported_at     TEXT,
    data_updated_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS backup_imports (
    id              INTEGER PRIMARY KEY,
    source          TEXT NOT NULL,
    app             TEXT,
    version         INTEGER,
    filename        TEXT,
    content_sha256  TEXT NOT NULL,
    business        TEXT,
    exported_at     TEXT,
    received_at     TEXT NOT NULL,
    imported_at     TEXT NOT NULL,
    data_updated_at TEXT,
    stats_json      TEXT NOT NULL DEFAULT '{}',
    raw_json        TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS mobile_users (
    id               INTEGER PRIMARY KEY,
    customer_id      INTEGER NOT NULL UNIQUE REFERENCES customers(id),
    phone            TEXT,
    phone_normalized TEXT NOT NULL UNIQUE,
    display_name     TEXT,
    role             TEXT NOT NULL DEFAULT 'customer',
    credential_salt  TEXT,
    credential_hash  TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS mobile_sessions (
    token        TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES mobile_users(id),
    created_at   TEXT NOT NULL,
    expires_at   TEXT,
    last_seen_at TEXT
);
"""


def _add_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> bool:
    cols = {row["name"] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    if column in cols:
        return False
    try:
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {column} {definition}')
        return True
    except sqlite3.OperationalError:
        cols = {row["name"] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
        if column not in cols:
            raise
        return False


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    """Add provenance, khata, backup snapshots and mobile sessions in place."""
    current = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations"
    ).fetchone()["v"]
    if int(current) >= 4:
        return
    # A very old/minimal database may only have a subset of tables; create any
    # missing base tables first so the in-place ALTERs always find their target.
    missing = {"customers", "loans", "installments", "payments"} - _table_names(conn)
    if missing:
        conn.executescript(SCHEMA)
    for column, definition in (
        ("source", "TEXT NOT NULL DEFAULT 'local'"),
        ("source_id", "TEXT"),
        ("party_type", "TEXT NOT NULL DEFAULT 'customer'"),
        ("address", "TEXT"),
        ("phone_normalized", "TEXT"),
        ("exported_at", "TEXT"),
        ("received_at", "TEXT"),
        ("imported_at", "TEXT"),
        ("data_updated_at", "TEXT"),
    ):
        _add_column(conn, "customers", column, definition)
    for column, definition in (
        ("source", "TEXT NOT NULL DEFAULT 'local'"),
        ("source_id", "TEXT"),
        ("gb_meta_json", "TEXT"),
        ("fee_minor", "INTEGER NOT NULL DEFAULT 0"),
        ("late_fee_minor", "INTEGER NOT NULL DEFAULT 0"),
        ("waived_minor", "INTEGER NOT NULL DEFAULT 0"),
        ("exported_at", "TEXT"),
        ("received_at", "TEXT"),
        ("imported_at", "TEXT"),
        ("data_updated_at", "TEXT"),
    ):
        _add_column(conn, "loans", column, definition)
    for column, definition in (
        ("source", "TEXT NOT NULL DEFAULT 'local'"),
        ("source_id", "TEXT"),
        ("exported_at", "TEXT"),
        ("received_at", "TEXT"),
        ("imported_at", "TEXT"),
        ("data_updated_at", "TEXT"),
    ):
        _add_column(conn, "installments", column, definition)
    for column, definition in (
        ("source_id", "TEXT"),
        ("exported_at", "TEXT"),
        ("received_at", "TEXT"),
        ("imported_at", "TEXT"),
        ("data_updated_at", "TEXT"),
    ):
        _add_column(conn, "payments", column, definition)
    conn.executescript(_V4_TABLES_SQL)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_customers_phone_norm ON customers (phone_normalized)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_source_ref"
        " ON customers (source, source_id) WHERE source_id IS NOT NULL"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_loans_source_ref"
        " ON loans (source, source_id) WHERE source_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_payments_source_ref ON payments (source, source_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_khata_customer ON khata_entries (customer_id)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_khata_source_ref"
        " ON khata_entries (source, source_id) WHERE source_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_loan_charges_loan ON loan_charges (loan_id)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_loan_charges_source_ref"
        " ON loan_charges (source, source_id) WHERE source_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_backup_imports_hash ON backup_imports (content_sha256)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mobile_sessions_user ON mobile_sessions (user_id)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (4, ?)",
        ("ghostbook_import_provenance_khata_mobile",),
    )
    conn.commit()


def _migrate_v1(conn: sqlite3.Connection) -> None:
    """Migrate the original prototype schema in place.

    Old money was REAL major units and old status was stored.  Payments were
    stored without allocations.  We rebuild allocations FIFO per loan, turn
    each legacy payment into an idempotent payment row, and import any legacy
    ``paid`` instalments that lacked a payment into explicit settlement rows.
    """
    tables = _table_names(conn)
    conn.execute("PRAGMA foreign_keys = OFF")
    for table in ("customers", "loans", "installments", "payments", "notifications"):
        if table in tables:
            conn.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")

    conn.executescript(SCHEMA)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in conn.execute("SELECT * FROM legacy_customers ORDER BY id"):
            conn.execute(
                "INSERT INTO customers (id, name, email, phone, created_at) VALUES (?, ?, ?, ?, ?)",
                (row["id"], row["name"], row["email"], row["phone"], row["created_at"]),
            )

        installment_rows = conn.execute(
            "SELECT * FROM legacy_installments ORDER BY loan_id, seq"
        ).fetchall()
        for row in conn.execute("SELECT * FROM legacy_loans ORDER BY id"):
            conn.execute(
                "INSERT INTO loans (id, customer_id, product, principal_minor, annual_rate_bps,"
                " term_months, start_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"], row["customer_id"], row["product"],
                    to_minor(row["principal"]), pct_to_bps(row["annual_rate_pct"]),
                    row["term_months"], row["start_date"],
                ),
            )

        balances: dict[int, int] = {}
        legacy_status: dict[int, str] = {}
        by_loan: dict[int, list[int]] = {}
        for row in installment_rows:
            amount_minor = to_minor(row["amount"])
            conn.execute(
                "INSERT INTO installments (id, loan_id, seq, due_date, amount_minor)"
                " VALUES (?, ?, ?, ?, ?)",
                (row["id"], row["loan_id"], row["seq"], row["due_date"], amount_minor),
            )
            balances[int(row["id"])] = amount_minor
            legacy_status[int(row["id"])] = str(row["status"] or "pending")
            by_loan.setdefault(int(row["loan_id"]), []).append(int(row["id"]))

        def allocate(payment_id: int, loan_id: int, amount: int, preferred: int | None = None) -> None:
            remaining = amount
            order = list(by_loan.get(loan_id, []))
            if preferred in order:
                order.remove(preferred)
                order.insert(0, preferred)
            for inst_id in order:
                if remaining <= 0:
                    break
                take = min(remaining, balances[inst_id])
                if take <= 0:
                    continue
                conn.execute(
                    "INSERT INTO payment_allocations (payment_id, installment_id, amount_minor)"
                    " VALUES (?, ?, ?)",
                    (payment_id, inst_id, take),
                )
                balances[inst_id] -= take
                remaining -= take

        if "payments" in tables:
            for row in conn.execute("SELECT * FROM legacy_payments ORDER BY id"):
                amount = max(1, to_minor(row["amount"]))
                conn.execute(
                    "INSERT INTO payments (id, loan_id, amount_minor, method, paid_at,"
                    " idempotency_key, source) VALUES (?, ?, ?, ?, ?, ?, 'legacy')",
                    (row["id"], row["loan_id"], amount, row["method"] or "legacy",
                     row["paid_at"], f"legacy:{row['id']}"),
                )
                allocate(int(row["id"]), int(row["loan_id"]), amount,
                         row["installment_id"] if "installment_id" in row.keys() else None)

        # Legacy CSV/seed rows could say "paid" without having a payment row.
        for inst_id, state in legacy_status.items():
            if state == "paid" and balances[inst_id] > 0:
                row = conn.execute(
                    "SELECT i.loan_id, i.due_date, l.currency FROM installments i"
                    " JOIN loans l ON l.id = i.loan_id WHERE i.id = ?", (inst_id,)
                ).fetchone()
                amount = balances[inst_id]
                cur = conn.execute(
                    "INSERT INTO payments (loan_id, amount_minor, method, paid_at,"
                    " idempotency_key, source) VALUES (?, ?, 'import', ?, ?, 'legacy')",
                    (row["loan_id"], amount, row["due_date"], f"legacy-settled:{inst_id}"),
                )
                conn.execute(
                    "INSERT INTO payment_allocations (payment_id, installment_id, amount_minor)"
                    " VALUES (?, ?, ?)", (cur.lastrowid, inst_id, amount),
                )
                balances[inst_id] = 0

        if "notifications" in tables:
            for row in conn.execute("SELECT * FROM legacy_notifications ORDER BY id"):
                if row["installment_id"] is None:
                    continue
                dedupe = f"{row['dedupe_key']}:legacy"
                cur = conn.execute(
                    "INSERT OR IGNORE INTO notifications (customer_id, installment_id, kind,"
                    " channel, recipient, body, state, dedupe_key, origin, created_by,"
                    " created_at, approved_at, updated_at) VALUES (?, ?, ?, 'legacy_outbox',"
                    " NULL, ?, 'archived', ?, 'legacy', 'migration', ?, ?, ?)",
                    (row["customer_id"], row["installment_id"], row["kind"], row["message"],
                     dedupe, row["created_at"], row["sent_at"] or row["created_at"],
                     row["sent_at"] or row["created_at"]),
                )
                if cur.rowcount:
                    conn.execute(
                        "INSERT INTO deliveries (notification_id, channel, state, attempt_count,"
                        " max_attempts, scheduled_for, next_attempt_at, delivered_at,"
                        " created_at, updated_at)"
                        " VALUES (?, 'legacy_outbox', 'delivered', 1, 1, ?, ?, ?, ?, ?)",
                        (cur.lastrowid, row["created_at"], row["created_at"],
                         row["sent_at"] or row["created_at"],
                         row["created_at"], row["sent_at"] or row["created_at"]),
                    )

        _create_devices(conn)
        for table in ("customers", "loans", "installments", "payments", "notifications"):
            conn.execute(f"DROP TABLE IF EXISTS legacy_{table}")
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (?, ?)",
            (2, "normalized_minor_units_outbox_proposals"),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (3, ?)",
            ("realtime_scheduling_scheduled_for",),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (4, ?)",
            ("ghostbook_import_provenance_khata_mobile",),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def reset(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Empty the business tables but keep schema/migrations.  Explicit action only."""
    conn = connect(db_path)
    conn.execute("PRAGMA foreign_keys = OFF")
    for table in BUSINESS_TABLES:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("DELETE FROM meta")
    if "sqlite_sequence" in _table_names(conn):
        for table in BUSINESS_TABLES:
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.commit()
    return conn


def _create_devices(conn: sqlite3.Connection) -> int:
    added = 0
    customers = conn.execute(
        "SELECT c.id, c.name FROM customers c LEFT JOIN devices d ON d.customer_id = c.id"
        " WHERE d.id IS NULL ORDER BY c.id"
    ).fetchall()
    for customer in customers:
        token = "dev_" + secrets.token_urlsafe(18)
        conn.execute(
            "INSERT INTO devices (customer_id, token) VALUES (?, ?)", (customer["id"], token)
        )
        added += 1
    return added


# ── money / dates ──────────────────────────────────────────────────────────
def add_months(day: date, months: int) -> date:
    total = (day.year * 12 + day.month - 1) + months
    year, month = divmod(total, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def schedule(start: date, term_months: int, _monthly_emi: float = 0) -> list[date]:
    """Monthly due dates for `term_months` instalments starting after `start`."""
    return [add_months(start, i + 1) for i in range(term_months)]


# ── seeding ────────────────────────────────────────────────────────────────
def seed(
    conn: sqlite3.Connection,
    customers: int = 10,
    loans_per_customer: int = 2,
    rng_seed: int = 7,
    today: date | None = None,
) -> dict:
    """Insert a deterministic synthetic book with fictional contact data."""
    today = today or clock.today(conn)
    rng = Random(rng_seed)
    stats = {"customers": 0, "loans": 0, "installments": 0, "paid": 0,
             "partial": 0, "unpaid": 0, "devices": 0}

    for i in range(1, customers + 1):
        name = f"{_FIRST_NAMES[(i - 1) % len(_FIRST_NAMES)]} {_LAST_INITIALS[(i - 1) % len(_LAST_INITIALS)]}."
        email = f"customer{i:03d}@example.com"
        phone = f"555-01{i:02d}"  # fictional 555-01xx block
        cur = conn.execute(
            "INSERT INTO customers (name, email, phone) VALUES (?, ?, ?)",
            (name, email, phone),
        )
        customer_id = cur.lastrowid
        stats["customers"] += 1

        for j in range(loans_per_customer):
            product = ("personal", "card_emi", "small_business")[j % 3]
            principal_minor = to_minor(round(rng.uniform(20_000, 250_000), 2))
            rate = round(rng.uniform(9.0, 18.0), 2)
            term = (12, 18, 24, 36)[j % 4]
            # Keep the synthetic book hopeful: most of the term is collected
            # and the final instalment lands on the current business date, so
            # the demo has recovered money to show and a small live to-do.
            start = add_months(today, -term)
            monthly_minor = emi_minor(principal_minor, rate, term)
            loan_cur = conn.execute(
                "INSERT INTO loans (customer_id, product, principal_minor, annual_rate_bps,"
                " term_months, start_date) VALUES (?, ?, ?, ?, ?, ?)",
                (customer_id, product, principal_minor, pct_to_bps(rate), term, start.isoformat()),
            )
            loan_id = loan_cur.lastrowid
            stats["loans"] += 1

            for seq, due in enumerate(schedule(start, term), start=1):
                inst_cur = conn.execute(
                    "INSERT INTO installments (loan_id, seq, due_date, amount_minor)"
                    " VALUES (?, ?, ?, ?)",
                    (loan_id, seq, due.isoformat(), monthly_minor),
                )
                installment_id = inst_cur.lastrowid
                stats["installments"] += 1
                if due >= today:
                    continue
                roll = rng.random()
                if roll < 0.90:
                    method = rng.choice(("upi", "neft", "card"))
                    pay_cur = conn.execute(
                        "INSERT INTO payments (loan_id, amount_minor, method, paid_at,"
                        " idempotency_key, source) VALUES (?, ?, ?, ?, ?, 'seed')",
                        (loan_id, monthly_minor, method, f"{due.isoformat()}T10:00:00Z",
                         f"seed:{loan_id}:{seq}"),
                    )
                    conn.execute(
                        "INSERT INTO payment_allocations (payment_id, installment_id, amount_minor)"
                        " VALUES (?, ?, ?)", (pay_cur.lastrowid, installment_id, monthly_minor),
                    )
                    stats["paid"] += 1
                elif roll < 0.97:
                    partial_minor = max(100, int(monthly_minor * rng.uniform(0.3, 0.65)))
                    partial_minor = min(partial_minor, monthly_minor - 100)
                    pay_cur = conn.execute(
                        "INSERT INTO payments (loan_id, amount_minor, method, paid_at,"
                        " idempotency_key, source) VALUES (?, ?, ?, ?, ?, 'seed')",
                        (loan_id, partial_minor, "upi", f"{due.isoformat()}T11:00:00Z",
                         f"seed:{loan_id}:{seq}"),
                    )
                    conn.execute(
                        "INSERT INTO payment_allocations (payment_id, installment_id, amount_minor)"
                        " VALUES (?, ?, ?)", (pay_cur.lastrowid, installment_id, partial_minor),
                    )
                    stats["partial"] += 1
                else:
                    stats["unpaid"] += 1

    stats["devices"] = _create_devices(conn)
    clock.touch_data(conn, f"seed:rng={rng_seed}")
    conn.commit()
    return stats


# ── CSV import ─────────────────────────────────────────────────────────────
_COLUMN_ALIASES = {
    "id": ("loan_id", "loanid", "id", "customer_id", "loan_reference"),
    "name": ("name", "customer", "borrower", "applicant", "customer_name"),
    "email": ("email", "e_mail", "mail"),
    "phone": ("phone", "mobile", "whatsapp", "contact", "contact_number"),
    "amount": ("loan_amount", "loanamount", "amount", "principal", "funded_amnt"),
    "term": ("term", "loan_amount_term", "loanamntterm", "tenure", "months"),
    "rate": ("interest_rate", "int_rate", "rate", "annual_rate_pct"),
    "start": ("start_date", "origination_date", "issued_date", "date"),
    "due": ("due_date", "payment_date", "instalment_date"),
    "paid_at": ("paid_at", "paid_on", "settled_at", "payment_received_at"),
    "status": ("status", "loan_status", "payment_status"),
}


def _pick(columns: list[str], key: str) -> str | None:
    lowered = {c.strip().lower(): c for c in columns}
    for alias in _COLUMN_ALIASES[key]:
        if alias in lowered:
            return lowered[alias]
    return None


def _num(value) -> float:
    try:
        return float(str(value).strip().replace(",", "") or 0)
    except ValueError:
        return 0.0


def import_csv(conn: sqlite3.Connection, path: str | Path, limit: int = 200) -> dict:
    """Load an instalment-ledger or Kaggle-style loan CSV into the ledger.

    Money is converted at the boundary.  A row marked paid becomes a payment
    plus a full allocation, not a magic status flag.  Invalid rows are counted
    instead of silently creating empty loans.
    """
    path = Path(path)
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        columns = [c for c in (reader.fieldnames or [])]
        rows = list(reader)[:limit]

    if not columns:
        raise ValueError("CSV has no header row")

    id_col = _pick(columns, "id")
    name_col = _pick(columns, "name")
    email_col = _pick(columns, "email")
    phone_col = _pick(columns, "phone")
    amount_col = _pick(columns, "amount")
    term_col = _pick(columns, "term")
    due_col = _pick(columns, "due")
    rate_col = _pick(columns, "rate")
    paid_at_col = _pick(columns, "paid_at")
    status_col = _pick(columns, "status")

    imported_at = clock.now_iso()
    today = clock.today(conn)
    stats = {"rows": len(rows), "customers": 0, "loans": 0, "installments": 0, "skipped": 0}
    cache: dict[str, int] = {}

    def customer_for(row: dict) -> int:
        key = (row.get(id_col) or row.get(name_col) or "anonymous").strip()
        display_name = (row.get(name_col) or key or "anonymous").strip()
        raw_phone = (row.get(phone_col) or "").strip() if phone_col else ""
        raw_email = (row.get(email_col) or "").strip() if email_col else ""
        if key in cache:
            return cache[key]
        slug = "".join(ch for ch in key.lower() if ch.isalnum())[:24] or "customer"
        email = raw_email or f"{slug}@example.com"
        conn.execute(
            "INSERT INTO customers (name, email, phone) VALUES (?, ?, ?)"
            " ON CONFLICT(email) DO NOTHING", (display_name or key, email, raw_phone or None),
        )
        if raw_phone:
            conn.execute(
                "UPDATE customers SET phone = ? WHERE email = ? AND (phone IS NULL OR phone = '')",
                (raw_phone, email),
            )
        db_row = conn.execute("SELECT id FROM customers WHERE email = ?", (email,)).fetchone()
        if db_row["id"] and not conn.execute(
            "SELECT 1 FROM loans WHERE customer_id = ?", (db_row["id"],)
        ).fetchone():
            stats["customers"] += 1
        cache[key] = int(db_row["id"])
        return int(db_row["id"])

    def paid_timestamp(row: dict) -> str:
        raw = str(row.get(paid_at_col) or "").strip() if paid_at_col else ""
        if raw:
            try:
                return clock.to_iso(clock.parse_iso(raw))
            except ValueError:
                pass
        return imported_at

    for row in rows:
        if amount_col is None:
            stats["skipped"] += 1
            continue
        customer_id = customer_for(row)

        if due_col and amount_col:
            amount_minor = to_minor(_num(row.get(amount_col)))
            try:
                due = date.fromisoformat((row.get(due_col) or "").strip()[:10])
            except ValueError:
                stats["skipped"] += 1
                continue
            if amount_minor <= 0:
                stats["skipped"] += 1
                continue
            ref = (row.get(id_col) or "").strip()
            loan_id = _existing_loan(conn, customer_id, ref)
            if loan_id is None:
                loan_id = _new_loan(
                    conn, customer_id, principal_minor=max(amount_minor * 12, 50_000),
                    product=f"csv:{ref or 'ledger'}",
                )
                stats["loans"] += 1
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM installments WHERE loan_id = ?",
                (loan_id,),
            ).fetchone()[0]
            cur = conn.execute(
                "INSERT OR IGNORE INTO installments (loan_id, seq, due_date, amount_minor)"
                " VALUES (?, ?, ?, ?)", (loan_id, seq, due.isoformat(), amount_minor),
            )
            if not cur.rowcount:
                stats["skipped"] += 1
                continue
            inst_id = int(cur.lastrowid)
            stats["installments"] += 1
            status = (row.get(status_col) or "").strip().lower() if status_col else ""
            if status in ("paid", "y", "full"):
                pay = conn.execute(
                    "INSERT OR IGNORE INTO payments (loan_id, amount_minor, method, paid_at,"
                    " idempotency_key, source) VALUES (?, ?, 'import', ?, ?, 'csv')",
                    (loan_id, amount_minor, paid_timestamp(row),
                     f"csv-paid:{loan_id}:{seq}"),
                )
                if pay.rowcount:
                    conn.execute(
                        "INSERT INTO payment_allocations (payment_id, installment_id, amount_minor)"
                        " VALUES (?, ?, ?)", (pay.lastrowid, inst_id, amount_minor),
                    )
            continue

        principal = _num(row.get(amount_col))
        if principal <= 0:
            stats["skipped"] += 1
            continue
        if principal < 1000:
            principal *= 1000  # Kaggle loan datasets usually quote thousands
        term = int(_num(row.get(term_col)) or 12) or 12
        rate = _num(row.get(rate_col)) if rate_col else 12.0
        principal_minor = to_minor(principal)
        loan_id = _new_loan(conn, customer_id, principal_minor=principal_minor,
                            term=term, rate=rate, product="csv:application")
        stats["loans"] += 1
        monthly_minor = emi_minor(principal_minor, rate, term)
        for seq, due in enumerate(schedule(add_months(today, -1), term), start=1):
            conn.execute(
                "INSERT OR IGNORE INTO installments (loan_id, seq, due_date, amount_minor)"
                " VALUES (?, ?, ?, ?)", (loan_id, seq, due.isoformat(), monthly_minor),
            )
            stats["installments"] += 1

    stats["imported_at"] = imported_at
    stats["timezone"] = clock.timezone_name(conn)
    stats["business_date"] = today.isoformat()
    clock.set_setting(conn, "last_import_at", imported_at)
    clock.set_setting(conn, "last_import_source", path.name)
    clock.set_setting(conn, "last_import_rows", stats["rows"])
    clock.touch_data(conn, f"csv:{path.name}", now=imported_at)
    events.emit(
        conn, "db", "data.imported",
        f"Imported {stats['installments']} instalment(s), {stats['loans']} loan(s) from {path.name}",
        entity_type="data_import", entity_id=path.name,
        data={"rows": stats["rows"], "installments": stats["installments"],
              "loans": stats["loans"], "customers": stats["customers"],
              "skipped": stats["skipped"], "imported_at": imported_at,
              "timezone": stats["timezone"]},
    )
    conn.commit()
    return stats


def _existing_loan(conn: sqlite3.Connection, customer_id: int, ref) -> int | None:
    if not ref:
        return None
    row = conn.execute(
        "SELECT id FROM loans WHERE customer_id = ? AND product = ? LIMIT 1",
        (customer_id, f"csv:{ref}"),
    ).fetchone()
    return int(row["id"]) if row else None


def _new_loan(conn: sqlite3.Connection, customer_id: int, principal_minor: int,
              term: int = 12, rate: float = 12.0, product: str = "csv") -> int:
    cur = conn.execute(
        "INSERT INTO loans (customer_id, product, principal_minor, annual_rate_bps,"
        " term_months, start_date) VALUES (?, ?, ?, ?, ?, ?)",
        (customer_id, product, principal_minor, pct_to_bps(rate), term, clock.today(conn).isoformat()),
    )
    return int(cur.lastrowid)


def counts(conn: sqlite3.Connection) -> dict:
    out = {}
    for table in ("customers", "loans", "installments", "payments", "notifications",
                  "deliveries", "device_inbox", "devices", "action_proposals",
                  "khata_entries", "loan_charges", "backup_imports", "mobile_users",
                  "mobile_sessions"):
        out[table] = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
    return out


# Re-exported for older callers/tests.
__all__ = [
    "connect", "reset", "seed", "import_csv", "counts", "emi", "emi_minor", "add_months",
    "schedule", "from_minor", "to_minor", "pct_to_bps", "bps_to_pct", "DEFAULT_DB",
    "DEFAULT_LEGACY_OUTBOX", "SCHEMA_VERSION",
]
