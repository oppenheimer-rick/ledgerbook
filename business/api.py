"""FastAPI backend and local control-room server.

    client (control room / CLI / device page)
        -> typed HTTP commands and queries (this file)
        -> deterministic ledger service + notifications
        -> SQLite (transactions, outbox, events)
        -> background worker -> channel adapter -> simulated device inbox

The HTTP layer validates shapes, chooses a trace id and opens a connection in
the request thread.  Business invariants live in ``service`` / ``notify`` /
``proposals``; delivery state transitions live in ``worker``.  The UI never
touches SQLite directly.
"""
from __future__ import annotations

import asyncio
import json
import threading
import uuid
import webbrowser
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (agent_runtime, clock, db, events, importer, inspector, mobile, notify,
               proposals, service, worker)
from .money import from_minor, to_minor

WEB_DIR = Path(__file__).resolve().parent / "web"


class PaymentIn(BaseModel):
    loan_id: int = Field(ge=1)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    method: str = Field(default="upi", min_length=1, max_length=32)


class NotifyIn(BaseModel):
    days_ahead: int = Field(default=7, ge=0, le=90)
    dry_run: bool = False
    scope: Literal["all", "overdue", "upcoming"] = "all"
    channel: Literal["inbox"] = "inbox"
    scheduled: bool = False


class ScheduleIn(BaseModel):
    timezone: str | None = Field(default=None, min_length=1, max_length=80)
    reminder_lead_days: int | None = Field(default=None, ge=0, le=90)
    reminder_send_time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    auto_schedule: bool | None = None


class AdvanceIn(BaseModel):
    days: int = Field(default=1, ge=1, le=30)


class AgentRunIn(BaseModel):
    task: str = Field(min_length=1, max_length=2000)
    mode: Literal["scripted", "live"] = "scripted"


class DevicePaymentIn(BaseModel):
    loan_id: int = Field(ge=1)
    amount_minor: int | None = Field(default=None, gt=0)
    installment_id: int | None = Field(default=None, ge=1)
    method: str = Field(default="demo-upi", min_length=1, max_length=32)


class MobileLoginIn(BaseModel):
    phone: str = Field(min_length=1, max_length=40)
    credential: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=128)
    pin: str | None = Field(default=None, max_length=128)


class MobileSignupIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=1, max_length=40)
    credential: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=128)
    pin: str | None = Field(default=None, max_length=128)


class MobileCredentialIn(BaseModel):
    phone: str | None = Field(default=None, max_length=40)
    user_id: int | None = Field(default=None, ge=1)
    credential: str = Field(min_length=3, max_length=128)


def _bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    token = (request.headers.get("x-mobile-token") or "").strip()
    return token or None


def _trace() -> str:
    return uuid.uuid4().hex[:12]


def _error(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message, **extra})


def _worker_running(app: FastAPI) -> bool:
    thread = getattr(app.state, "worker_thread", None)
    return bool(thread and thread.is_alive())


