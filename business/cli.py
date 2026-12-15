"""Command line for the ledger prototype.

    python -m business demo                 # server + worker + control room
    python -m business seed                 # build a synthetic book
    python -m business status               # portfolio totals
    python -m business due --days 7         # what needs collecting
    python -m business notify --days 7      # queue + deliver local inbox reminders
    python -m business notify --days 7 --schedule   # queue at day-before triggers
    python -m business schedule             # show clock, timezone and auto-send policy
    python -m business schedule --manual    # switch to manual send
    python -m business schedule --timezone Asia/Kolkata --lead-days 1 --send-time 09:00
    python -m business pay --loan 3 --amount 5000
    python -m business advance 1            # move the demo business date
    python -m business import-ghostbook backup.json  # import GhostBook v2 backup
    python -m business mobile-users         # list LedgerBook (Khata) logins
    python -m business sql "SELECT ..."     # read-only SQL
    python -m business serve                # FastAPI backend on :8100
    python -m business loop "task"          # generic loop with proposal-only tools

Admin commands read/write SQLite directly through the service layer.  The
control room and device page go through the HTTP API instead.  Both share the
same deterministic rules.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import clock, db, events, importer, mobile, notify, service, worker
from .agent import run_business_loop


def _cmd_seed(args) -> int:
    conn = db.reset(args.db)
    try:
        stats = db.seed(conn, customers=args.customers, loans_per_customer=args.loans,
                        rng_seed=args.rng_seed)
        counts = db.counts(conn)
    finally:
        conn.close()
    print(json.dumps({"seeded": stats, "counts": counts}, indent=2))
    return 0


def _cmd_status(args) -> int:
    conn = db.connect(args.db)
    try:
        summary = service.portfolio_summary(conn)
        summary["latest_scan"] = notify.latest_scan(conn)
        summary["schedule"] = clock.schedule_view(conn)
        summary["last_phone_import"] = importer.freshness(conn)
        print(json.dumps(summary, indent=2))
    finally:
        conn.close()
    return 0


def _cmd_due(args) -> int:
    conn = db.connect(args.db)
    try:
        rows = service.due_list(conn, days_ahead=args.days, scope=args.scope)
    finally:
        conn.close()
    print(json.dumps({"count": len(rows), "rows": rows[: args.limit]}, indent=2))
    return 0


def _cmd_notify(args) -> int:
    conn = db.connect(args.db)
    try:
        result = notify.run_due_scan(conn, days_ahead=args.days, scope=args.scope,
                                     dry_run=args.dry_run, created_by="cli",
                                     scheduled=bool(getattr(args, "schedule", False)))
    finally:
        conn.close()
    if not args.dry_run:
        outcomes = worker.drain_worker(args.db, max_jobs=args.max_deliveries)
        result["deliveries"] = outcomes
    # Keep CLI output readable: full created items can be large.
    result.pop("items", None)
    print(json.dumps(result, indent=2))
    return 0


def _cmd_pay(args) -> int:
    conn = db.connect(args.db)
    try:
        result = service.record_payment(conn, args.loan, args.amount, args.method,
                                        idempotency_key=args.idempotency_key)
    finally:
        conn.close()
    print(json.dumps(result, indent=2))
    return 0 if "error" not in result else 1


def _cmd_advance(args) -> int:
    conn = db.connect(args.db)
    try:
        new_date = clock.advance_days(conn, args.days)
        clock.touch_data(conn, "demo.advance")
        events.emit(conn, "api", "demo.advance",
                    f"Business date advanced by {args.days} day(s) to {new_date}",
                    data={"days": args.days, "business_date": new_date})
        conn.commit()
    finally:
        conn.close()
    print(json.dumps({"business_date": new_date, "days": args.days}, indent=2))
    return 0


def _cmd_deliver(args) -> int:
    outcomes = worker.drain_worker(args.db, max_jobs=args.max)
    print(json.dumps({"processed": len(outcomes), "outcomes": outcomes}, indent=2))
    return 0


def _cmd_import(args) -> int:
    conn = db.connect(args.db)
    try:
        result = db.import_csv(conn, args.path, limit=args.limit)
    finally:
        conn.close()
    print(json.dumps(result, indent=2))
    return 0


def _cmd_import_ghostbook(args) -> int:
    from pathlib import Path
    path = Path(args.path)
    raw_text = path.read_text(encoding="utf-8-sig")
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        print(f"ERROR: backup is not valid JSON: {exc}", file=sys.stderr)
        return 2
    conn = db.connect(args.db)
    try:
        result = importer.import_ghostbook(
            conn, payload, filename=path.name, raw_text=raw_text,
        )
    finally:
        conn.close()
    print(json.dumps(result, indent=2))
    return 0


def _cmd_mobile_users(args) -> int:
    conn = db.connect(args.db)
    try:
        rows = mobile.list_users(conn)
    finally:
        conn.close()
    print(json.dumps({"count": len(rows), "rows": rows}, indent=2))
    return 0


def _cmd_schedule(args) -> int:
    conn = db.connect(args.db)
    try:
        if getattr(args, "use_real_date", False):
            clock.clear_business_date(conn)
            clock.touch_data(conn, "schedule.use_real_date")
        raw = cli_schedule_updates(args)
        if raw:
            view = clock.configure_schedule(
                conn,
                timezone_name_value=raw.get("timezone_name_value"),
                lead_days=raw.get("lead_days"),
                send_time=raw.get("send_time"),
                auto_schedule=raw.get("auto_schedule"),
            )
            events.emit(
                conn, "api", "schedule.updated",
                f"Reminder schedule: auto={'on' if view['auto_schedule'] else 'manual'}, "
                f"{view['reminder_lead_days']}d before at {view['reminder_send_time']} "
                f"({view['timezone']})",
                data={"auto_schedule": view["auto_schedule"],
                      "reminder_lead_days": view["reminder_lead_days"],
                      "reminder_send_time": view["reminder_send_time"],
                      "timezone": view["timezone"]},
            )
        conn.commit()
        view = clock.schedule_view(conn)
    finally:
        conn.close()
    print(json.dumps(view, indent=2))
    return 0


def cli_schedule_updates(args) -> dict:
    updates: dict = {}
    if getattr(args, "timezone", None) is not None:
        updates["timezone_name_value"] = args.timezone
    if getattr(args, "lead_days", None) is not None:
        updates["lead_days"] = args.lead_days
    if getattr(args, "send_time", None) is not None:
        updates["send_time"] = args.send_time
    if getattr(args, "auto", False):
        updates["auto_schedule"] = True
    elif getattr(args, "manual", False):
        updates["auto_schedule"] = False
    return updates


def _cmd_sql(args) -> int:
    conn = db.connect(args.db)
    try:
        rows = service.query(conn, args.sql)
    finally:
        conn.close()
    print(json.dumps({"count": len(rows), "rows": rows[:50]}, indent=2))
    return 0


def _cmd_serve(args) -> int:
    from .api import run_server
    run_server(host=args.host, port=args.port, db_path=args.db, demo=args.demo)
    return 0


def _cmd_demo(args) -> int:
    from .api import run_server
    demo_login = None
    conn = db.connect(args.db)
    try:
        empty = conn.execute("SELECT COUNT(*) AS n FROM customers").fetchone()["n"] == 0
        stats = None
        if args.reset:
            conn.close()
            conn = db.reset(args.db)
            stats = db.seed(conn)
        elif empty:
            stats = db.seed(conn)
        if stats:
            info = mobile.ensure_demo_account(
                conn,
                phone=os.environ.get("LEDGER_DEMO_PHONE", "9000000001"),
                credential=os.environ.get("LEDGER_DEMO_PIN", "1234"),
                name=os.environ.get("LEDGER_DEMO_NAME") or None,
            )
            demo_login = {"phone": info["phone"], "credential": info["credential"],
                          "name": info["name"]}
    finally:
        conn.close()
    if stats:
        print(f"Seeded demo book: {stats['customers']} customers, {stats['loans']} loans.", flush=True)
    print(f"LedgerBook (Business) → http://{args.host}:{args.port}/", flush=True)
    print(f"LedgerBook (Khata) app → http://{args.host}:{args.port}/mobile", flush=True)
    if demo_login:
        print(f"Demo mobile login: phone {demo_login['phone']} · PIN {demo_login['credential']}",
              flush=True)
    if not args.no_open:
        print("Opening the browser… (use --no-open to disable)", flush=True)
    run_server(host=args.host, port=args.port, db_path=args.db, demo=True,
               open_browser=not args.no_open, demo_login=demo_login)
    return 0


def _cmd_loop(args) -> int:
    result = run_business_loop(args.task, db_path=args.db, max_steps=args.steps,
                              verbose=not args.quiet, mode="live" if args.live else "scripted")
    print(json.dumps({
        "status": result.status,
        "steps": result.steps,
        "tool_calls": result.tool_calls,
        "stop_reason": result.stop_reason,
    }, indent=2))
    return 0 if result.status == "complete" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="business", description="Money-ledger prototype")
    parser.add_argument("--db", default=None, help="SQLite path (default data/ledger.sqlite3)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("demo", help="run LedgerBook (Business) with worker + demo controls")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8100)
    p.add_argument("--reset", action="store_true", help="rebuild the synthetic book first")
    p.add_argument("--no-open", action="store_true")
    p.set_defaults(func=_cmd_demo)

    p = sub.add_parser("seed", help="create a synthetic portfolio")
    p.add_argument("--customers", type=int, default=10)
    p.add_argument("--loans", type=int, default=2)
    p.add_argument("--rng-seed", type=int, default=7)
    p.set_defaults(func=_cmd_seed)

    p = sub.add_parser("import-csv", help="load a Kaggle-style CSV into the ledger")
    p.add_argument("path")
    p.add_argument("--limit", type=int, default=200)
    p.set_defaults(func=_cmd_import)

    p = sub.add_parser("import-ghostbook", help="import a GhostBook v2 JSON backup (idempotent)")
    p.add_argument("path")
    p.set_defaults(func=_cmd_import_ghostbook)

    sub.add_parser("mobile-users", help="list LedgerBook (Khata) mobile logins").set_defaults(
        func=_cmd_mobile_users)

    sub.add_parser("status", help="portfolio totals").set_defaults(func=_cmd_status)

    p = sub.add_parser("due", help="unpaid instalments needing attention")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--scope", choices=("all", "overdue", "upcoming"), default="all")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_due)

    p = sub.add_parser("notify", help="queue and deliver reminders to the local inbox")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--scope", choices=("all", "overdue", "upcoming"), default="all")
    p.add_argument("--schedule", action="store_true",
                   help="queue at the configured day-before trigger instead of sending now")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--max-deliveries", type=int, default=100)
    p.set_defaults(func=_cmd_notify)

    p = sub.add_parser("schedule", help="show/configure real-time reminder schedule")
    p.add_argument("--timezone", default=None, help="IANA timezone, e.g. Asia/Kolkata")
    p.add_argument("--lead-days", type=int, default=None,
                   help="days before due date to trigger (default 1)")
    p.add_argument("--send-time", default=None, help="local HH:MM trigger time")
    grp = p.add_mutually_exclusive_group()
    grp.add_argument("--auto", action="store_true", help="enable automatic day-before queueing")
    grp.add_argument("--manual", action="store_true", help="disable automatic queueing")
    p.add_argument("--use-real-date", action="store_true",
                   help="clear demo business-date override and follow the real local date")
    p.set_defaults(func=_cmd_schedule)

    p = sub.add_parser("deliver", help="drain ready deliveries through the worker")
    p.add_argument("--max", type=int, default=100)
    p.set_defaults(func=_cmd_deliver)

    p = sub.add_parser("advance", help="advance the demo business date")
    p.add_argument("days", type=int)
    p.set_defaults(func=_cmd_advance)

    p = sub.add_parser("pay", help="record a payment against a loan")
    p.add_argument("--loan", type=int, required=True)
    p.add_argument("--amount", type=float, required=True)
    p.add_argument("--method", default="upi")
    p.add_argument("--idempotency-key", default=None)
    p.set_defaults(func=_cmd_pay)

    p = sub.add_parser("sql", help="read-only SQL")
    p.add_argument("sql")
    p.set_defaults(func=_cmd_sql)

    p = sub.add_parser("serve", help="run the FastAPI backend")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8100)
    p.add_argument("--demo", action="store_true", help="enable reset/advance demo controls")
    p.set_defaults(func=_cmd_serve)

    p = sub.add_parser("loop", help="run the generic agent loop over the ledger")
    p.add_argument("task")
    p.add_argument("--steps", type=int, default=10)
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--live", action="store_true",
                   help="use the configured local LLM instead of the scripted model")
    p.set_defaults(func=_cmd_loop)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
