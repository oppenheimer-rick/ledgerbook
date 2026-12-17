"""Hosted / live-demo entry point for LedgerBook.

Environment variables:

    PORT                 HTTP port (default 8100)
    LEDGER_HOST          bind address (default 0.0.0.0)
    LEDGER_DB            SQLite path (default /tmp/opencode/ledger-live.sqlite3)
    LEDGER_DEMO          "1" enables reset/advance demo controls (default "0")
    LEDGER_SEED_DEMO     "1" seeds a synthetic book on an empty DB and creates
                         a ready demo mobile login (default "1")
    LEDGER_DEMO_PHONE    demo account phone (default 9000000001)
    LEDGER_DEMO_PIN      demo account PIN (default 1234)
    LEDGER_DEMO_NAME     optional demo display name

Run directly:

    python -m business.hosted

or via the included Dockerfile:

    docker build -f business/Dockerfile -t ledgerbook-demo .
    docker run -p 8100:8100 ledgerbook-demo
"""
from __future__ import annotations

import os

from . import db, mobile


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off", ""}


def demo_settings() -> dict:
    return {
        "seed": _flag("LEDGER_SEED_DEMO", True),
        "phone": os.environ.get("LEDGER_DEMO_PHONE", "9000000001"),
        "credential": os.environ.get("LEDGER_DEMO_PIN", "1234"),
        "name": os.environ.get("LEDGER_DEMO_NAME") or None,
    }


def prepare_demo_book(db_path: str) -> dict | None:
    """Ensure an empty hosted demo DB has synthetic data + a demo login."""
    settings = demo_settings()
    if not settings["seed"]:
        return None
    conn = db.connect(db_path)
    try:
        empty = conn.execute("SELECT COUNT(*) AS n FROM customers").fetchone()["n"] == 0
        if empty:
            db.seed(conn)
        info = mobile.ensure_demo_account(
            conn,
            phone=settings["phone"],
            credential=settings["credential"],
            name=settings["name"],
        )
        return {
            "phone": info["phone"],
            "credential": info["credential"],
            "name": info["name"],
        }
    finally:
        conn.close()


def create_hosted_app():
    from .api import create_app

    db_path = os.environ.get("LEDGER_DB") or "/tmp/opencode/ledger-live.sqlite3"
    demo_flag = _flag("LEDGER_DEMO", False)
    demo_login = prepare_demo_book(db_path)
    return create_app(db_path, demo=demo_flag, start_worker=True,
                      demo_login=demo_login)


app = create_hosted_app()


def main() -> None:
    import uvicorn

    host = os.environ.get("LEDGER_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8100"))
    print(f"LedgerBook (Business) → http://{host}:{port}/", flush=True)
    print(f"GhostBook 2.5 owner app → http://{host}:{port}/ghostbook", flush=True)
    print(f"LedgerBook (Khata) app → http://{host}:{port}/mobile", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="info", proxy_headers=True)


if __name__ == "__main__":
    main()