def _inbox_messages(conn, customer_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT di.id, di.delivery_id, di.notification_id, di.body, di.kind,
               di.created_at, di.read_at, n.installment_id, i.loan_id, i.seq, i.due_date
        FROM device_inbox di
        JOIN notifications n ON n.id = di.notification_id
        JOIN installments i ON i.id = n.installment_id
        WHERE di.customer_id = ?
        ORDER BY di.id DESC
        """, (int(customer_id),)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        balance = service.installment_balance(conn, item["installment_id"])
        if balance:
            item.update({
                "balance_minor": balance["balance_minor"],
                "balance": balance["balance"],
                "currency": balance["currency"],
                "state": balance["state"],
            })
        out.append(item)
    return out


def _device_rows(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT d.id, d.customer_id, d.token, d.label, c.name AS customer, c.phone, c.email"
        " FROM devices d JOIN customers c ON c.id = d.customer_id ORDER BY d.id"
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["inbox"] = _inbox_messages(conn, item["customer_id"])
        out.append(item)
    return out


def _device_by_token(conn, token: str):
    return conn.execute(
        "SELECT d.id, d.customer_id, d.token, d.label, c.name AS customer, c.phone, c.email"
        " FROM devices d JOIN customers c ON c.id = d.customer_id WHERE d.token = ?",
        (token,),
    ).fetchone()


def _payment_response(conn, payload: PaymentIn, idempotency_key: str | None,
                      trace_id: str, source: str = "api") -> dict:
    events.emit(conn, "api", "payment.requested",
                f"Payment request: loan #{payload.loan_id} for {payload.amount}",
                trace_id=trace_id, entity_type="loan", entity_id=payload.loan_id,
                data={"loan_id": payload.loan_id, "amount": str(payload.amount),
                      "source": source}, commit=True)
    result = service.record_payment(
        conn, payload.loan_id, payload.amount, payload.method,
        idempotency_key=idempotency_key, source=source, trace_id=trace_id,
    )
    if "error" in result:
        events.emit(conn, "api", "payment.rejected", str(result["error"]),
                    trace_id=trace_id, entity_type="loan", entity_id=payload.loan_id,
                    data={"error": result["error"]}, commit=True)
    return result


def create_app(db_path: str | None = None, demo: bool = False,
               start_worker: bool = True,
               demo_login: dict | None = None) -> FastAPI:

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.connect(db_path).close()  # runs migrations before the worker starts
        stop_event = threading.Event()
        if start_worker:
            thread = threading.Thread(
                target=worker.worker_loop, args=(db_path, stop_event),
                kwargs={"interval": 0.25}, daemon=True, name="ledger-outbox-worker",
            )
            app.state.worker_thread = thread
            app.state.worker_stop = stop_event
            thread.start()
        try:
            yield
        finally:
            stop_event.set()
            thread = getattr(app.state, "worker_thread", None)
            if thread:
                thread.join(timeout=2.0)

    app = FastAPI(
        title="LedgerBook (Business)",
        version="0.2.0",
        description="Money-ledger, reminder outbox and agent proposals on one local SQLite book.",
        lifespan=lifespan,
    )
    app.state.db_path = db_path
    app.state.demo = demo
    app.state.demo_login = demo_login

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    # ── pages ──────────────────────────────────────────────────────────────
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/mobile", include_in_schema=False)
    @app.get("/app", include_in_schema=False)
    async def mobile_app():
        """LedgerBook (Khata) — the phone-first customer app and its login."""
        return FileResponse(WEB_DIR / "ghostbook.html")

    @app.get("/device/{token}", include_in_schema=False)
    async def device_page(token: str):
        return FileResponse(WEB_DIR / "device.html")

    # ── health / portfolio ─────────────────────────────────────────────────
    @app.get("/health")
    async def health():
        conn = db.connect(db_path)
        try:
            version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations"
            ).fetchone()["v"]
        finally:
            conn.close()
        return {"status": "ok", "db": str(db_path or db.DEFAULT_DB),
                "schema_version": version, "demo": demo,
                "worker_running": _worker_running(app)}

    @app.get("/api/config")
    async def config():
        conn = db.connect(db_path)
        try:
            schedule = clock.schedule_view(conn)
            phone_import = importer.freshness(conn)
        finally:
            conn.close()
        return {"demo_enabled": demo, "currency": "INR", "worker_running": _worker_running(app),
                "schema_version": db.SCHEMA_VERSION,
                "channel": "local_inbox", "agent_default_mode": "scripted",
                "whatsapp_handoff": True, "mobile_app": "/mobile",
                "db_backend": db.db_backend(),
                "mobile_login": True, "mobile_signup": "/api/mobile/signup",
                "ghostbook_import": "/api/import/ghostbook",
                "demo_login": getattr(app.state, "demo_login", None),
                "timezone": schedule["timezone"],
                "auto_schedule": schedule["auto_schedule"],
                "reminder_lead_days": schedule["reminder_lead_days"],
                "reminder_send_time": schedule["reminder_send_time"],
                "last_phone_import": phone_import}

    @app.get("/api/schedule")
    def get_schedule():
        conn = db.connect(db_path)
        try:
            view = clock.schedule_view(conn)
            view["auto_scan_interval_seconds"] = worker.AUTO_SCAN_INTERVAL_SECONDS
            return view
        finally:
            conn.close()

    @app.post("/api/schedule")
    def set_schedule(payload: ScheduleIn):
        conn = db.connect(db_path)
        try:
            try:
                view = clock.configure_schedule(
                    conn,
                    timezone_name_value=payload.timezone,
                    lead_days=payload.reminder_lead_days,
                    send_time=payload.reminder_send_time,
                    auto_schedule=payload.auto_schedule,
                )
            except ValueError as exc:
                conn.rollback()
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            events.emit(
                conn, "api", "schedule.updated",
                "Reminder schedule updated: "
                f"auto={'on' if view['auto_schedule'] else 'manual'} · "
                f"{view['reminder_lead_days']}d before at {view['reminder_send_time']} "
                f"({view['timezone']})",
                data={"auto_schedule": view["auto_schedule"],
                      "reminder_lead_days": view["reminder_lead_days"],
                      "reminder_send_time": view["reminder_send_time"],
                      "timezone": view["timezone"]},
            )
            conn.commit()
            return view
        finally:
            conn.close()

    @app.get("/api/portfolio")
    def portfolio(days_ahead: int = Query(default=7, ge=0, le=90)):
        conn = db.connect(db_path)
        try:
            summary = service.portfolio_summary(conn, days_ahead=days_ahead)
            summary["latest_scan"] = notify.latest_scan(conn)
            summary["worker_running"] = _worker_running(app)
            summary["schedule"] = clock.schedule_view(conn)
            summary["last_updated_at"] = summary["schedule"].get("updated_at")
            summary["last_phone_import"] = importer.freshness(conn)
            summary["phone_import"] = summary["last_phone_import"]
            return summary
        finally:
            conn.close()

    @app.get("/summary")
    def legacy_summary():
        conn = db.connect(db_path)
        try:
            return service.portfolio_summary(conn)
        finally:
            conn.close()

    @app.get("/api/collections")
    def collections(days_ahead: int = Query(default=7, ge=0, le=90),
                    scope: Literal["all", "overdue", "upcoming"] = "all"):
        conn = db.connect(db_path)
        try:
            rows = service.due_list(conn, days_ahead=days_ahead, scope=scope)
            return {"count": len(rows), "rows": rows,
                    "as_of": clock.today(conn).isoformat()}
        finally:
            conn.close()

    @app.get("/due")
    def legacy_due(days_ahead: int = 7):
        conn = db.connect(db_path)
        try:
            rows = service.due_list(conn, days_ahead=days_ahead)
            return {"count": len(rows), "rows": rows}
        finally:
            conn.close()

    @app.get("/api/customers")
    def customers():
        conn = db.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT c.id, c.name, c.email, c.phone, c.party_type, c.source,"
                " c.source_id, c.phone_normalized, COUNT(DISTINCT l.id) AS loans"
                " FROM customers c LEFT JOIN loans l ON l.customer_id = c.id"
                " GROUP BY c.id ORDER BY c.name"
            ).fetchall()
            return {"rows": [dict(r) for r in rows]}
        finally:
            conn.close()

    @app.get("/api/customers/{customer_id}")
    @app.get("/customers/{customer_id}")
    def customer_detail(customer_id: int):
        conn = db.connect(db_path)
        try:
            book = service.customer_ledger(conn, customer_id)
            if "error" in book:
                raise HTTPException(status_code=404, detail=book["error"])
            return book
        finally:
            conn.close()

    # ── payments ───────────────────────────────────────────────────────────
    @app.post("/api/payments")
    @app.post("/payments")
    def post_payment(payload: PaymentIn,
                     idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        trace_id = _trace()
        conn = db.connect(db_path)
        try:
            result = _payment_response(conn, payload, idempotency_key, trace_id)
        finally:
            conn.close()
        if "error" in result:
            return _error(400, result["error"], trace_id=trace_id)
        result["trace_id"] = trace_id
        return result

    # ── reminders / deliveries ─────────────────────────────────────────────
    @app.get("/api/collections/preview")
    def preview_get(days_ahead: int = 7, scope: Literal["all", "overdue", "upcoming"] = "all",
                    scheduled: bool = False):
        conn = db.connect(db_path)
        try:
            return notify.preview_reminders(conn, days_ahead=days_ahead, scope=scope,
                                            scheduled=scheduled)
        finally:
            conn.close()

    @app.post("/api/reminders/preview")
    def reminders_preview(payload: NotifyIn):
        conn = db.connect(db_path)
        try:
            return notify.preview_reminders(conn, days_ahead=payload.days_ahead,
                                            scope=payload.scope, channel=payload.channel,
                                            scheduled=payload.scheduled)
        finally:
            conn.close()

    @app.post("/api/reminders/run")
    @app.post("/notifications/run")
    def reminders_run(payload: NotifyIn):
        trace_id = _trace()
        conn = db.connect(db_path)
        try:
            events.emit(conn, "api", "reminder.requested",
                        f"Reminder scan requested ({payload.scope}, {payload.days_ahead}d)"
                        + (" — preview" if payload.dry_run else ""),
                        trace_id=trace_id, data={"scope": payload.scope,
                                                 "days_ahead": payload.days_ahead,
                                                 "dry_run": payload.dry_run}, commit=True)
            result = notify.run_due_scan(
                conn, days_ahead=payload.days_ahead, scope=payload.scope,
                channel=payload.channel, dry_run=payload.dry_run, created_by="operator",
                trace_id=trace_id, scheduled=payload.scheduled,
            )
        finally:
            conn.close()
        result["trace_id"] = trace_id
        return result

    @app.get("/api/notifications")
    @app.get("/notifications")
    def notifications(limit: int = Query(default=30, ge=1, le=200)):
        conn = db.connect(db_path)
        try:
            return {"rows": notify.recent_notifications(conn, limit=limit),
                    "whatsapp_handoff": True}
        finally:
            conn.close()

    @app.get("/api/deliveries")
    def deliveries(limit: int = Query(default=50, ge=1, le=200)):
        conn = db.connect(db_path)
        try:
            return {"rows": notify.list_deliveries(conn, limit=limit)}
        finally:
            conn.close()

    @app.post("/api/deliveries/drain")
    def deliveries_drain(max_jobs: int = Query(default=100, ge=1, le=1000)):
        """Explicit wake-up useful in tests/CLI; the background thread does this normally."""
        outcomes = worker.drain_worker(db_path, max_jobs=max_jobs)
        conn = db.connect(db_path)
        try:
            events.emit(conn, "api", "worker.drain",
                        f"Worker drained {len(outcomes)} delivery attempt(s)",
                        data={"outcomes": len(outcomes)}, commit=True)
        finally:
            conn.close()
        return {"processed": len(outcomes), "outcomes": outcomes}

    # ── devices / public device page API ───────────────────────────────────
    @app.get("/api/devices")
    def devices():
        conn = db.connect(db_path)
        try:
            return {"rows": _device_rows(conn), "channel": "local_inbox",
                    "notice": "Simulated end devices — no SMS or external carrier is connected."}
        finally:
            conn.close()

    @app.get("/api/device/{token}/inbox")
    def device_inbox(token: str):
        conn = db.connect(db_path)
        try:
            device = _device_by_token(conn, token)
            if not device:
                raise HTTPException(status_code=404, detail="unknown device token")
            customer = {"id": device["customer_id"], "name": device["customer"],
                        "phone": device["phone"]}
            return {"customer": customer, "device": {"label": device["label"]},
                    "messages": _inbox_messages(conn, device["customer_id"]),
                    "as_of": clock.today(conn).isoformat()}
        finally:
            conn.close()

    @app.post("/api/device/{token}/payments")
    def device_payment(token: str, payload: DevicePaymentIn,
                       idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        trace_id = _trace()
        conn = db.connect(db_path)
        try:
            device = _device_by_token(conn, token)
            if not device:
                raise HTTPException(status_code=404, detail="unknown device token")
            loan = conn.execute("SELECT id, customer_id FROM loans WHERE id = ?",
                                (payload.loan_id,)).fetchone()
            if not loan or int(loan["customer_id"]) != int(device["customer_id"]):
                raise HTTPException(status_code=404, detail="loan not found for this device")
            amount_minor = payload.amount_minor
            if amount_minor is None:
                if not payload.installment_id:
                    raise HTTPException(status_code=422, detail="amount_minor or installment_id is required")
                inst = service.installment_balance(conn, payload.installment_id)
                if not inst or inst["loan_id"] != payload.loan_id or inst["customer_id"] != device["customer_id"]:
                    raise HTTPException(status_code=404, detail="instalment not found for this device")
                amount_minor = inst["balance_minor"]
            if amount_minor <= 0:
                raise HTTPException(status_code=409, detail="instalment is already settled")
            conn.execute("BEGIN IMMEDIATE")
            result = service._record_payment_in_txn(
                conn, payload.loan_id, int(amount_minor), payload.method, idempotency_key,
                f"device:{device['id']}", "Payment from simulated device", trace_id,
            )
            if "error" in result:
                conn.rollback()
                return _error(400, result["error"], trace_id=trace_id)
            conn.commit()
        finally:
            conn.close()
        conn = db.connect(db_path)
        try:
            events.emit(conn, "api", "device.payment",
                        f"Simulated device payment on loan #{payload.loan_id}",
                        trace_id=trace_id, entity_type="loan", entity_id=payload.loan_id,
                        data={"device_id": device["id"], "payment_id": result["payment_id"]},
                        commit=True)
        finally:
            conn.close()
        result["trace_id"] = trace_id
        return result

    # ── GhostBook backup import ────────────────────────────────────────────
    @app.post("/api/import/ghostbook")
    async def import_ghostbook_backup(request: Request,
                                      filename: str | None = Query(default=None, max_length=240)):
        """Validate, snapshot and idempotently import a GhostBook v2 backup."""
        trace_id = _trace()
        raw_bytes = await request.body()
        if not raw_bytes:
            return _error(400, "empty request body: send the GhostBook backup JSON",
                          trace_id=trace_id)
        try:
            raw_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            return _error(400, "backup is not UTF-8 JSON", trace_id=trace_id)
        try:
            payload = json.loads(raw_text)
        except ValueError:
            return _error(400, "backup is not valid JSON", trace_id=trace_id)
        conn = db.connect(db_path)
        try:
            try:
                result = importer.import_ghostbook(
                    conn, payload, filename=filename, raw_text=raw_text,
                    trace_id=trace_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            conn.close()
        result["trace_id"] = trace_id
        return result

    @app.get("/api/import/ghostbook")
    def ghostbook_import_status():
        conn = db.connect(db_path)
        try:
            info = importer.freshness(conn)
            return {"freshness": info, "last_import": info,
                    "last_phone_import": info,
                    "last_import_meta": importer.last_import(conn)}
        finally:
            conn.close()

    # ── LedgerBook (Khata) mobile auth + dashboard ─────────────────────────
    @app.post("/api/mobile/signup")
    @app.post("/api/auth/signup")
    def mobile_signup(payload: MobileSignupIn):
        credential = (payload.credential or payload.password or payload.pin or "").strip()
        if not credential:
            return _error(400, "a PIN / password of at least 4 characters is required")
        conn = db.connect(db_path)
        try:
            try:
                session = mobile.signup(
                    conn, name=payload.name, phone=payload.phone, credential=credential,
                )
            except mobile.AccountExistsError as exc:
                return _error(409, str(exc), hint="Use the Sign in form with your existing PIN.")
            except ValueError as exc:
                return _error(400, str(exc))
            events.emit(
                conn, "api", "mobile.signup",
                f"LedgerBook (Khata) account created for {session['user']['phone_normalized']}",
                entity_type="customer", entity_id=session["user"]["customer_id"],
                data={"user_id": session["user"]["id"],
                      "activated_existing": session.get("activated_existing", False)},
                commit=True,
            )
        finally:
            conn.close()
        return session

    @app.post("/api/mobile/login")
    @app.post("/api/auth/login")
    def mobile_login(payload: MobileLoginIn):
        credential = (payload.credential or payload.password or payload.pin or "").strip()
        if not credential:
            return _error(400, "credential is required",
                          hint="Use your phone number and the last 4 digits (or your set PIN).")
        conn = db.connect(db_path)
        try:
            session = mobile.login(conn, payload.phone, credential)
        finally:
            conn.close()
        if not session:
            return _error(401, "phone or credential did not match")
        return session

    @app.get("/api/mobile/me")
    def mobile_me(request: Request):
        conn = db.connect(db_path)
        try:
            session = mobile.resolve_session(conn, _bearer_token(request))
            if not session:
                raise HTTPException(status_code=401, detail="not signed in")
            return {"ok": True, **session}
        finally:
            conn.close()

    @app.get("/api/mobile/dashboard")
    def mobile_dashboard(request: Request,
                         days_ahead: int = Query(default=7, ge=0, le=90)):
        conn = db.connect(db_path)
        try:
            session = mobile.resolve_session(conn, _bearer_token(request))
            if not session:
                raise HTTPException(status_code=401, detail="not signed in")
            data = mobile.dashboard(conn, int(session["user"]["customer_id"]),
                                    days_ahead=days_ahead)
            if data is None:
                raise HTTPException(status_code=404, detail="customer record not found")
            return data
        finally:
            conn.close()

    @app.post("/api/mobile/logout")
    def mobile_logout(request: Request):
        token = _bearer_token(request)
        conn = db.connect(db_path)
        try:
            removed = mobile.logout(conn, token)
            return {"ok": True, "logged_out": bool(removed)}
        finally:
            conn.close()

    @app.get("/api/mobile/users")
    def mobile_users():
        conn = db.connect(db_path)
        try:
            rows = []
            for row in mobile.list_users(conn):
                # Never disclose the default credential over HTTP.
                item = {k: v for k, v in row.items() if k != "default_credential_last4"}
                rows.append(item)
            return {"rows": rows,
                    "login": {"endpoint": "/api/mobile/login",
                              "signup_endpoint": "/api/mobile/signup",
                              "credential_hint": "Configured PIN, or last 4 digits of the phone until set."}}
        finally:
            conn.close()

    @app.post("/api/mobile/credential")
    def mobile_set_credential(payload: MobileCredentialIn):
        conn = db.connect(db_path)
        try:
            try:
                result = mobile.set_credential(
                    conn, phone=payload.phone, user_id=payload.user_id,
                    credential=payload.credential,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            events.emit(conn, "api", "mobile.credential_set",
                        f"Mobile credential updated for customer #{result['customer_id']}",
                        data={"user_id": result["user_id"]}, commit=True)
            return result
        finally:
            conn.close()

    # ── schema / table explorer ────────────────────────────────────────────
    @app.get("/api/inspector/schema")
    def inspector_schema():
        conn = db.connect(db_path)
        try:
            return inspector.schema(conn)
        finally:
            conn.close()

    @app.get("/api/inspector/tables/{table}")
    def inspector_table(table: str, limit: int = Query(default=100, ge=1, le=250),
                        offset: int = Query(default=0, ge=0)):
        conn = db.connect(db_path)
        try:
            return inspector.table_rows(conn, table, limit=limit, offset=offset)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            conn.close()

    # ── agent runs / proposals ─────────────────────────────────────────────
    @app.post("/api/agent/runs", status_code=202)
    def agent_run_create(payload: AgentRunIn):
        try:
            run = agent_runtime.create_agent_run(db_path, payload.task, payload.mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        thread = threading.Thread(
            target=agent_runtime.run_agent_execute,
            args=(run["id"], db_path, payload.mode),
            daemon=True, name=f"agent-run-{run['id']}",
        )
        thread.start()
        return run

    @app.get("/api/agent/runs")
    def agent_runs(limit: int = Query(default=20, ge=1, le=100)):
        conn = db.connect(db_path)
        try:
            return {"rows": agent_runtime.list_agent_runs(conn, limit=limit)}
        finally:
            conn.close()

    @app.get("/api/agent/runs/{run_id}")
    def agent_run_detail(run_id: int):
        conn = db.connect(db_path)
        try:
            run = agent_runtime.get_agent_run(conn, run_id)
            if not run:
                raise HTTPException(status_code=404, detail="run not found")
            return run
        finally:
            conn.close()

    @app.get("/api/proposals")
    def proposals_list(limit: int = Query(default=50, ge=1, le=200)):
        conn = db.connect(db_path)
        try:
            return {"rows": proposals.list_proposals(conn, limit=limit)}
        finally:
            conn.close()

    @app.post("/api/proposals/{proposal_id}/approve")
    def proposal_approve(proposal_id: int):
        trace_id = _trace()
        conn = db.connect(db_path)
        try:
            result = proposals.approve_proposal(conn, proposal_id, trace_id=trace_id)
            if "error" not in result:
                events.emit(conn, "api", "proposal.approved",
                            f"Operator approved proposal #{proposal_id}",
                            trace_id=trace_id, entity_type="proposal", entity_id=proposal_id,
                            data={"proposal_id": proposal_id}, commit=True)
        finally:
            conn.close()
        if result.get("not_found"):
            return _error(404, result["error"])
        if result.get("conflict"):
            return _error(409, result["error"], state=result.get("state"))
        if result.get("error"):
            return _error(400, result["error"])
        result["trace_id"] = trace_id
        return result

    @app.post("/api/proposals/{proposal_id}/reject")
    def proposal_reject(proposal_id: int):
        trace_id = _trace()
        conn = db.connect(db_path)
        try:
            result = proposals.reject_proposal(conn, proposal_id, trace_id=trace_id)
            if "error" not in result:
                events.emit(conn, "api", "proposal.rejected",
                            f"Operator rejected proposal #{proposal_id}",
                            trace_id=trace_id, entity_type="proposal", entity_id=proposal_id,
                            data={"proposal_id": proposal_id}, commit=True)
        finally:
            conn.close()
        if result.get("not_found"):
            return _error(404, result["error"])
        if result.get("conflict"):
            return _error(409, result["error"], state=result.get("state"))
        return result

    # ── local event feed ───────────────────────────────────────────────────
    @app.get("/api/events")
    def event_feed(after_id: int = 0, limit: int = Query(default=80, ge=1, le=300)):
        conn = db.connect(db_path)
        try:
            rows = events.recent(conn, limit=limit, after_id=after_id)
            return {"events": rows, "last_id": events.last_id(conn)}
        finally:
            conn.close()

    @app.get("/api/events/stream")
    async def event_stream(request: Request,
                           after_id: int | None = Query(default=None, ge=0)):
        last = after_id if after_id is not None else int(request.headers.get("Last-Event-ID") or 0)
        if last == 0:
            conn = db.connect(db_path)
            try:
                last = events.last_id(conn)
            finally:
                conn.close()

        async def generate():
            nonlocal last
            yield "retry: 2000\n\n"
            idle = 0
            while not await request.is_disconnected():
                conn = db.connect(db_path)
                try:
                    rows = events.after(conn, last, limit=100)
                finally:
                    conn.close()
                for row in rows:
                    last = int(row["id"])
                    payload = json.dumps(row, ensure_ascii=False, default=str)
                    yield f"id: {row['id']}\nevent: domain\ndata: {payload}\n\n"
                if rows:
                    idle = 0
                else:
                    idle += 1
                    if idle >= 20:
                        yield ": keep-alive\n\n"
                        idle = 0
                await asyncio.sleep(0.35)

        return StreamingResponse(generate(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # ── demo controls (local demo server only) ─────────────────────────────
    @app.post("/api/demo/reset")
    def demo_reset():
        if not demo:
            raise HTTPException(status_code=403, detail="demo controls are disabled")
        conn = db.reset(db_path)
        try:
            stats = db.seed(conn)
        finally:
            conn.close()
        conn = db.connect(db_path)
        try:
            events.emit(conn, "api", "demo.reset",
                        "Demo book reset from deterministic synthetic seed",
                        data={"stats": stats}, commit=True)
        finally:
            conn.close()
        return {"reset": True, "stats": stats}

    @app.post("/api/demo/advance")
    def demo_advance(payload: AdvanceIn):
        if not demo:
            raise HTTPException(status_code=403, detail="demo controls are disabled")
        conn = db.connect(db_path)
        try:
            new_date = clock.advance_days(conn, payload.days)
            clock.touch_data(conn, "demo.advance")
            events.emit(conn, "api", "demo.advance",
                        f"Business date advanced by {payload.days} day(s) to {new_date}",
                        data={"days": payload.days, "business_date": new_date}, commit=True)
            conn.commit()
        finally:
            conn.close()
        return {"business_date": new_date, "days": payload.days}

    return app


def run_server(host: str = "127.0.0.1", port: int = 8100, db_path: str | None = None,
               demo: bool = False, open_browser: bool = False,
               demo_login: dict | None = None) -> None:
    import uvicorn

    app = create_app(db_path, demo=demo, start_worker=True, demo_login=demo_login)
    if open_browser:
        url = f"http://{host}:{port}/"
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=host, port=port, log_level="info")
