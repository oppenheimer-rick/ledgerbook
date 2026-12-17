"""Offline tests for the money-ledger / outbox / proposal pipeline.

Every test uses a temporary SQLite file.  No HTTP leaves the process, no model
server is called, and the scripted model drives the real GenericAgentLoop.
"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from business import (agent_runtime, channels, cli, clock, db, events, importer,
                      inspector, mobile, money, notify, ops, proposals, service,
                      tools, worker)
from business.agent import build_loop

TODAY = date(2026, 12, 16)


def make_loan(conn, due_specs, name="Asha R.", email="asha@example.com",
              phone="555-0101", principal_minor=120000):
    """Insert a controlled customer/loan and return ids. due_specs: [(date|iso, minor)]."""
    cur = conn.execute(
        "INSERT INTO customers (name, email, phone) VALUES (?, ?, ?)",
        (name, email, phone),
    )
    customer_id = int(cur.lastrowid)
    cur = conn.execute(
        "INSERT INTO loans (customer_id, product, principal_minor, annual_rate_bps,"
        " term_months, start_date) VALUES (?, 'personal', ?, 1200, ?, '2026-01-01')",
        (customer_id, int(principal_minor), max(1, len(due_specs))),
    )
    loan_id = int(cur.lastrowid)
    installment_ids = []
    for seq, (due, amount_minor) in enumerate(due_specs, start=1):
        due_iso = due.isoformat() if isinstance(due, date) else str(due)
        cur = conn.execute(
            "INSERT INTO installments (loan_id, seq, due_date, amount_minor)"
            " VALUES (?, ?, ?, ?)", (loan_id, seq, due_iso, int(amount_minor)),
        )
        installment_ids.append(int(cur.lastrowid))
    conn.commit()
    return customer_id, loan_id, installment_ids


class TempBook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "ledger.sqlite3"
        self.conn = db.connect(self.db_path)
        clock.set_business_date(self.conn, TODAY)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()


# ── exact money helpers ────────────────────────────────────────────────────
class MoneyTests(unittest.TestCase):
    def test_minor_units_are_exact_integers(self):
        self.assertEqual(money.to_minor("1234.56"), 123456)
        self.assertEqual(money.to_minor(Decimal("0.10") + Decimal("0.20")), 30)
        self.assertEqual(money.to_minor(10), 1000)
        self.assertEqual(money.to_minor("12.345"), 1235)  # HALF_UP at the boundary
        self.assertEqual(money.major(1050), Decimal("10.50"))
        self.assertEqual(money.format_minor(1050, "INR"), "₹10.50")

    def test_invalid_amounts_are_rejected(self):
        for bad in ("abc", "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                money.to_minor(bad)

    def test_emi_and_rate_helpers(self):
        self.assertEqual(money.emi_minor(120000, 0, 12), 10000)
        self.assertGreater(money.emi_minor(10000000, 12.0, 12), 0)
        self.assertEqual(money.pct_to_bps(12.345), 1235)
        self.assertEqual(money.bps_to_pct(1235), 12.35)
        with self.assertRaises(ValueError):
            money.emi_minor(10000, 10, 0)


# ── schema / seed / rules ───────────────────────────────────────────────────
class LedgerRulesTests(TempBook):
    def test_seed_populates_normalized_tables_and_no_status_column(self):
        stats = db.seed(self.conn, customers=5, loans_per_customer=2, rng_seed=11,
                        today=TODAY)
        counts = db.counts(self.conn)
        self.assertEqual(counts["customers"], 5)
        self.assertEqual(counts["loans"], 10)
        self.assertEqual(counts["devices"], 5)
        self.assertEqual(counts["installments"], stats["installments"])
        self.assertGreater(stats["paid"], 0)
        self.assertGreater(stats["partial"], 0)
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(installments)")}
        self.assertNotIn("status", columns)
        self.assertIn("amount_minor", columns)
        # Seeded contacts are visibly fictional.
        contacts = self.conn.execute("SELECT email, phone FROM customers").fetchall()
        self.assertTrue(all(c["email"].endswith("@example.com") for c in contacts))
        self.assertTrue(all(c["phone"].startswith("555-01") for c in contacts))

    def test_classify_grace_boundary_and_scopes(self):
        self.assertEqual(service.classify(0, TODAY, TODAY), "paid")
        self.assertEqual(service.classify(100, TODAY, TODAY, horizon_days=7), "due")
        self.assertEqual(service.classify(100, TODAY - timedelta(days=3), TODAY), "grace")
        self.assertEqual(service.classify(100, TODAY - timedelta(days=4), TODAY), "overdue")
        self.assertEqual(service.classify(100, TODAY + timedelta(days=2), TODAY,
                                          horizon_days=1), "upcoming")
        self.assertEqual(service.classify(100, TODAY + timedelta(days=2), TODAY,
                                          horizon_days=7), "due")

        _, _, ids = make_loan(self.conn, [
            (TODAY - timedelta(days=5), 10000),  # overdue
            (TODAY - timedelta(days=1), 20000),  # grace
            (TODAY + timedelta(days=2), 30000),  # due
            (TODAY + timedelta(days=20), 40000),  # upcoming (outside horizon)
        ])
        rows = service.due_list(self.conn, days_ahead=7, scope="all")
        self.assertEqual([r["installment_id"] for r in rows], ids[:3])
        self.assertEqual([r["state"] for r in rows], ["overdue", "grace", "due"])
        self.assertEqual([r["amount_minor"] for r in rows], [10000, 20000, 30000])
        self.assertEqual([r["days_overdue"] for r in rows[:2]], [5, 1])
        self.assertEqual([r["days_until_due"] for r in rows[2:]], [2])

        overdue = service.due_list(self.conn, days_ahead=7, scope="overdue")
        upcoming = service.due_list(self.conn, days_ahead=7, scope="upcoming")
        self.assertEqual([r["installment_id"] for r in overdue], [ids[0]])
        self.assertEqual([r["installment_id"] for r in upcoming], ids[1:3])
        self.assertEqual(len(service.due_list(self.conn, days_ahead=0, scope="all")), 2)
        with self.assertRaises(ValueError):
            service.due_list(self.conn, scope="bogus")

    def test_payment_partial_fifo_and_overpayment_credit(self):
        customer_id, loan_id, ids = make_loan(self.conn, [
            (TODAY - timedelta(days=40), 10000),
            (TODAY - timedelta(days=10), 10000),
        ])
        first = service.record_payment_minor(self.conn, loan_id, 12500,
                                             idempotency_key="pay-1")
        self.assertEqual(first["received_minor"], 12500)
        self.assertEqual(first["applied_minor"], 12500)
        self.assertEqual(first["unapplied_minor"], 0)
        self.assertEqual(len(first["applied"]), 2)
        self.assertTrue(first["applied"][0]["settled"])
        self.assertFalse(first["applied"][1]["settled"])
        self.assertEqual(first["applied"][1]["balance_after_minor"], 7500)

        b1 = service.installment_balance(self.conn, ids[0])
        b2 = service.installment_balance(self.conn, ids[1])
        self.assertEqual((b1["balance_minor"], b1["state"]), (0, "paid"))
        self.assertEqual((b2["balance_minor"], b2["state"]), (7500, "overdue"))

        # Second payment settles the rest and leaves an unapplied overpayment.
        second = service.record_payment(self.conn, loan_id, "125.00", method="neft")
        self.assertEqual(second["applied_minor"], 7500)
        self.assertEqual(second["unapplied_minor"], 5000)
        self.assertEqual(second["applied"][0]["settled"], True)
        self.assertEqual(service.installment_balance(self.conn, ids[1])["balance_minor"], 0)

        ledger = service.customer_ledger(self.conn, customer_id)
        loan = ledger["loans"][0]
        self.assertEqual(loan["outstanding_minor"], 0)
        self.assertEqual(loan["paid_to_date_minor"], 20000)
        self.assertEqual(ledger["total_outstanding_minor"], 0)

        summary = service.portfolio_summary(self.conn)
        self.assertEqual(summary["billed_minor"], 20000)
        self.assertEqual(summary["collected_minor"], 20000)
        self.assertEqual(summary["outstanding_minor"], 0)
        self.assertEqual(summary["overdue_minor"], 0)

    def test_payment_idempotency_key_never_double_allocates(self):
        _, loan_id, ids = make_loan(self.conn, [(TODAY, 10000), (TODAY + timedelta(days=30), 10000)])
        first = service.record_payment_minor(self.conn, loan_id, 4000, idempotency_key="dup-key")
        replay = service.record_payment_minor(self.conn, loan_id, 4000, idempotency_key="dup-key")
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["payment_id"], first["payment_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"], 1)
        self.assertEqual(
            self.conn.execute("SELECT SUM(amount_minor) AS n FROM payment_allocations").fetchone()["n"],
            4000,
        )
        self.assertEqual(service.installment_balance(self.conn, ids[0])["balance_minor"], 6000)
        other = service.record_payment_minor(self.conn, loan_id, 1000, idempotency_key="other")
        self.assertNotEqual(other["payment_id"], first["payment_id"])

    def test_bad_payments_are_rejected(self):
        _, loan_id, _ = make_loan(self.conn, [(TODAY, 10000)])
        self.assertIn("error", service.record_payment(self.conn, loan_id, -5))
        self.assertIn("error", service.record_payment(self.conn, loan_id, 0))
        self.assertIn("error", service.record_payment(self.conn, 99999, 10))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"], 0)

    def test_sql_guard_is_read_only_and_restores_connection(self):
        make_loan(self.conn, [(TODAY, 10000)])
        with self.assertRaises(ValueError):
            service.query(self.conn, "DELETE FROM customers")
        with self.assertRaises(ValueError):
            service.query(self.conn, "SELECT 1; DROP TABLE customers")
        with self.assertRaises(ValueError):
            service.query(self.conn, "PRAGMA table_info(customers)")
        rows = service.query(self.conn, "SELECT COUNT(*) AS n FROM customers")
        self.assertEqual(rows[0]["n"], 1)
        # The guard turns query_only back off, so normal commands still work.
        result = service.record_payment_minor(self.conn, 1, 1000)
        self.assertIn("payment_id", result)


# ── notifications, outbox and worker ────────────────────────────────────────
class FailingAdapter:
    name = "failing"

    def __init__(self, raise_error=False):
        self.raise_error = raise_error

    def send(self, delivery, notification, customer):
        if self.raise_error:
            raise RuntimeError("adapter exploded")
        return channels.Receipt(ok=False, detail="simulated adapter outage")


class WhatsAppHandoffTests(unittest.TestCase):
    def test_whatsapp_click_to_chat_direct_and_contact_chooser_fallback(self):
        direct = channels.whatsapp_url("98765 43210", "Pay ₹100 now")
        self.assertEqual(direct, "https://wa.me/919876543210?text=Pay%20%E2%82%B9100%20now")
        self.assertEqual(
            channels.whatsapp_url("+91 98765 43210", "Hi"),
            "https://wa.me/919876543210?text=Hi",
        )
        # Fictional demo numbers do not pretend to be a real WhatsApp chat:
        # wa.me opens the contact chooser after redirect with prefilled text.
        fallback = channels.whatsapp_url("555-0101", "Reminder for demo")
        self.assertEqual(fallback, "https://wa.me/?text=Reminder%20for%20demo")
        self.assertNotIn("5550101", fallback)


class NotificationWorkerTests(TempBook):
    def setUp(self):
        super().setUp()
        self.customer_id, self.loan_id, self.ids = make_loan(
            self.conn, [(TODAY + timedelta(days=5), 15000)],
            name="Meera S.", email="meera@example.com", phone="555-0102",
        )

    def test_preview_writes_nothing_and_dry_run_does_not_queue(self):
        preview = notify.preview_reminders(self.conn, days_ahead=7, scope="upcoming")
        self.assertEqual(preview["candidates"], 1)
        self.assertEqual(preview["new_count"], 1)
        self.assertEqual(preview["items"][0]["kind"], "due_reminder")
        self.assertIn("₹150.00", preview["items"][0]["body"])
        dry = notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming", dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["created"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"], 0)

    def test_scan_queues_notification_and_delivery_atomically_and_dedupes_per_day(self):
        first = notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming",
                                    created_by="test")
        self.assertEqual(first["candidates"], 1)
        self.assertEqual(first["created"], 1)
        self.assertEqual(first["skipped_duplicate"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"], 1)
        row = self.conn.execute("SELECT state FROM notifications").fetchone()
        self.assertEqual(row["state"], "queued")

        second = notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming",
                                     created_by="test")
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["skipped_duplicate"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 1)
        self.assertFalse(notify.preview_reminders(self.conn, days_ahead=7, scope="upcoming")["items"][0]
                         ["already_reminded"] is False)

        # A later business date may remind again for the same instalment.
        clock.advance_days(self.conn, 1)
        self.conn.commit()
        third = notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming",
                                    created_by="test")
        self.assertEqual(third["created"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 2)

    def test_reminder_message_uses_outstanding_balance_after_partial_payment(self):
        service.record_payment_minor(self.conn, self.loan_id, 5000)
        preview = notify.preview_reminders(self.conn, days_ahead=7, scope="upcoming")
        body = preview["items"][0]["body"]
        self.assertIn("₹100.00", body)
        self.assertNotIn("₹150.00", body)

    def test_worker_delivers_to_local_inbox_idempotently(self):
        notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming", created_by="test")
        outcomes = worker.drain_worker(self.db_path)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["status"], "delivered")

        delivery = self.conn.execute("SELECT * FROM deliveries").fetchone()
        notification = self.conn.execute("SELECT * FROM notifications").fetchone()
        self.assertEqual(delivery["state"], "delivered")
        self.assertEqual(notification["state"], "delivered")
        inbox = self.conn.execute("SELECT * FROM device_inbox").fetchall()
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["delivery_id"], delivery["id"])
        attempt = self.conn.execute("SELECT * FROM delivery_attempts").fetchone()
        self.assertEqual((attempt["attempt_no"], attempt["outcome"]), (1, "success"))
        stages = {r["stage"] for r in self.conn.execute("SELECT DISTINCT stage FROM domain_events")}
        self.assertTrue({"notification", "worker", "channel", "device"}.issubset(stages))

        # Re-sending the same delivery through the adapter cannot create a duplicate bubble.
        adapter = channels.LocalInboxAdapter(self.db_path)
        delivery_dict = dict(delivery)
        notification_dict = dict(notification)
        customer_dict = {"id": self.customer_id, "name": "Meera S.", "email": "meera@example.com"}
        adapter.send(delivery_dict, notification_dict, customer_dict)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM device_inbox").fetchone()["n"], 1)

    def test_worker_cancels_reminder_settled_before_delivery(self):
        notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming", created_by="test")
        service.record_payment_minor(self.conn, self.loan_id, 15000)
        outcomes = worker.drain_worker(self.db_path)
        self.assertEqual([o["status"] for o in outcomes], ["cancelled"])
        self.assertEqual(self.conn.execute("SELECT state FROM deliveries").fetchone()["state"], "cancelled")
        self.assertEqual(self.conn.execute("SELECT state FROM notifications").fetchone()["state"], "cancelled")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM device_inbox").fetchone()["n"], 0)
        attempt = self.conn.execute("SELECT outcome, detail FROM delivery_attempts").fetchone()
        self.assertEqual(attempt["outcome"], "skipped")
        self.assertIn("settled", attempt["detail"])

    def test_worker_retries_with_backoff_then_dead_letters(self):
        notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming", created_by="test")
        failing = FailingAdapter()
        base = clock.parse_iso(clock.now_iso()) + timedelta(seconds=10)
        first = worker.drain_worker(self.db_path, adapter=failing, max_jobs=1,
                                    now=clock.to_iso(base))
        self.assertEqual(first[0]["status"], "failed")
        self.assertEqual(first[0]["attempt"], 1)
        self.assertEqual(first[0]["next_attempt_at"],
                         clock.to_iso(base + timedelta(seconds=5)))
        row = self.conn.execute("SELECT state, next_attempt_at, last_error FROM deliveries").fetchone()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["last_error"], "simulated adapter outage")
        self.assertEqual(self.conn.execute("SELECT state FROM notifications").fetchone()["state"], "failed")

        # Not ready yet at the same timestamp, so nothing is claimed.
        self.assertEqual(worker.drain_worker(self.db_path, adapter=failing, max_jobs=1,
                                             now=clock.to_iso(base + timedelta(seconds=4))), [])
        second = worker.drain_worker(self.db_path, adapter=failing, max_jobs=1,
                                     now=clock.to_iso(base + timedelta(seconds=5)))
        self.assertEqual(second[0]["status"], "failed")
        self.assertEqual(second[0]["attempt"], 2)
        third = worker.drain_worker(self.db_path, adapter=failing, max_jobs=1,
                                    now=clock.to_iso(base + timedelta(seconds=16)))
        self.assertEqual(third[0]["status"], "dead")
        self.assertEqual(self.conn.execute("SELECT state FROM deliveries").fetchone()["state"], "dead")
        self.assertEqual(self.conn.execute("SELECT state FROM notifications").fetchone()["state"], "dead")
        attempts = self.conn.execute("SELECT attempt_no, outcome FROM delivery_attempts ORDER BY attempt_no").fetchall()
        self.assertEqual([(a["attempt_no"], a["outcome"]) for a in attempts],
                         [(1, "failed"), (2, "failed"), (3, "failed")])
        kinds = {r["kind"] for r in self.conn.execute("SELECT kind FROM domain_events")}
        self.assertIn("delivery.dead", kinds)

    def test_adapter_exception_is_recorded_as_failed_attempt(self):
        notify.run_due_scan(self.conn, days_ahead=7, scope="upcoming", created_by="test")
        base = clock.parse_iso(clock.now_iso()) + timedelta(seconds=10)
        outcomes = worker.drain_worker(self.db_path, adapter=FailingAdapter(raise_error=True), max_jobs=1,
                                       now=clock.to_iso(base))
        self.assertEqual(outcomes[0]["status"], "failed")
        self.assertIn("RuntimeError: adapter exploded", outcomes[0]["detail"])

    def test_auto_scan_schedules_day_before_and_dedupes_trigger_date(self):
        conn = self.conn
        clock.set_business_date(conn, TODAY)
        clock.configure_schedule(conn, timezone_name_value="UTC",
                                 lead_days=1, send_time="09:00", auto_schedule=True)
        conn.commit()
        # setUp loan is due in five days: the reminder is pre-scheduled for
        # the day before at 09:00 UTC, not sent as soon as the worker sees it.
        before = "2026-12-16T00:00:00Z"
        first = worker.ensure_auto_scan(conn, now=before)
        self.assertIsNotNone(first)
        self.assertTrue(first["scheduled"])
        self.assertEqual(first["created"], 1)
        delivery = conn.execute("SELECT * FROM deliveries").fetchone()
        self.assertEqual(delivery["scheduled_for"], "2026-12-20T09:00:00Z")
        self.assertEqual(delivery["next_attempt_at"], "2026-12-20T09:00:00Z")
        note = conn.execute("SELECT body FROM notifications").fetchone()
        self.assertIn("(tomorrow)", note["body"])
        self.assertIn("2026-12-21", note["body"])
        self.assertEqual(worker.ensure_auto_scan(conn, now=before), None)
        self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM reminder_runs").fetchone()["n"], 1)

        # Worker cannot claim before the trigger instant; at the trigger it delivers.
        self.assertEqual(worker.drain_worker(self.db_path, max_jobs=1,
                                             now="2026-12-20T08:59:00Z"), [])
        outcomes = worker.drain_worker(self.db_path, max_jobs=1,
                                       now="2026-12-20T09:00:00Z")
        self.assertEqual([o["status"] for o in outcomes], ["delivered"])
        self.assertEqual(conn.execute("SELECT state FROM deliveries").fetchone()["state"], "delivered")

    def test_auto_schedule_can_be_switched_to_manual_and_uses_configured_timezone(self):
        conn = self.conn
        clock.configure_schedule(conn, timezone_name_value="Asia/Kolkata",
                                 lead_days=2, send_time="08:30", auto_schedule=False)
        conn.commit()
        self.assertIsNone(worker.ensure_auto_scan(conn, now="2026-12-16T00:00:00Z"))
        self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"], 0)

        view = clock.schedule_view(conn)
        self.assertFalse(view["auto_schedule"])
        self.assertEqual(view["timezone"], "Asia/Kolkata")
        self.assertEqual(view["reminder_lead_days"], 2)
        self.assertEqual(view["reminder_send_time"], "08:30")
        # setUp loan is due 2026-12-21; two days before at 08:30 IST = 03:00 UTC.
        self.assertEqual(clock.scheduled_for_iso(conn, TODAY + timedelta(days=5)),
                         "2026-12-19T03:00:00Z")
        manual = notify.run_due_scan(conn, days_ahead=7, scope="upcoming",
                                     created_by="manual-schedule", scheduled=True,
                                     now="2026-12-16T00:00:00Z")
        self.assertEqual(manual["created"], 1)
        row = conn.execute("SELECT scheduled_for, next_attempt_at FROM deliveries").fetchone()
        self.assertEqual(row["scheduled_for"], "2026-12-19T03:00:00Z")
        self.assertEqual(row["next_attempt_at"], "2026-12-19T03:00:00Z")

    def test_scheduled_reminder_is_cancelled_when_settled_before_trigger(self):
        conn = self.conn
        clock.configure_schedule(conn, timezone_name_value="UTC",
                                 lead_days=1, send_time="09:00", auto_schedule=True)
        conn.commit()
        self.assertIsNotNone(worker.ensure_auto_scan(conn, now="2026-12-16T00:00:00Z"))
        service.record_payment_minor(conn, self.loan_id, 15000)
        outcomes = worker.drain_worker(self.db_path, max_jobs=1, now="2026-12-20T09:00:00Z")
        self.assertEqual([o["status"] for o in outcomes], ["cancelled"])
        self.assertEqual(conn.execute("SELECT state FROM deliveries").fetchone()["state"], "cancelled")
        self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM device_inbox").fetchone()["n"], 0)

    def test_preview_reports_trigger_time_and_scheduled_mode_does_not_write(self):
        clock.configure_schedule(self.conn, timezone_name_value="UTC",
                                 lead_days=1, send_time="09:00")
        self.conn.commit()
        preview = notify.preview_reminders(self.conn, days_ahead=7, scope="upcoming",
                                           scheduled=True, now="2026-12-16T00:00:00Z")
        item = preview["items"][0]
        # setUp instalment is due 2026-12-21 -> trigger 2026-12-20 09:00Z.
        self.assertEqual(item["planned_trigger_at"], "2026-12-20T09:00:00Z")
        self.assertEqual(item["scheduled_for"], "2026-12-20T09:00:00Z")
        self.assertFalse(item["trigger_reached"])
        self.assertIn("(tomorrow)", item["body"])
        self.assertEqual(preview["scheduled"], True)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 0)

    def test_background_worker_loop_scans_and_delivers(self):
        # A due-today instalment's trigger instant is already reached, so the
        # background loop schedules and delivers it promptly.
        make_loan(self.conn, [(TODAY, 5000)], name="Due Today",
                  email="duetoday@example.com", phone="555-0177")
        stop = threading.Event()
        thread = threading.Thread(
            target=worker.worker_loop, args=(self.db_path, stop),
            kwargs={"interval": 0.02}, daemon=True,
        )
        thread.start()
        deadline = time.time() + 4
        count = 0
        while time.time() < deadline:
            c = db.connect(self.db_path)
            try:
                count = c.execute("SELECT COUNT(*) AS n FROM device_inbox").fetchone()["n"]
            finally:
                c.close()
            if count:
                break
            time.sleep(0.03)
        stop.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(count, 1)


# ── proposals and the generic loop ──────────────────────────────────────────
class ProposalAndAgentTests(TempBook):
    def setUp(self):
        super().setUp()
        self.customer_id, self.loan_id, self.ids = make_loan(
            self.conn, [(TODAY - timedelta(days=10), 12000)],
            name="Vikram K.", email="vikram@example.com", phone="555-0103",
        )

    def test_tool_map_is_proposal_only_and_returns_json_strings(self):
        handlers = tools.build_tool_map(str(self.db_path))
        self.assertEqual(set(handlers), {
            "ledger_summary", "due_installments", "customer_ledger", "ledger_sql",
            "propose_reminder_campaign", "propose_payment",
        })
        for forbidden in ("record_payment", "send_due_notifications", "approve_proposal"):
            self.assertNotIn(forbidden, handlers)

        summary = json.loads(handlers["ledger_summary"]({}))
        self.assertIn("overdue_amount", summary)
        self.assertEqual(summary["overdue_minor"], 12000)
        due = json.loads(handlers["due_installments"]({"days_ahead": 7, "scope": "overdue"}))
        self.assertEqual(due["count"], 1)
        ledger = json.loads(handlers["customer_ledger"]({"customer_id": self.customer_id}))
        self.assertEqual(ledger["loans"][0]["outstanding_minor"], 12000)
        sql = json.loads(handlers["ledger_sql"]({"sql": "SELECT COUNT(*) AS n FROM loans"}))
        self.assertEqual(sql["rows"][0]["n"], 1)

        preview = json.loads(handlers["propose_reminder_campaign"]({
            "days_ahead": 7, "scope": "overdue", "reason": "past grace",
        }))
        self.assertEqual(preview["state"], "pending")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 0)
        pay = json.loads(handlers["propose_payment"]({
            "loan_id": self.loan_id, "amount": "120.00", "reason": "customer promise",
        }))
        self.assertEqual(pay["state"], "pending")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"], 0)

    def test_proposal_approval_executes_and_revalidation_blocks_duplicates(self):
        created = proposals.create_proposal(
            self.conn, "reminder_campaign",
            {"days_ahead": 7, "scope": "overdue", "reason": "test"},
            "Send overdue reminders",
        )
        pid = created["proposal_id"]
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 0)

        approved = proposals.approve_proposal(self.conn, pid)
        self.assertEqual(approved["state"], "executed")
        self.assertEqual(approved["result"]["created"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"], 1)

        again = proposals.approve_proposal(self.conn, pid)
        self.assertTrue(again.get("conflict"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 1)

        rejectable = proposals.create_proposal(
            self.conn, "reminder_campaign",
            {"days_ahead": 7, "scope": "overdue"}, "Reject me",
        )
        rejected = proposals.reject_proposal(self.conn, rejectable["proposal_id"])
        self.assertEqual(rejected["state"], "rejected")
        self.assertTrue(proposals.approve_proposal(self.conn, rejectable["proposal_id"]).get("conflict"))
        self.assertTrue(proposals.approve_proposal(self.conn, 9999).get("not_found"))

    def test_payment_proposal_runs_through_service_and_allocates(self):
        created = proposals.create_proposal(
            self.conn, "record_payment",
            {"loan_id": self.loan_id, "amount": "50.00", "method": "upi"},
            "Record customer promise",
        )
        approved = proposals.approve_proposal(self.conn, created["proposal_id"])
        self.assertEqual(approved["state"], "executed")
        self.assertEqual(approved["result"]["received_minor"], 5000)
        payment = self.conn.execute("SELECT * FROM payments").fetchone()
        self.assertEqual(payment["amount_minor"], 5000)
        self.assertEqual(payment["source"], f"agent_proposal:{created['proposal_id']}")
        self.assertEqual(payment["idempotency_key"], f"proposal:{created['proposal_id']}")
        self.assertEqual(service.installment_balance(self.conn, self.ids[0])["balance_minor"], 7000)

    def test_real_generic_loop_still_runs_with_custom_llm_call(self):
        handlers = tools.build_tool_map(str(self.db_path))
        responses = iter([
            ({"role": "assistant", "content": None,
              "tool_calls": [{"id": "c1", "type": "function",
                              "function": {"name": "due_installments",
                                           "arguments": '{"days_ahead": 7}'}}]},
             "tool_calls", {"prompt_tokens": 5, "completion_tokens": 2}),
            ({"role": "assistant", "content": "Collected plan ready."}, "stop", {}),
        ])
        self.assertIn("due_installments", handlers)
        loop = build_loop("what needs collecting this week?", db_path=str(self.db_path),
                          max_steps=4, verbose=False, llm_call=lambda *_a: next(responses))
        result = loop.run()
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.tool_calls, 1)
        self.assertEqual(result.final_message, "Collected plan ready.")
        tool_messages = [m for m in loop.messages if m.get("role") == "tool"]
        self.assertIn("rows", json.loads(tool_messages[0]["content"]))

    def test_agent_runtime_runs_scripted_model_and_only_proposes(self):
        run = agent_runtime.create_agent_run(
            str(self.db_path),
            "Who is overdue? Prepare overdue reminders for the next 7 days.",
            "scripted",
        )
        done = agent_runtime.run_agent_execute(run["id"], str(self.db_path), "scripted")
        self.assertEqual(done["state"], "complete")
        self.assertGreaterEqual(done["tool_calls"], 3)
        self.assertIn("waiting for approval", done["final_message"])
        self.assertIn("overdue", done["final_message"].lower())
        names = [s["name"] for s in done["steps_log"] if s["type"] == "tool_call"]
        self.assertIn("ledger_summary", names)
        self.assertIn("due_installments", names)
        self.assertIn("propose_reminder_campaign", names)
        self.assertEqual(len(done["proposals"]), 1)
        self.assertEqual(done["proposals"][0]["state"], "pending")
        # The agent run itself sent nothing and recorded no money.
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"], 0)
        stored = agent_runtime.get_agent_run(self.conn, run["id"])
        self.assertEqual(stored["task"], run["task"])
        runs = agent_runtime.list_agent_runs(self.conn)
        self.assertEqual(runs[0]["id"], run["id"])

        approved = proposals.approve_proposal(self.conn, done["proposals"][0]["id"])
        self.assertEqual(approved["result"]["created"], 1)
        outcomes = worker.drain_worker(self.db_path)
        self.assertEqual([o["status"] for o in outcomes], ["delivered"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM device_inbox").fetchone()["n"], 1)

    def test_agent_runtime_can_prepare_payment_proposal(self):
        run = agent_runtime.create_agent_run(
            str(self.db_path),
            f"Please prepare a payment of 125.50 against loan {self.loan_id}.",
            "scripted",
        )
        done = agent_runtime.run_agent_execute(run["id"], str(self.db_path), "scripted")
        self.assertEqual(done["state"], "complete")
        self.assertEqual(len(done["proposals"]), 1)
        proposal = done["proposals"][0]
        self.assertEqual(proposal["kind"], "record_payment")
        self.assertEqual(proposal["payload"]["amount_minor"], 12550)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"], 0)
        approved = proposals.approve_proposal(self.conn, proposal["id"])
        self.assertEqual(approved["state"], "executed")
        self.assertEqual(approved["result"]["received_minor"], 12550)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"], 1)


# ── v1 migration and CSV import ─────────────────────────────────────────────
class MigrationAndCsvTests(unittest.TestCase):
    def test_legacy_v1_database_migrates_in_place_preserving_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite3"
            raw = sqlite3.connect(path)
            raw.executescript("""
                CREATE TABLE customers (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE, phone TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE loans (
                    id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL,
                    product TEXT NOT NULL, principal REAL NOT NULL,
                    annual_rate_pct REAL NOT NULL, term_months INTEGER NOT NULL,
                    start_date TEXT NOT NULL
                );
                CREATE TABLE installments (
                    id INTEGER PRIMARY KEY, loan_id INTEGER NOT NULL, seq INTEGER NOT NULL,
                    due_date TEXT NOT NULL, amount REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', UNIQUE(loan_id, seq)
                );
                CREATE TABLE payments (
                    id INTEGER PRIMARY KEY, loan_id INTEGER NOT NULL, amount REAL NOT NULL,
                    method TEXT NOT NULL DEFAULT 'upi',
                    paid_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE notifications (
                    id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL,
                    installment_id INTEGER, kind TEXT NOT NULL, message TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, sent_at TEXT
                );
                INSERT INTO customers (id, name, email, phone)
                    VALUES (1, 'Legacy Person', 'legacy@example.com', '555-0199');
                INSERT INTO loans (id, customer_id, product, principal, annual_rate_pct, term_months, start_date)
                    VALUES (1, 1, 'personal', 1000.00, 12.00, 2, '2026-01-01');
                INSERT INTO installments (id, loan_id, seq, due_date, amount, status)
                    VALUES (1, 1, 1, '2026-02-01', 500.50, 'paid'),
                           (2, 1, 2, '2026-03-01', 500.50, 'paid');
                INSERT INTO payments (id, loan_id, amount, method, paid_at)
                    VALUES (1, 1, 500.50, 'upi', '2026-02-01T10:00:00Z');
                INSERT INTO notifications (id, customer_id, installment_id, kind, message, dedupe_key, created_at, sent_at)
                    VALUES (1, 1, 1, 'due_reminder', 'Legacy reminder', 'legacy-key:1', '2026-02-01T10:00:00Z', '2026-02-01T10:01:00Z');
            """)
            raw.commit()
            raw.close()

            conn = db.connect(path)
            try:
                version = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()["v"]
                self.assertEqual(version, db.SCHEMA_VERSION)
                counts = db.counts(conn)
                self.assertEqual(counts["customers"], 1)
                self.assertEqual(counts["loans"], 1)
                self.assertEqual(counts["installments"], 2)
                self.assertEqual(counts["payments"], 2)  # legacy payment + implicit settlement
                self.assertEqual(counts["notifications"], 1)
                self.assertEqual(counts["deliveries"], 1)
                self.assertEqual(counts["devices"], 1)

                rows = conn.execute(
                    "SELECT id, amount_minor FROM installments ORDER BY id"
                ).fetchall()
                self.assertEqual([(r["id"], r["amount_minor"]) for r in rows],
                                 [(1, 50050), (2, 50050)])
                self.assertEqual(service.installment_balance(conn, 1)["balance_minor"], 0)
                self.assertEqual(service.installment_balance(conn, 2)["balance_minor"], 0)
                total_collected = conn.execute(
                    "SELECT SUM(amount_minor) AS n FROM payment_allocations"
                ).fetchone()["n"]
                self.assertEqual(total_collected, 100100)
                delivery = conn.execute(
                    "SELECT state, scheduled_for FROM deliveries"
                ).fetchone()
                self.assertEqual(delivery["state"], "delivered")
                self.assertIsNotNone(delivery["scheduled_for"])
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(deliveries)")}
                self.assertIn("scheduled_for", cols)
                legacy = conn.execute(
                    "SELECT name FROM sqlite_master WHERE name LIKE 'legacy_%'"
                ).fetchall()
                self.assertEqual(legacy, [])
            finally:
                conn.close()

            # Reconnecting is a no-op, not a second migration.
            again = db.connect(path)
            try:
                self.assertEqual(db.counts(again)["payments"], 2)
                self.assertEqual(db.counts(again)["customers"], 1)
            finally:
                again.close()

    def test_instalment_ledger_csv_imports_paid_rows_as_allocations(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "instalments.csv"
            csv_path.write_text(
                "loan_id,customer,due_date,amount,status\n"
                "L-1,Ada,2026-11-20,1500.50,paid\n"
                "L-1,Ada,2026-12-20,1500.50,pending\n",
                encoding="utf-8",
            )
            conn = db.connect(Path(tmp) / "ledger.sqlite3")
            try:
                stats = db.import_csv(conn, csv_path)
                self.assertEqual(stats["installments"], 2)
                rows = service.query(
                    conn, "SELECT id, due_date, amount_minor FROM installments ORDER BY seq"
                )
                self.assertEqual([(r["due_date"], r["amount_minor"]) for r in rows],
                                 [("2026-11-20", 150050), ("2026-12-20", 150050)])
                paid_balance = service.installment_balance(conn, rows[0]["id"])
                pending_balance = service.installment_balance(conn, rows[1]["id"])
                self.assertEqual((paid_balance["balance_minor"], paid_balance["state"]), (0, "paid"))
                self.assertEqual(pending_balance["balance_minor"], 150050)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"], 1)
            finally:
                conn.close()


    def test_csv_import_keeps_real_contacts_timestamps_and_freshness_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "real_book.csv"
            csv_path.write_text(
                "loan_id,customer,email,phone,due_date,amount,status,paid_at\n"
                "R-9,Real Person,real.person@example.com,9876543210,2026-11-20,2500.00,paid,2026-11-20T08:15:00+05:30\n"
                "R-9,Real Person,real.person@example.com,9876543210,2026-12-20,2500.00,pending,\n",
                encoding="utf-8",
            )
            conn = db.connect(Path(tmp) / "ledger.sqlite3")
            try:
                stats = db.import_csv(conn, csv_path)
                self.assertEqual(stats["installments"], 2)
                self.assertIn("Z", stats["imported_at"])
                self.assertEqual(stats["business_date"], clock.today(conn).isoformat())
                customer = conn.execute(
                    "SELECT name, email, phone FROM customers"
                ).fetchone()
                self.assertEqual(dict(customer), {
                    "name": "Real Person", "email": "real.person@example.com",
                    "phone": "9876543210",
                })
                paid = conn.execute(
                    "SELECT paid_at FROM payments ORDER BY id LIMIT 1"
                ).fetchone()
                self.assertEqual(paid["paid_at"], "2026-11-20T02:45:00Z")
                meta = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM meta")}
                self.assertEqual(meta["last_import_at"], stats["imported_at"])
                self.assertEqual(meta["data_updated_at"], stats["imported_at"])
                self.assertEqual(meta["data_updated_source"], "csv:real_book.csv")
                self.assertEqual(meta["last_import_source"], "real_book.csv")
                event = conn.execute(
                    "SELECT kind, ts FROM domain_events WHERE kind = 'data.imported'"
                ).fetchone()
                self.assertEqual(event["ts"], stats["imported_at"])
                preview = notify.preview_reminders(conn, days_ahead=30, scope="upcoming",
                                                   today=date(2026, 12, 16))
                # Real 10-digit number becomes a direct WhatsApp chat link.
                target = next(i for i in preview["items"] if i["loan_id"])
                self.assertTrue(target["whatsapp_url"].startswith("https://wa.me/919876543210?"))
            finally:
                conn.close()

    def test_v2_database_gains_scheduled_for_column_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.sqlite3"
            raw = sqlite3.connect(path)
            raw.executescript("""
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO schema_migrations (version, name)
                    VALUES (2, 'normalized_minor_units_outbox_proposals');
                CREATE TABLE deliveries (
                    id INTEGER PRIMARY KEY, notification_id INTEGER NOT NULL UNIQUE,
                    channel TEXT NOT NULL, recipient TEXT,
                    state TEXT NOT NULL DEFAULT 'queued',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    next_attempt_at TEXT NOT NULL, claimed_at TEXT, claimed_by TEXT,
                    delivered_at TEXT, last_error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT
                );
                INSERT INTO deliveries (notification_id, channel, state, next_attempt_at,
                    created_at, updated_at)
                    VALUES (1, 'inbox', 'queued', '2026-12-20T09:00:00Z',
                            '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z');
            """)
            raw.commit()
            raw.close()
            conn = db.connect(path)
            try:
                version = conn.execute(
                    "SELECT MAX(version) AS v FROM schema_migrations"
                ).fetchone()["v"]
                self.assertEqual(version, db.SCHEMA_VERSION)
                row = conn.execute("SELECT scheduled_for FROM deliveries").fetchone()
                self.assertEqual(row["scheduled_for"], "2026-12-20T09:00:00Z")
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(deliveries)")}
                self.assertIn("scheduled_for", cols)
            finally:
                conn.close()
            # Idempotent reconnect.
            again = db.connect(path)
            try:
                self.assertEqual(again.execute(
                    "SELECT MAX(version) AS v FROM schema_migrations"
                ).fetchone()["v"], db.SCHEMA_VERSION)
            finally:
                again.close()


# ── HTTP API, inspector and demo controls ───────────────────────────────────
class ApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from business.api import create_app

        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "ledger.sqlite3"
        conn = db.connect(self.db_path)
        clock.set_business_date(conn, TODAY)
        db.seed(conn, customers=4, loans_per_customer=2, rng_seed=5, today=TODAY)
        conn.commit()
        conn.close()
        self.client_ctx = TestClient(create_app(str(self.db_path), demo=True, start_worker=False))
        self.client = self.client_ctx.__enter__()

    def tearDown(self):
        self.client_ctx.__exit__(None, None, None)
        self.tmp.cleanup()

    def _db(self):
        return db.connect(self.db_path)

    def test_pages_health_and_compatibility_routes(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertIn("LedgerBook", self.client.get("/").text)
        self.assertEqual(self.client.get("/static/app.js").status_code, 200)
        self.assertEqual(self.client.get("/static/styles.css").status_code, 200)
        self.assertEqual(self.client.get("/device/anything").status_code, 200)
        mobile = self.client.get("/mobile")
        self.assertEqual(mobile.status_code, 200)
        self.assertEqual(mobile.text, (Path(__file__).resolve().parent.parent / "business" / "web" / "ghostbook.html").read_text())

        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["schema_version"], db.SCHEMA_VERSION)
        self.assertTrue(health.json()["demo"])

        summary = self.client.get("/summary")
        self.assertEqual(summary.status_code, 200)
        for key in ("overdue_amount", "billed_minor", "as_of"):
            self.assertIn(key, summary.json())
        due = self.client.get("/due", params={"days_ahead": 7})
        self.assertEqual(due.status_code, 200)
        self.assertIn("rows", due.json())
        config = self.client.get("/api/config").json()
        self.assertTrue(config["demo_enabled"])
        self.assertEqual(config["channel"], "local_inbox")
        self.assertEqual(config["agent_default_mode"], "scripted")
        self.assertTrue(config["whatsapp_handoff"])
        self.assertEqual(config["mobile_app"], "/mobile")
        self.assertIn("timezone", config)
        self.assertIn("auto_schedule", config)
        self.assertEqual(config["reminder_lead_days"], 1)

        schedule = self.client.get("/api/schedule").json()
        self.assertTrue(schedule["now_utc"].endswith("Z"))
        self.assertEqual(schedule["business_date"], TODAY.isoformat())
        self.assertIn("updated_at", schedule)

        updated = self.client.post("/api/schedule", json={
            "timezone": "UTC", "reminder_lead_days": 2,
            "reminder_send_time": "08:30", "auto_schedule": False,
        })
        self.assertEqual(updated.status_code, 200)
        body = updated.json()
        self.assertEqual(body["timezone"], "UTC")
        self.assertEqual(body["reminder_lead_days"], 2)
        self.assertEqual(body["reminder_send_time"], "08:30")
        self.assertFalse(body["auto_schedule"])
        self.assertFalse(self.client.get("/api/config").json()["auto_schedule"])
        self.assertEqual(
            self.client.post("/api/schedule", json={"timezone": "Not/AZone"}).status_code, 400
        )
        self.assertEqual(
            self.client.post("/api/schedule", json={"reminder_send_time": "25:00"}).status_code, 422
        )

    def test_collections_customers_and_portfolio(self):
        portfolio = self.client.get("/api/portfolio", params={"days_ahead": 7}).json()
        self.assertEqual(portfolio["customers"], 4)
        self.assertEqual(portfolio["loans"], 8)
        self.assertIn("latest_scan", portfolio)
        self.assertEqual(portfolio["recovered_minor"], portfolio["collected_minor"])
        self.assertEqual(portfolio["to_recover_minor"], portfolio["outstanding_minor"])
        self.assertGreater(portfolio["recovered_minor"], portfolio["to_recover_minor"])
        self.assertGreater(portfolio["recovery_rate_pct"], 50)
        collections = self.client.get("/api/collections",
                                      params={"days_ahead": 7, "scope": "all"}).json()
        self.assertEqual(collections["as_of"], TODAY.isoformat())
        self.assertEqual(collections["count"], len(collections["rows"]))
        customers = self.client.get("/api/customers").json()["rows"]
        self.assertEqual(len(customers), 4)
        customer_id = customers[0]["id"]
        detail = self.client.get(f"/api/customers/{customer_id}").json()
        self.assertEqual(detail["customer"]["id"], customer_id)
        self.assertTrue(detail["loans"])
        self.assertEqual(self.client.get("/customers/99999").status_code, 404)

    def test_payment_endpoint_is_exact_idempotent_and_validated(self):
        detail = self.client.get("/api/customers/1").json()
        loan = next(l for l in detail["loans"] if l["outstanding_minor"] > 0)
        payload = {"loan_id": loan["loan_id"], "amount": "125.00", "method": "upi"}
        headers = {"Idempotency-Key": "api-idem-1"}
        first = self.client.post("/api/payments", json=payload, headers=headers)
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertEqual(body["received_minor"], 12500)
        self.assertFalse(body["idempotent_replay"])
        replay = self.client.post("/api/payments", json=payload, headers=headers).json()
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["payment_id"], body["payment_id"])

        conn = self._db()
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM payments WHERE idempotency_key = 'api-idem-1'")
                .fetchone()["n"], 1,
            )
        finally:
            conn.close()

        # Pydantic rejects negative money; application returns 400 for unknown loan.
        self.assertEqual(
            self.client.post("/payments", json={"loan_id": 1, "amount": -5}).status_code, 422
        )
        bad_loan = self.client.post("/api/payments", json={"loan_id": 99999, "amount": "10.00"})
        self.assertEqual(bad_loan.status_code, 400)
        self.assertIn("error", bad_loan.json())

    def test_reminder_scan_delivery_and_device_payment_flow(self):
        preview = self.client.post("/api/reminders/preview",
                                   json={"days_ahead": 7, "scope": "all"}).json()
        self.assertGreater(preview["new_count"], 0)
        self.assertTrue(preview["items"][0]["whatsapp_url"].startswith("https://wa.me/"))
        conn = self._db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"], 0)
        finally:
            conn.close()

        run = self.client.post("/api/reminders/run",
                               json={"days_ahead": 7, "scope": "all", "dry_run": False})
        self.assertEqual(run.status_code, 200)
        created = run.json()["created"]
        self.assertEqual(created, preview["new_count"])

        again = self.client.post("/api/reminders/run",
                                 json={"days_ahead": 7, "scope": "all"}).json()
        self.assertEqual(again["created"], 0)

        notes_resp = self.client.get("/api/notifications").json()
        self.assertTrue(notes_resp["whatsapp_handoff"])
        notes = notes_resp["rows"]
        self.assertTrue(notes[0]["whatsapp_url"].startswith("https://wa.me/"))
        deliveries = self.client.get("/api/deliveries").json()["rows"]
        self.assertEqual(len(notes), created)
        self.assertEqual(len(deliveries), created)

        drained = self.client.post("/api/deliveries/drain").json()
        self.assertEqual(drained["processed"], created)
        self.assertEqual({o["status"] for o in drained["outcomes"]}, {"delivered"})

        devices = self.client.get("/api/devices").json()["rows"]
        self.assertEqual(len(devices), 4)
        # Pick a reminder whose instalment is the oldest unpaid on its loan, so
        # FIFO allocation settles exactly the one being paid from the device.
        conn = self._db()
        try:
            chosen = None
            for candidate_device in devices:
                for message in candidate_device["inbox"]:
                    if message["balance_minor"] <= 0:
                        continue
                    unpaid = [r for r in service.installments_with_balance(
                        conn, message["loan_id"]) if r["balance_minor"] > 0]
                    if unpaid and unpaid[0]["installment_id"] == message["installment_id"]:
                        chosen = (candidate_device, message)
                        break
                if chosen:
                    break
        finally:
            conn.close()
        self.assertIsNotNone(chosen)
        device, item = chosen
        inbox_before = self.client.get(f"/api/device/{device['token']}/inbox").json()
        self.assertIn(item["delivery_id"], [m["delivery_id"] for m in inbox_before["messages"]])
        balance_before = item["balance_minor"]

        pay = self.client.post(
            f"/api/device/{device['token']}/payments",
            headers={"Idempotency-Key": "device-pay-1"},
            json={"loan_id": item["loan_id"], "installment_id": item["installment_id"],
                  "amount_minor": balance_before, "method": "demo-upi"},
        )
        self.assertEqual(pay.status_code, 200)
        self.assertEqual(pay.json()["received_minor"], balance_before)
        replay = self.client.post(
            f"/api/device/{device['token']}/payments",
            headers={"Idempotency-Key": "device-pay-1"},
            json={"loan_id": item["loan_id"], "installment_id": item["installment_id"],
                  "amount_minor": balance_before, "method": "demo-upi"},
        ).json()
        self.assertTrue(replay["idempotent_replay"])

        inbox_after = self.client.get(f"/api/device/{device['token']}/inbox").json()["messages"]
        updated = next(m for m in inbox_after if m["delivery_id"] == item["delivery_id"])
        self.assertEqual(updated["balance_minor"], 0)
        self.assertEqual(updated["state"], "paid")

        # Device API scopes tokens to their own loans and rejects unknown tokens.
        conn = self._db()
        try:
            other_loan = conn.execute(
                "SELECT id FROM loans WHERE customer_id != ? LIMIT 1",
                (device["customer_id"],),
            ).fetchone()["id"]
            own_inst = conn.execute(
                "SELECT id FROM installments WHERE loan_id = ? AND amount_minor > 0 LIMIT 1",
                (other_loan,),  # wrong-owner token tries to pay another customer's instalment
            ).fetchone()["id"]
        finally:
            conn.close()
        wrong = self.client.post(
            f"/api/device/{device['token']}/payments",
            json={"loan_id": other_loan, "installment_id": own_inst, "amount_minor": 100},
        )
        self.assertEqual(wrong.status_code, 404)
        self.assertEqual(
            self.client.get("/api/device/nope/inbox").status_code, 404
        )

    def test_scheduled_reminder_api_queues_future_trigger_time(self):
        conn = self._db()
        try:
            clock.configure_schedule(conn, timezone_name_value="UTC",
                                     lead_days=1, send_time="09:00", auto_schedule=False)
            _, loan_id, _ = make_loan(
                conn, [(TODAY + timedelta(days=5), 5000)],
                name="Future Person", email="future@example.com", phone="9876501234",
            )
            conn.commit()
        finally:
            conn.close()
        preview = self.client.post("/api/reminders/preview", json={
            "days_ahead": 7, "scope": "upcoming", "scheduled": True,
        }).json()
        self.assertTrue(preview["scheduled"])
        item = next(i for i in preview["items"] if i["loan_id"] == loan_id)
        self.assertEqual(item["planned_trigger_at"], "2026-12-20T09:00:00Z")
        self.assertTrue(item["whatsapp_url"].startswith("https://wa.me/919876501234?"))
        run = self.client.post("/api/reminders/run", json={
            "days_ahead": 7, "scope": "upcoming", "scheduled": True,
        }).json()
        self.assertTrue(run["scheduled"])
        self.assertGreaterEqual(run["created"], 1)
        conn = self._db()
        try:
            row = conn.execute(
                "SELECT d.scheduled_for, d.next_attempt_at, d.state FROM deliveries d"
                " JOIN notifications n ON n.id = d.notification_id"
                " JOIN installments i ON i.id = n.installment_id"
                " WHERE i.loan_id = ?", (loan_id,),
            ).fetchone()
            self.assertEqual(row["scheduled_for"], "2026-12-20T09:00:00Z")
            self.assertEqual(row["next_attempt_at"], "2026-12-20T09:00:00Z")
            self.assertEqual(row["state"], "queued")
        finally:
            conn.close()
        # A drain before the future trigger must leave this delivery queued
        # (other seeded reminders whose trigger already passed may deliver).
        self.client.post("/api/deliveries/drain")
        conn = self._db()
        try:
            after = conn.execute(
                "SELECT d.state FROM deliveries d"
                " JOIN notifications n ON n.id = d.notification_id"
                " JOIN installments i ON i.id = n.installment_id"
                " WHERE i.loan_id = ?", (loan_id,),
            ).fetchone()
            self.assertEqual(after["state"], "queued")
        finally:
            conn.close()

    def test_agent_run_api_proposals_and_events(self):
        started = self.client.post("/api/agent/runs", json={
            "task": "Who is overdue? Prepare overdue reminders for the next 7 days.",
            "mode": "scripted",
        })
        self.assertEqual(started.status_code, 202)
        run_id = started.json()["id"]
        deadline = time.time() + 5
        detail = None
        while time.time() < deadline:
            detail = self.client.get(f"/api/agent/runs/{run_id}").json()
            if detail["state"] not in {"queued", "running"}:
                break
            time.sleep(0.03)
        self.assertEqual(detail["state"], "complete")
        self.assertTrue(detail["steps_log"])
        self.assertEqual(len(detail["proposals"]), 1)
        proposal_id = detail["proposals"][0]["id"]

        listed = self.client.get("/api/proposals").json()["rows"]
        self.assertTrue(any(p["id"] == proposal_id and p["state"] == "pending" for p in listed))
        approved = self.client.post(f"/api/proposals/{proposal_id}/approve")
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["state"], "executed")
        self.assertGreaterEqual(approved.json()["result"]["created"], 1)
        self.assertEqual(self.client.post(f"/api/proposals/{proposal_id}/approve").status_code, 409)

        # Reject path leaves the book untouched.
        conn = self._db()
        try:
            second = proposals.create_proposal(
                conn, "record_payment",
                {"loan_id": 1, "amount": "10.00"}, "Reject me",
            )
        finally:
            conn.close()
        rejected = self.client.post(f"/api/proposals/{second['proposal_id']}/reject")
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual(rejected.json()["state"], "rejected")
        self.assertEqual(self.client.post("/api/proposals/99999/approve").status_code, 404)

        feed = self.client.get("/api/events").json()
        self.assertGreater(len(feed["events"]), 0)
        self.assertGreater(feed["last_id"], 0)
        after_all = self.client.get("/api/events", params={"after_id": feed["last_id"]}).json()
        self.assertEqual(after_all["events"], [])
        kinds = {e["kind"] for e in feed["events"]}
        self.assertIn("proposal.executed", kinds)
        self.assertIn("agent.run.finished", kinds)

    def test_inspector_is_allowlisted_and_paginated(self):
        schema = self.client.get("/api/inspector/schema").json()
        names = {t["name"] for t in schema["tables"]}
        self.assertIn("installments", names)
        self.assertIn("deliveries", names)
        self.assertIn("action_proposals", names)
        self.assertEqual(names, set(inspector.TABLES))
        self.assertTrue(all(t["columns"] for t in schema["tables"]))
        self.assertTrue(any(r["from_table"] == "loans" and r["from_column"] == "customer_id"
                            for r in schema["relationships"]))

        page = self.client.get("/api/inspector/tables/customers", params={"limit": 2}).json()
        self.assertEqual(len(page["rows"]), 2)
        self.assertEqual(page["total"], 4)
        self.assertIn("email", page["columns"])
        self.assertEqual(page["limit"], 2)
        self.assertEqual(self.client.get("/api/inspector/tables/not_a_table").status_code, 404)

    def test_demo_controls_are_guarded(self):
        from fastapi.testclient import TestClient
        from business.api import create_app

        advanced = self.client.post("/api/demo/advance", json={"days": 2})
        self.assertEqual(advanced.status_code, 200)
        self.assertEqual(advanced.json()["business_date"],
                         (TODAY + timedelta(days=2)).isoformat())
        reset = self.client.post("/api/demo/reset")
        self.assertEqual(reset.status_code, 200)
        self.assertTrue(reset.json()["reset"])
        self.assertEqual(reset.json()["stats"]["customers"], 10)

        with tempfile.TemporaryDirectory() as tmp2:
            path2 = Path(tmp2) / "noguard.sqlite3"
            conn = db.connect(path2)
            db.seed(conn, customers=2, loans_per_customer=1, rng_seed=3)
            conn.close()
            with TestClient(create_app(str(path2), demo=False, start_worker=False)) as plain:
                self.assertEqual(plain.post("/api/demo/reset").status_code, 403)
                self.assertEqual(plain.post("/api/demo/advance", json={"days": 1}).status_code, 403)
                self.assertFalse(plain.get("/api/config").json()["demo_enabled"])


# ── ops / REPL helpers and CLI ──────────────────────────────────────────────
class OpsAndCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "ledger.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_seed_notify_and_top_debtors(self):
        stats = ops.seed_book(customers=4, loans_per_customer=2,
                              db_path=str(self.db_path), rng_seed=3)
        self.assertEqual(stats["customers"], 4)
        board = ops.dashboard(db_path=str(self.db_path))
        self.assertIn("action_needed", board)
        self.assertGreaterEqual(board["instalments"], 8)
        debtors = ops.top_debtors(limit=2, db_path=str(self.db_path))
        self.assertLessEqual(len(debtors), 2)
        preview = ops.send_reminders(days_ahead=7, dry_run=True, db_path=str(self.db_path))
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["created"], 0)
        queued = ops.send_reminders(days_ahead=7, dry_run=False, db_path=str(self.db_path))
        self.assertFalse(queued["dry_run"])
        self.assertGreaterEqual(queued["created"], 1)
        self.assertEqual(queued["delivered"], queued["created"])

    def test_cli_seed_status_due_notify_pay_sql_advance_and_scripted_loop(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "seed",
                                       "--customers", "3", "--loans", "1"]), 0)
        self.assertEqual(json.loads(out.getvalue())["seeded"]["customers"], 3)

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "status"]), 0)
        self.assertIn("billed_minor", json.loads(out.getvalue()))

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "notify", "--days", "7",
                                       "--dry-run"]), 0)
        self.assertTrue(json.loads(out.getvalue())["dry_run"])

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "notify",
                                       "--days", "7", "--scope", "upcoming"]), 0)
        result = json.loads(out.getvalue())
        self.assertGreaterEqual(result["created"], 1)
        self.assertTrue(any(d["status"] == "delivered" for d in result["deliveries"]))

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "pay",
                                       "--loan", "1", "--amount", "10.00"]), 0)
        self.assertEqual(json.loads(out.getvalue())["received_minor"], 1000)

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "sql",
                                       "SELECT COUNT(*) AS n FROM notifications"]), 0)
        self.assertGreaterEqual(json.loads(out.getvalue())["rows"][0]["n"], 1)

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "advance", "2"]), 0)
        self.assertIn("business_date", json.loads(out.getvalue()))

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(self.db_path), "loop",
                                       "Who is overdue?", "--quiet"]), 0)
        loop_result = json.loads(out.getvalue())
        self.assertEqual(loop_result["status"], "complete")
        self.assertGreaterEqual(loop_result["tool_calls"], 2)



# ── GhostBook backup import + LedgerBook (Khata) mobile app ─────────────────
SAMPLE_GHOSTBOOK_BACKUP = {
    "app": "GhostBook",
    "version": 2,
    "exported": "2026-12-10T08:30:00.000Z",
    "data": {
        "business": "Sharma Kirana",
        "parties": [
            {"id": "p1", "name": "Asha Verma", "phone": "98765 43210",
             "type": "customer", "created": 1795996800000},
            {"id": "p2", "name": "Ravi Traders", "phone": "09876543211",
             "type": "supplier", "created": 1795996801000},
            # Same normalised phone as p1: must dedupe onto one customer.
            {"id": "p3", "name": "Asha V.", "phone": "09876543210",
             "type": "customer", "created": 1795996802000},
        ],
        "entries": [
            {"id": "e1", "pid": "p1", "kind": "got", "amount": 50000,
             "note": "khata payment", "date": "2026-12-02", "ts": 1796211000000},
            {"id": "e2", "pid": "p2", "kind": "gave", "amount": 120000,
             "note": "stock", "date": "2026-12-01", "ts": 1796119200000},
        ],
        "loans": [
            {
                "id": "l1", "pid": "p1", "principal": 1000000,
                "rateType": "flat", "rate": 12, "rateUnit": "year",
                "freq": "monthly", "count": 3, "start": "2026-11-15",
                "date": "2026-11-15", "skipSun": False, "fee": 5000,
                "lateFee": 0, "guarantor": "", "collateral": "", "notes": "test",
                "payments": [
                    {"id": "pay1", "amount": 200000, "date": "2026-12-01",
                     "method": "UPI", "note": "first", "ts": 1796119200000},
                ],
                "charges": [
                    {"id": "c1", "amount": 5000, "note": "processing",
                     "date": "2026-11-15", "ts": 1795996800000},
                ],
                "waived": 0, "status": "active", "created": 1795996800000,
            }
        ],
    },
}


class GhostBookImportAndMobileTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from business.api import create_app

        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "ghostbook.sqlite3"
        self.app = create_app(str(self.db_path), start_worker=False)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.tmp.cleanup()

    def _import(self, payload=None):
        return self.client.post(
            "/api/import/ghostbook?filename=ghostbook-backup.json",
            json=payload or SAMPLE_GHOSTBOOK_BACKUP,
        )

    def test_import_maps_entities_preserves_provenance_and_is_idempotent(self):
        response = self._import()
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertTrue(result["ok"])
        self.assertEqual(result["customers"], 2)       # p1/p3 deduped + p2
        self.assertEqual(result["deduped"]["customers"], 1)
        self.assertEqual(result["loans"], 1)
        self.assertEqual(result["installments"], 3)
        self.assertEqual(result["payments"], 1)
        self.assertEqual(result["khata_entries"], 2)
        self.assertEqual(result["charges"], 1)
        self.assertEqual(result["mobile_users"], 2)
        self.assertEqual(result["exported_at"], "2026-12-10T08:30:00Z")
        self.assertEqual(result["data_updated_at"], "2026-12-02T11:30:00Z")
        self.assertFalse(result["idempotent_replay"])

        conn = db.connect(self.db_path)
        try:
            # Exact reference IDs + provenance columns on each imported entity.
            party = conn.execute(
                "SELECT * FROM customers WHERE source = 'ghostbook' AND source_id = 'p1'"
            ).fetchone()
            self.assertEqual(party["phone_normalized"], "919876543210")
            self.assertEqual(party["imported_at"], result["imported_at"])
            self.assertEqual(party["exported_at"], "2026-12-10T08:30:00Z")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS n FROM customers WHERE phone_normalized = '919876543210'"
            ).fetchone()["n"], 1)

            loan = conn.execute(
                "SELECT * FROM loans WHERE source = 'ghostbook' AND source_id = 'l1'"
            ).fetchone()
            self.assertEqual(loan["principal_minor"], 1000000)
            self.assertEqual(loan["term_months"], 3)
            self.assertEqual(loan["fee_minor"], 5000)
            self.assertEqual(loan["imported_at"], result["imported_at"])
            rows = conn.execute(
                "SELECT seq, due_date, amount_minor FROM installments WHERE loan_id = ?"
                " ORDER BY seq", (loan["id"],)
            ).fetchall()
            self.assertEqual([(r["seq"], r["due_date"], r["amount_minor"]) for r in rows],
                             [(1, "2026-11-15", 343300), (2, "2026-12-15", 343300),
                              (3, "2027-01-15", 343400)])
            self.assertEqual(sum(r["amount_minor"] for r in rows), 1030000)

            payment = conn.execute(
                "SELECT * FROM payments WHERE source = 'ghostbook' AND source_id = 'pay1'"
            ).fetchone()
            self.assertEqual(payment["amount_minor"], 200000)
            self.assertEqual(payment["paid_at"], "2026-12-01T10:00:00Z")
            self.assertEqual(payment["imported_at"], result["imported_at"])
            self.assertEqual(conn.execute(
                "SELECT SUM(amount_minor) AS n FROM payment_allocations WHERE payment_id = ?",
                (payment["id"],),
            ).fetchone()["n"], 200000)

            khata = conn.execute(
                "SELECT * FROM khata_entries WHERE source = 'ghostbook' AND source_id = 'e1'"
            ).fetchone()
            self.assertEqual(khata["kind"], "got")
            self.assertEqual(khata["amount_minor"], 50000)
            self.assertEqual(khata["entry_date"], "2026-12-02")
            self.assertEqual(khata["data_updated_at"], "2026-12-02T11:30:00Z")

            snapshot = conn.execute("SELECT * FROM backup_imports").fetchone()
            self.assertEqual(snapshot["app"], "GhostBook")
            self.assertEqual(snapshot["version"], 2)
            self.assertEqual(snapshot["exported_at"], "2026-12-10T08:30:00Z")
            self.assertEqual(snapshot["imported_at"], result["imported_at"])
            self.assertEqual(snapshot["content_sha256"], result["content_sha256"])
            self.assertIn('"app": "GhostBook"'.replace('": "', '":"'), snapshot["raw_json"])
            kinds = {r["kind"] for r in conn.execute(
                "SELECT kind FROM domain_events WHERE entity_type = 'ghostbook_backup'"
            )}
            self.assertTrue({"data.imported", "ghostbook.imported"}.issubset(kinds))
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM meta")}
            self.assertEqual(meta["ghostbook_exported_at"], "2026-12-10T08:30:00Z")
            self.assertEqual(meta["ghostbook_data_updated_at"], "2026-12-02T11:30:00Z")
            counts_before = db.counts(conn)
        finally:
            conn.close()

        # Same backup again: no duplicate rows, same raw snapshot reused.
        replay = self._import()
        self.assertEqual(replay.status_code, 200, replay.text)
        replay_json = replay.json()
        self.assertTrue(replay_json["idempotent_replay"])
        self.assertTrue(replay_json["snapshot_reused"])
        self.assertEqual(replay_json["customers"], 0)
        self.assertEqual(replay_json["loans"], 0)
        self.assertEqual(replay_json["payments"], 0)
        self.assertEqual(replay_json["khata_entries"], 0)
        conn = db.connect(self.db_path)
        try:
            after = db.counts(conn)
            for key in ("customers", "loans", "installments", "payments",
                        "khata_entries", "loan_charges", "mobile_users",
                        "backup_imports"):
                self.assertEqual(after[key], counts_before[key], key)
        finally:
            conn.close()

        # Freshness is visible in the control room API.
        portfolio = self.client.get("/api/portfolio").json()
        self.assertEqual(portfolio["last_phone_import"]["exported_at"],
                         "2026-12-10T08:30:00Z")
        self.assertIn("Data as of phone export", portfolio["phone_import"]["display"])
        config = self.client.get("/api/config").json()
        self.assertEqual(config["last_phone_import"]["imported_at"],
                         result["imported_at"])
        status = self.client.get("/api/import/ghostbook").json()
        self.assertEqual(status["freshness"]["backup_import_id"],
                         result["backup_import_id"])

    def test_import_rejects_bad_shapes_and_bad_json(self):
        bad_app = dict(SAMPLE_GHOSTBOOK_BACKUP, app="OtherBook")
        self.assertEqual(self._import(bad_app).status_code, 400)
        bad_version = dict(SAMPLE_GHOSTBOOK_BACKUP, version=1)
        self.assertEqual(self._import(bad_version).status_code, 400)
        missing = {"app": "GhostBook", "version": 2, "exported": "2026-12-10T08:30:00Z",
                   "data": {"parties": [], "entries": []}}
        self.assertEqual(self._import(missing).status_code, 400)
        empty = self.client.post("/api/import/ghostbook", content=b"")
        self.assertEqual(empty.status_code, 400)
        invalid = self.client.post("/api/import/ghostbook", content=b"{not json")
        self.assertEqual(invalid.status_code, 400)

    def test_mobile_login_dashboard_isolation_and_credentials(self):
        self.assertEqual(self._import().status_code, 200)

        # Wrong credential / missing token are rejected.
        bad = self.client.post("/api/mobile/login",
                               json={"phone": "9876543210", "credential": "9999"})
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(self.client.get("/api/mobile/dashboard").status_code, 401)

        login = self.client.post("/api/mobile/login",
                                 json={"phone": "9876543210", "credential": "3210"})
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        me = self.client.get("/api/mobile/me", headers=headers)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["customer"]["name"], "Asha Verma")

        board = self.client.get("/api/mobile/dashboard", headers=headers)
        self.assertEqual(board.status_code, 200, board.text)
        data = board.json()
        # Loan paid 2000 + khata got 500 = 2500 transferred, exact minor units.
        self.assertEqual(data["amount_transferred_minor"], 250000)
        self.assertEqual(data["amount_transferred_display"], "₹2,500.00")
        self.assertTrue(data["green_tick"])
        self.assertTrue(data["verified"])
        self.assertEqual(data["paid_minor"], 200000)
        self.assertEqual(data["khata_balance_minor"], -50000)
        self.assertEqual(data["khata"]["count"], 1)
        self.assertEqual(data["khata"]["entries"][0]["source_id"], "e1")
        self.assertEqual(len(data["loans"]), 1)
        self.assertEqual(data["loans"][0]["principal_minor"], 1000000)
        self.assertEqual(data["loans"][0]["paid_to_date_minor"], 200000)
        self.assertEqual(data["freshness"]["exported_at"], "2026-12-10T08:30:00Z")
        self.assertEqual(data["freshness"]["imported_at"],
                         self.client.get("/api/import/ghostbook").json()
                         ["freshness"]["imported_at"])
        self.assertIn("Imported at server time",
                      data["freshness"]["display"].replace("imported at server time",
                                                          "Imported at server time"))

        # Supplier sees only their own transferred amount (khata gave).
        supplier_login = self.client.post(
            "/api/mobile/login", json={"phone": "09876543211", "credential": "3211"})
        self.assertEqual(supplier_login.status_code, 200, supplier_login.text)
        supplier_headers = {"Authorization": f"Bearer {supplier_login.json()['token']}"}
        supplier = self.client.get("/api/mobile/dashboard", headers=supplier_headers).json()
        self.assertEqual(supplier["party_type"], "supplier")
        self.assertEqual(supplier["amount_transferred_minor"], 120000)
        self.assertEqual(supplier["khata"]["count"], 1)
        self.assertEqual(supplier["khata"]["entries"][0]["source_id"], "e2")

        # Operator sets a PIN; last-4 default stops working, the PIN works.
        updated = self.client.post("/api/mobile/credential",
                                   json={"phone": "9876543210", "credential": "2468"})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(self.client.post(
            "/api/mobile/login",
            json={"phone": "9876543210", "credential": "3210"}).status_code, 401)
        pin_login = self.client.post("/api/mobile/login",
                                     json={"phone": "9876543210", "pin": "2468"})
        self.assertEqual(pin_login.status_code, 200, pin_login.text)

        # Logout invalidates the bearer session.
        self.assertEqual(self.client.post("/api/mobile/logout",
                                          headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/mobile/me", headers=headers).status_code, 401)

    def test_signup_new_account_import_attach_and_duplicate(self):
        signup = self.client.post("/api/mobile/signup", json={
            "name": "New User", "phone": "90000 12345", "credential": "4321",
        })
        self.assertEqual(signup.status_code, 200, signup.text)
        session = signup.json()
        self.assertTrue(session["signup"])
        self.assertFalse(session["activated_existing"])
        self.assertEqual(session["customer"]["source"], "signup")
        headers = {"Authorization": f"Bearer {session['token']}"}
        board = self.client.get("/api/mobile/dashboard", headers=headers).json()
        self.assertEqual(board["amount_transferred_minor"], 0)
        self.assertTrue(board["green_tick"])
        self.assertEqual(board["loans"], [])
        self.assertEqual(board["khata"]["count"], 0)

        # Duplicate signup is a conflict; normal sign-in works with chosen PIN.
        dup = self.client.post("/api/mobile/signup", json={
            "name": "Again", "phone": "9000012345", "credential": "9999",
        })
        self.assertEqual(dup.status_code, 409)
        login = self.client.post("/api/mobile/login", json={
            "phone": "919000012345", "credential": "4321",
        })
        self.assertEqual(login.status_code, 200, login.text)

        # Importing a backup for the same phone attaches the GhostBook rows to
        # the signup customer without replacing the mobile PIN.
        backup = {
            "app": "GhostBook", "version": 2,
            "exported": "2026-12-12T09:00:00.000Z",
            "data": {
                "business": "Signup Test",
                "parties": [{"id": "s1", "name": "New User", "phone": "90000 12345",
                             "type": "customer", "created": 1795996800000}],
                "entries": [{"id": "se1", "pid": "s1", "kind": "got", "amount": 10000,
                             "date": "2026-12-01", "ts": 1796119200000}],
                "loans": [{
                    "id": "sl1", "pid": "s1", "principal": 10000, "rateType": "none",
                    "rate": 0, "rateUnit": "month", "freq": "monthly", "count": 1,
                    "start": "2026-12-01", "date": "2026-12-01", "skipSun": False,
                    "fee": 0, "lateFee": 0, "waived": 0, "status": "active",
                    "created": 1795996800000,
                    "payments": [{"id": "sp1", "amount": 10000, "date": "2026-12-01",
                                  "method": "UPI", "ts": 1796119200000}],
                    "charges": [],
                }],
            },
        }
        imported = self._import(backup)
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["customers"], 0)   # attached, not duplicated
        self.assertEqual(imported.json()["mobile_users"], 0)
        self.assertEqual(self.client.post("/api/mobile/login", json={
            "phone": "9000012345", "credential": "3210"}).status_code, 401)
        still = self.client.post("/api/mobile/login", json={
            "phone": "9000012345", "credential": "4321"})
        self.assertEqual(still.status_code, 200, still.text)
        board = self.client.get("/api/mobile/dashboard",
                                headers={"Authorization": f"Bearer {still.json()['token']}"}).json()
        self.assertEqual(board["amount_transferred_minor"], 20000)
        self.assertEqual(len(board["loans"]), 1)
        self.assertEqual(board["khata"]["count"], 1)

        # Business onboarding list sees the signup with join/activity fields.
        rows = self.client.get("/api/mobile/users").json()["rows"]
        mine = [r for r in rows if r["phone_normalized"] == "919000012345"]
        self.assertEqual(len(mine), 1)
        mine = mine[0]
        self.assertEqual(mine["display_name"], "New User")
        # Importer attach flips provenance source to ghostbook; joined_at stays
        # the original mobile_users signup timestamp.
        self.assertEqual(mine["source"], "ghostbook")
        self.assertTrue(mine["credential_set"])
        self.assertEqual(mine["joined_at"], mine["created_at"])
        self.assertTrue(mine["joined_at"])
        self.assertGreaterEqual(mine["login_count"], 2)
        self.assertTrue(mine["last_login_at"])
        self.assertEqual(mine["loan_count"], 1)
        self.assertEqual(mine["amount_transferred_minor"], 20000)

    def test_signup_activates_imported_party_and_validation(self):
        self.assertEqual(self._import().status_code, 200)
        # Validation failures.
        self.assertEqual(self.client.post("/api/mobile/signup", json={
            "name": "Bad", "phone": "12", "credential": "1234"}).status_code, 400)
        self.assertEqual(self.client.post("/api/mobile/signup", json={
            "name": "Bad", "phone": "9876500000", "credential": "12"}).status_code, 400)
        # Imported party with no PIN can sign up/activate with a chosen PIN.
        activated = self.client.post("/api/mobile/signup", json={
            "name": "Asha", "phone": "9876543210", "credential": "5678"})
        self.assertEqual(activated.status_code, 200, activated.text)
        payload = activated.json()
        self.assertTrue(payload["activated_existing"])
        self.assertEqual(payload["customer"]["source"], "ghostbook")
        headers = {"Authorization": f"Bearer {payload['token']}"}
        board = self.client.get("/api/mobile/dashboard", headers=headers).json()
        self.assertEqual(board["amount_transferred_minor"], 250000)
        # PIN replaced the last-4 default; password alias works on login.
        self.assertEqual(self.client.post("/api/mobile/login", json={
            "phone": "9876543210", "credential": "3210"}).status_code, 401)
        login = self.client.post("/api/mobile/login", json={
            "phone": "9876543210", "password": "5678"})
        self.assertEqual(login.status_code, 200, login.text)
        self.assertEqual(self.client.post("/api/mobile/signup", json={
            "name": "Asha", "phone": "9876543210", "credential": "5678"}).status_code, 409)

    def test_seeded_demo_account_and_public_config(self):
        conn = db.connect(self.db_path)
        try:
            db.seed(conn, customers=2, loans_per_customer=1, rng_seed=3)
            info = mobile.ensure_demo_account(conn, phone="9000000001",
                                              credential="1234")
            self.assertEqual(info["phone"], "9000000001")
        finally:
            conn.close()
        login = self.client.post("/api/mobile/login", json={
            "phone": "9000000001", "credential": "1234"})
        self.assertEqual(login.status_code, 200, login.text)
        board = self.client.get(
            "/api/mobile/dashboard",
            headers={"Authorization": f"Bearer {login.json()['token']}"}).json()
        self.assertEqual(len(board["loans"]), 1)
        self.assertGreater(board["amount_transferred_minor"], 0)
        cfg = self.client.get("/api/config").json()
        self.assertEqual(cfg["mobile_signup"], "/api/mobile/signup")
        self.assertIsNone(cfg["demo_login"])

    def test_rebranded_pages_and_cli_import(self):
        index = self.client.get("/")
        self.assertEqual(index.status_code, 200)
        self.assertIn("LedgerBook (Business)", index.text)
        self.assertNotIn("Control Room", index.text)
        self.assertEqual(self.client.get("/openapi.json").json()["info"]["title"],
                         "LedgerBook (Business)")

        mobile = self.client.get("/mobile")
        self.assertEqual(mobile.status_code, 200)
        self.assertIn("LedgerBook (Khata)", mobile.text)
        self.assertIn("Amount transferred", mobile.text)
        self.assertIn("tick-circle", mobile.text)
        self.assertIn("/api/mobile/login", mobile.text)
        self.assertIn("/api/import/ghostbook", mobile.text)
        self.assertNotIn("GhostBook v2 APK", mobile.text)

        # LedgerBook mark + wordmark are explicit on every user surface.
        mark = self.client.get("/static/ledgerbook-mark.svg")
        self.assertEqual(mark.status_code, 200)
        self.assertIn("open ledger", mark.text)
        self.assertIn('viewBox="0 0 128 128"', mark.text)
        for page in (index, mobile):
            self.assertIn("ledgerbook-mark.svg", page.text)
            self.assertIn("brand-ledger", page.text)
            self.assertIn("brand-book", page.text)
        self.assertIn('data-view="users"', index.text)      # Business onboarding list
        self.assertIn('class="brand-mark"', index.text)     # large sidebar logo
        self.assertIn('class="login-mark"', mobile.text)    # large login logo
        self.assertIn('class="brand-mark"', mobile.text)    # app-bar logo
        self.assertNotIn("tick-mini", mobile.text)          # old small tick gone from login

        backup_file = Path(self.tmp.name) / "backup.json"
        backup_file.write_text(json.dumps(SAMPLE_GHOSTBOOK_BACKUP))
        cli_db = Path(self.tmp.name) / "cli.sqlite3"
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(cli_db), "import-ghostbook",
                                       str(backup_file)]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["loans"], 1)
        self.assertEqual(result["payments"], 1)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(cli_db), "mobile-users"]), 0)
        self.assertEqual(json.loads(out.getvalue())["count"], 2)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", str(cli_db), "status"]), 0)
        self.assertIn("last_phone_import", json.loads(out.getvalue()))


class GhostBook25Tests(unittest.TestCase):
    """Owner app rebuilt on the server ledger: parties, loans, reports, backup."""

    def setUp(self):
        from fastapi.testclient import TestClient
        from business.api import create_app

        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "gb25.sqlite3"
        self.app = create_app(str(self.db_path), start_worker=False)
        self.client = TestClient(self.app)
        conn = db.connect(self.db_path)
        try:
            clock.set_business_date(conn, TODAY)
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _db(self):
        return db.connect(self.db_path)

    def _party(self, **payload):
        payload.setdefault("name", "Asha Verma")
        response = self.client.post("/api/ghostbook/parties", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _loan(self, customer_id, **payload):
        body = {
            "customer_id": customer_id,
            "principal_minor": 1000000,
            "rate_type": "flat",
            "rate": 2,
            "rate_unit": "month",
            "freq": "monthly",
            "count": 2,
            "loan_date": "2026-12-01",
            "start_date": "2026-12-16",
        }
        body.update(payload)
        response = self.client.post("/api/ghostbook/loans", json=body)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_owner_pages_and_config(self):
        for path in ("/ghostbook", "/owner"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, path)
            self.assertIn("/static/ghostbook25.css", page.text)
            self.assertIn("/static/ghostbook25.js", page.text)
            self.assertIn("ledgerbook-mark.svg", page.text)
        self.assertEqual(self.client.get("/static/ghostbook25.css").status_code, 200)
        self.assertEqual(self.client.get("/static/ghostbook25.js").status_code, 200)
        config = self.client.get("/api/config").json()
        self.assertEqual(config["ghostbook_owner_app"], "/ghostbook")
        self.assertEqual(config["ghostbook_api"], "/api/ghostbook")
        # Existing customer and control-room surfaces remain intact.
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/mobile").status_code, 200)
        self.assertEqual(self.client.get("/device/abc").status_code, 200)

    def test_party_khata_crud_and_delete_cascade(self):
        dashboard = self.client.get("/api/ghostbook/dashboard").json()
        self.assertTrue(dashboard["first_run"])
        self.assertEqual(dashboard["business"], "My Business")

        asha = self._party(phone="98765 43210", opening_minor=150000,
                           date="2026-12-10")
        party_id = asha["id"]
        self.assertEqual(asha["balance_minor"], 150000)
        self.assertEqual(asha["party"]["balance_label"], "You'll get")
        self.assertEqual(asha["party"]["balance_class"], "get")
        self.assertEqual(len(asha["entries"]), 1)
        opening = asha["entries"][0]
        self.assertEqual(opening["kind"], "gave")
        self.assertEqual(opening["amount_minor"], 150000)
        self.assertEqual(opening["note"], "Opening balance")
        self.assertEqual(opening["date"], "2026-12-10")
        self.assertIn("Asha Verma", asha["message"])
        self.assertIn("1,500", asha["message"])
        self.assertIn("Opening balance", asha["statement"])
        conn = self._db()
        try:
            mobile_row = conn.execute(
                "SELECT * FROM mobile_users WHERE customer_id = ?", (party_id,)
            ).fetchone()
            self.assertIsNotNone(mobile_row)
            self.assertEqual(mobile_row["phone_normalized"], "919876543210")
        finally:
            conn.close()

        supplier = self._party(name="Ravi Traders", type="supplier",
                               opening_kind="got", opening_minor=50000)
        self.assertEqual(supplier["balance_minor"], -50000)
        self.assertEqual(supplier["party"]["balance_label"], "You'll give")
        self.assertEqual(supplier["party"]["balance_class"], "give")

        listing = self.client.get("/api/ghostbook/parties").json()
        self.assertEqual(listing["count"], 2)
        self.assertEqual(listing["summary"]["get_minor"], 150000)
        self.assertEqual(listing["summary"]["give_minor"], 50000)
        self.assertEqual(self.client.get(
            "/api/ghostbook/parties", params={"type": "supplier"}).json()["count"], 1)
        self.assertEqual(self.client.get(
            "/api/ghostbook/parties", params={"q": "asha"}).json()["count"], 1)
        self.assertEqual(self.client.get(
            "/api/ghostbook/parties", params={"type": "bad"}).status_code, 400)

        updated = self.client.patch(f"/api/ghostbook/parties/{party_id}", json={
            "name": "Asha V", "address": "MG Road", "phone": "",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["name"], "Asha V")
        self.assertEqual(updated.json()["phone"], "")
        self.assertEqual(updated.json()["address"], "MG Road")

        e1 = self.client.post(f"/api/ghostbook/parties/{party_id}/entries", json={
            "kind": "gave", "amount_minor": 20000, "note": "cash",
            "date": "2026-12-11",
        })
        self.assertEqual(e1.status_code, 201, e1.text)
        e1_id = e1.json()["id"]
        e2 = self.client.post(f"/api/ghostbook/parties/{party_id}/entries", json={
            "kind": "got", "amount_minor": 50000, "note": "repayment",
            "date": "2026-12-12",
        })
        self.assertEqual(e2.status_code, 201, e2.text)
        e2_id = e2.json()["id"]
        detail = self.client.get(f"/api/ghostbook/parties/{party_id}").json()
        self.assertEqual(detail["balance_minor"], 120000)
        self.assertEqual([e["id"] for e in detail["entries"]], [e2_id, e1_id, opening["id"]])
        self.assertEqual(detail["entries"][0]["running_balance_minor"], 120000)
        self.assertEqual(detail["entries"][1]["running_balance_minor"], 170000)
        self.assertEqual(detail["entries"][2]["running_balance_minor"], 150000)

        patched = self.client.patch(f"/api/ghostbook/entries/{e1_id}", json={
            "kind": "got", "amount_minor": 30000, "note": "adjusted",
            "date": "2026-12-13",
        })
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["amount_minor"], 30000)
        self.assertEqual(patched.json()["kind"], "got")
        detail = self.client.get(f"/api/ghostbook/parties/{party_id}").json()
        self.assertEqual(detail["balance_minor"], 70000)
        self.assertEqual(self.client.delete(
            f"/api/ghostbook/entries/{e1_id}").status_code, 200)
        detail = self.client.get(f"/api/ghostbook/parties/{party_id}").json()
        self.assertEqual(detail["balance_minor"], 100000)
        self.assertEqual(len(detail["entries"]), 2)

        self.assertEqual(self.client.post(
            f"/api/ghostbook/parties/{party_id}/entries",
            json={"kind": "gave", "amount_minor": 0}).status_code, 422)
        self.assertEqual(self.client.post(
            "/api/ghostbook/parties/99999/entries",
            json={"kind": "gave", "amount_minor": 1000}).status_code, 404)
        self.assertEqual(self.client.patch(
            "/api/ghostbook/entries/99999", json={"note": "x"}).status_code, 404)

        # Deleting a party removes loans, payments, khata, devices and outbox data.
        loan = self._loan(party_id)
        loan_id = loan["id"]
        pay = self.client.post(f"/api/ghostbook/loans/{loan_id}/payments", json={
            "amount_minor": 100000, "method": "Cash", "date": "2026-12-16",
        })
        self.assertEqual(pay.status_code, 200, pay.text)
        conn = self._db()
        try:
            inst_id = conn.execute(
                "SELECT id FROM installments WHERE loan_id = ? ORDER BY seq",
                (loan_id,),
            ).fetchone()["id"]
            nid = conn.execute(
                "INSERT INTO notifications (customer_id, installment_id, kind, channel,"
                " body, dedupe_key) VALUES (?, ?, 'due', 'local_inbox', 'hello', 'cascade-1')",
                (party_id, inst_id),
            ).lastrowid
            did = conn.execute(
                "INSERT INTO deliveries (notification_id, channel, state, next_attempt_at)"
                " VALUES (?, 'local_inbox', 'queued', '2026-12-16T00:00:00Z')",
                (nid,),
            ).lastrowid
            conn.execute(
                "INSERT INTO delivery_attempts (delivery_id, attempt_no, outcome, started_at)"
                " VALUES (?, 1, 'ok', '2026-12-16T00:00:00Z')", (did,)
            )
            conn.execute(
                "INSERT INTO device_inbox (delivery_id, customer_id, notification_id,"
                " body, kind) VALUES (?, ?, ?, 'hello', 'due')",
                (did, party_id, nid),
            )
            conn.execute(
                "INSERT INTO devices (customer_id, token) VALUES (?, 'pair-token-1')",
                (party_id,),
            )
            conn.execute(
                "INSERT INTO mobile_sessions (token, user_id, created_at)"
                " SELECT 'sess-1', id, '2026-12-16T00:00:00Z' FROM mobile_users"
                " WHERE customer_id = ?", (party_id,)
            )
            conn.commit()
        finally:
            conn.close()

        deleted = self.client.delete(f"/api/ghostbook/parties/{party_id}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(deleted.json()["loans_deleted"], 1)
        conn = self._db()
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS n FROM customers WHERE id = ?",
                (party_id,)).fetchone()["n"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS n FROM khata_entries WHERE customer_id = ?",
                (party_id,)).fetchone()["n"], 0)
            for table in ("loans", "installments", "payments",
                          "payment_allocations", "mobile_users",
                          "mobile_sessions", "devices", "device_inbox",
                          "notifications", "deliveries", "delivery_attempts"):
                self.assertEqual(
                    conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"], 0,
                    table,
                )
        finally:
            conn.close()
        self.assertEqual(self.client.get(
            f"/api/ghostbook/parties/{party_id}").status_code, 404)
        self.assertEqual(self.client.get(
            f"/api/ghostbook/loans/{loan_id}").status_code, 404)

    def test_loan_lifecycle_payments_charges_settlement_and_cascade(self):
        asha = self._party()
        cid = asha["id"]
        supplier = self._party(name="Vendor", type="supplier")

        self.assertEqual(self.client.post("/api/ghostbook/loans", json={
            "customer_id": 99999, "principal_minor": 100000, "count": 1,
            "start_date": "2026-12-16"}).status_code, 404)
        self.assertEqual(self.client.post("/api/ghostbook/loans", json={
            "customer_id": supplier["id"], "principal_minor": 100000, "count": 1,
            "start_date": "2026-12-16"}).status_code, 400)
        self.assertEqual(self.client.post("/api/ghostbook/loans", json={
            "customer_id": cid, "principal_minor": 100000, "count": 1,
            "loan_date": "2026-12-16", "start_date": "2026-12-10"}).status_code, 400)
        self.assertEqual(self.client.post("/api/ghostbook/loans", json={
            "customer_id": cid, "principal_minor": 100000, "count": 1,
            "fee_minor": 100000, "loan_date": "2026-12-16",
            "start_date": "2026-12-16"}).status_code, 400)
        self.assertEqual(self.client.post("/api/ghostbook/loans", json={
            "customer_id": cid, "principal_minor": 100000, "rate": 2000,
            "count": 1, "start_date": "2026-12-16"}).status_code, 400)
        self.assertEqual(self.client.post("/api/ghostbook/loans", json={
            "customer_id": cid, "principal_minor": 100000, "count": 0,
            "start_date": "2026-12-16"}).status_code, 422)

        loan = self._loan(
            cid, principal_minor=1000000, rate_type="flat", rate=2,
            rate_unit="month", freq="monthly", count=3,
            loan_date="2026-12-01", start_date="2026-12-16",
            fee_minor=5000, late_fee_minor=10000,
            guarantor_name="Ravi", guarantor_phone="98765 00000",
            collateral="Bike", notes="first loan",
        )
        loan_id = loan["id"]
        self.assertEqual(loan["first_due_date"], "2026-12-16")
        self.assertEqual(loan["last_due_date"], "2027-02-16")
        self.assertEqual(loan["total_minor"], 1060000)
        self.assertEqual(loan["total_interest_minor"], 60000)
        self.assertEqual(loan["payable_minor"], 1060000)
        self.assertEqual(loan["outstanding_minor"], 1060000)
        self.assertEqual(loan["due_today_minor"], 353300)
        self.assertEqual(loan["overdue_minor"], 0)
        self.assertEqual(loan["emi_minor"], 353300)
        self.assertEqual(loan["badge"], "Due today")
        self.assertEqual(loan["pct"], 0)
        self.assertEqual(loan["next"]["seq"], 1)
        self.assertEqual(loan["guarantor"]["name"], "Ravi")
        self.assertEqual(loan["collateral"], "Bike")
        self.assertEqual(loan["notes"], "first loan")
        self.assertIn("Asha Verma", loan["message"])
        self.assertEqual(len(loan["schedule"]), 3)
        self.assertEqual([r["amount_minor"] for r in loan["schedule"]],
                         [353300, 353300, 353400])
        self.assertEqual([r["interest_minor"] for r in loan["schedule"]],
                         [20000, 20000, 20000])
        self.assertEqual(sum(r["principal_minor"] for r in loan["schedule"]), 1000000)
        self.assertTrue(loan["schedule"][0]["state"] == "today")
        self.assertEqual(loan["settlement"]["outstanding_minor"], 1060000)
        self.assertEqual(loan["settlement"]["future_interest_minor"], 60000)
        self.assertEqual(loan["settlement"]["principal_only_minor"], 1000000)
        self.assertIn("Loan statement", loan["statement"])
        self.assertIn("Outstanding", loan["statement"])

        listing = self.client.get("/api/ghostbook/loans").json()
        self.assertEqual(listing["count"], 1)
        self.assertEqual(listing["counts"],
                         {"active": 1, "overdue": 0, "closed": 0, "all": 1})
        self.assertEqual(self.client.get(
            "/api/ghostbook/loans", params={"q": "asha"}).json()["count"], 1)
        self.assertEqual(self.client.get(
            "/api/ghostbook/loans", params={"q": "zzzz"}).json()["count"], 0)
        self.assertEqual(self.client.get(
            "/api/ghostbook/loans", params={"filter": "bad"}).status_code, 400)

        headers = {"Idempotency-Key": "gb-pay-1"}
        pay = self.client.post(f"/api/ghostbook/loans/{loan_id}/payments", json={
            "amount_minor": 200000, "method": "UPI", "date": "2026-12-16",
            "note": "part",
        }, headers=headers)
        self.assertEqual(pay.status_code, 200, pay.text)
        body = pay.json()
        payment_id = body["payment_id"]
        self.assertFalse(body["payment"]["idempotent_replay"])
        self.assertEqual(body["payment"]["paid_on"], "2026-12-16")
        self.assertEqual(body["loan"]["paid_minor"], 200000)
        self.assertEqual(body["loan"]["outstanding_minor"], 860000)
        self.assertEqual(body["loan"]["interest_collected_minor"], 11322)
        self.assertEqual(body["loan"]["schedule"][0]["paid_minor"], 200000)
        self.assertEqual(body["loan"]["schedule"][0]["left_minor"], 153300)
        self.assertIn("Asha Verma", body["receipt_message"])
        self.assertIn("2,000", body["receipt_message"])

        replay = self.client.post(f"/api/ghostbook/loans/{loan_id}/payments", json={
            "amount_minor": 200000, "method": "UPI", "date": "2026-12-16",
            "note": "part",
        }, headers=headers)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["payment_id"], payment_id)
        self.assertTrue(replay.json()["payment"]["idempotent_replay"])
        self.assertEqual(replay.json()["loan"]["paid_minor"], 200000)
        detail = self.client.get(f"/api/ghostbook/loans/{loan_id}").json()
        self.assertEqual(len(detail["payments"]), 1)
        receipt = self.client.get(f"/api/ghostbook/payments/{payment_id}/receipt")
        self.assertEqual(receipt.status_code, 200)
        self.assertIn("Asha Verma", receipt.json()["message"])
        self.assertEqual(receipt.json()["loan"]["id"], loan_id)

        over = self.client.post(f"/api/ghostbook/loans/{loan_id}/payments", json={
            "amount_minor": 9999999, "method": "Cash", "date": "2026-12-16",
        })
        self.assertEqual(over.status_code, 400)
        self.assertEqual(self.client.post(
            f"/api/ghostbook/loans/{loan_id}/payments",
            json={"amount_minor": 0}).status_code, 422)
        self.assertEqual(self.client.post(
            "/api/ghostbook/loans/99999/payments",
            json={"amount_minor": 1000}).status_code, 404)

        final = self.client.post(f"/api/ghostbook/loans/{loan_id}/payments", json={
            "amount_minor": 860000, "method": "Bank", "date": "2026-12-16",
        })
        self.assertEqual(final.status_code, 200, final.text)
        final_id = final.json()["payment_id"]
        self.assertEqual(final.json()["loan"]["status"], "closed")
        self.assertEqual(final.json()["loan"]["closed_on"], "2026-12-16")
        self.assertEqual(final.json()["loan"]["outstanding_minor"], 0)
        self.assertEqual(final.json()["loan"]["pct"], 100)
        self.assertEqual(final.json()["loan"]["badge"], "Closed")
        self.assertTrue(all(r["state"] == "paid"
                            for r in final.json()["loan"]["schedule"]))
        self.assertEqual(self.client.get(
            "/api/ghostbook/loans", params={"filter": "closed"}).json()["count"], 1)
        self.assertEqual(self.client.get(
            "/api/ghostbook/loans", params={"filter": "active"}).json()["count"], 0)
        self.assertEqual(self.client.post(
            f"/api/ghostbook/loans/{loan_id}/payments",
            json={"amount_minor": 100, "date": "2026-12-16"}).status_code, 400)
        self.assertEqual(self.client.post(
            f"/api/ghostbook/loans/{loan_id}/charges",
            json={"amount_minor": 100}).status_code, 400)

        # Deleting a payment re-syncs the loan back to active.
        reopened_by_delete = self.client.delete(f"/api/ghostbook/payments/{final_id}")
        self.assertEqual(reopened_by_delete.status_code, 200, reopened_by_delete.text)
        self.assertEqual(reopened_by_delete.json()["status"], "active")
        self.assertIsNone(reopened_by_delete.json()["closed_on"])
        self.assertEqual(reopened_by_delete.json()["paid_minor"], 200000)
        self.assertEqual(reopened_by_delete.json()["outstanding_minor"], 860000)

        charge = self.client.post(f"/api/ghostbook/loans/{loan_id}/charges", json={
            "amount_minor": 5000, "note": "Late fee", "date": "2026-12-16",
        })
        self.assertEqual(charge.status_code, 200, charge.text)
        charge_id = charge.json()["charge_id"]
        charged = self.client.get(f"/api/ghostbook/loans/{loan_id}").json()
        self.assertEqual(charged["charges_minor"], 5000)
        self.assertEqual(charged["charges_due_minor"], 5000)
        self.assertEqual(charged["outstanding_minor"], 865000)
        self.assertEqual(charged["charges"][0]["note"], "Late fee")
        removed = self.client.delete(f"/api/ghostbook/charges/{charge_id}")
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json()["charges_minor"], 0)
        self.assertEqual(removed.json()["outstanding_minor"], 860000)

        patched = self.client.patch(f"/api/ghostbook/loans/{loan_id}", json={
            "late_fee_minor": 15000, "guarantor_name": "Suresh",
            "guarantor_phone": "9000000000", "collateral": "",
            "notes": "updated",
        })
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["late_fee_minor"], 15000)
        self.assertEqual(patched.json()["guarantor"]["name"], "Suresh")
        self.assertEqual(patched.json()["collateral"], "")
        self.assertEqual(patched.json()["notes"], "updated")
        cleared = self.client.patch(f"/api/ghostbook/loans/{loan_id}", json={
            "guarantor": None,
        })
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["guarantor"])

        # Settlement with a waiver, reopen, then full settlement.
        settle_loan = self._loan(cid, loan_date="2026-12-01",
                                 start_date="2026-12-16", count=2)
        sid = settle_loan["id"]
        self.assertEqual(settle_loan["settlement"]["outstanding_minor"], 1040000)
        self.assertEqual(settle_loan["settlement"]["future_interest_minor"], 40000)
        self.assertEqual(settle_loan["settlement"]["principal_only_minor"], 1000000)
        settled = self.client.post(f"/api/ghostbook/loans/{sid}/settle", json={
            "amount_minor": 900000, "method": "Cash", "date": "2026-12-16",
            "note": "settle",
        })
        self.assertEqual(settled.status_code, 200, settled.text)
        sbody = settled.json()
        self.assertEqual(sbody["settlement"], {
            "outstanding_before_minor": 1040000,
            "future_interest_minor": 40000,
            "principal_only_minor": 1000000,
            "amount_received_minor": 900000,
            "waived_minor": 140000,
            "date": "2026-12-16",
        })
        self.assertEqual(sbody["loan"]["status"], "closed")
        self.assertEqual(sbody["loan"]["waived_minor"], 140000)
        self.assertEqual(sbody["loan"]["closed_on"], "2026-12-16")
        self.assertIn("settle", sbody["receipt_message"])
        settle_payment_id = sbody["payment"]["payment_id"]
        self.assertEqual(self.client.post(
            f"/api/ghostbook/loans/{sid}/settle", json={}).status_code, 400)
        reopened = self.client.post(f"/api/ghostbook/loans/{sid}/reopen")
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json()["status"], "active")
        self.assertIsNone(reopened.json()["closed_on"])
        self.assertEqual(reopened.json()["waived_minor"], 0)
        self.assertEqual(reopened.json()["outstanding_minor"], 140000)
        self.assertEqual(self.client.delete(
            f"/api/ghostbook/payments/{settle_payment_id}").json()["outstanding_minor"],
            1040000)
        full = self.client.post(f"/api/ghostbook/loans/{sid}/settle", json={
            "date": "2026-12-16",
        })
        self.assertEqual(full.status_code, 200, full.text)
        self.assertEqual(full.json()["settlement"]["amount_received_minor"], 1040000)
        self.assertEqual(full.json()["settlement"]["waived_minor"], 0)
        self.assertEqual(full.json()["loan"]["status"], "closed")
        reopened_again = self.client.post(f"/api/ghostbook/loans/{sid}/reopen")
        self.assertEqual(reopened_again.status_code, 200, reopened_again.text)
        self.assertEqual(reopened_again.json()["status"], "active")
        self.assertEqual(self.client.post(
            f"/api/ghostbook/loans/{sid}/reopen").status_code, 400)

        # Deleting the first loan removes its installments/payments/charges.
        self.client.post(f"/api/ghostbook/loans/{loan_id}/charges", json={
            "amount_minor": 1000, "note": "Fee",
        })
        deleted = self.client.delete(f"/api/ghostbook/loans/{loan_id}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        conn = self._db()
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS n FROM loans WHERE id = ?",
                (loan_id,)).fetchone()["n"], 0)
            for table in ("installments", "loan_charges", "payments"):
                self.assertEqual(conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE loan_id = ?",
                    (loan_id,)).fetchone()["n"], 0, table)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) AS n FROM payment_allocations WHERE payment_id = ?",
                (payment_id,)).fetchone()["n"], 0)
        finally:
            conn.close()
        self.assertEqual(self.client.get(
            f"/api/ghostbook/loans/{loan_id}").status_code, 404)

        # Legacy imported rows without principal/interest breakdown are backfilled.
        legacy = self._loan(cid, loan_date="2026-12-01",
                            start_date="2026-12-16", count=2)
        conn = self._db()
        try:
            conn.execute(
                "UPDATE installments SET principal_minor = 0, interest_minor = 0"
                " WHERE loan_id = ?", (legacy["id"],)
            )
            conn.commit()
        finally:
            conn.close()
        backfilled = self.client.get(f"/api/ghostbook/loans/{legacy['id']}").json()
        self.assertEqual(sum(r["principal_minor"] for r in backfilled["schedule"]),
                         1000000)
        self.assertEqual(sum(r["interest_minor"] for r in backfilled["schedule"]),
                         40000)

    def test_dashboard_collections_reports_and_emi(self):
        empty = self.client.get("/api/ghostbook/dashboard").json()
        self.assertTrue(empty["first_run"])
        self.assertEqual(empty["active_loans"], 0)
        self.assertEqual(len(empty["months"]), 6)
        self.assertEqual(empty["months"][-1]["key"], "2026-12")

        ravi = self._party(name="Ravi", opening_minor=100000, date="2026-12-10")
        vendor = self._party(name="Vendor", type="supplier",
                             opening_kind="got", opening_minor=50000,
                             date="2026-12-10")

        # Loan 1: first due on 2026-12-10, six days overdue on 2026-12-16.
        loan1 = self._loan(
            ravi["id"], principal_minor=1000000, rate_type="flat", rate=12,
            rate_unit="year", freq="monthly", count=2,
            loan_date="2026-12-01", start_date="2026-12-10",
        )
        loan2 = self._loan(
            ravi["id"], principal_minor=500000, rate_type="none", rate=0,
            rate_unit="month", freq="monthly", count=1,
            loan_date="2026-12-16", start_date="2026-12-16",
        )
        loan3 = self._loan(
            ravi["id"], principal_minor=300000, rate_type="none", rate=0,
            rate_unit="month", freq="monthly", count=1,
            loan_date="2026-12-16", start_date="2026-12-20",
        )
        self.assertEqual(loan1["days_over"], 6)
        self.assertEqual(loan1["overdue_minor"], loan1["schedule"][0]["amount_minor"])
        self.assertEqual(loan2["due_today_minor"], 500000)

        board = self.client.get("/api/ghostbook/dashboard").json()
        self.assertFalse(board["first_run"])
        self.assertEqual(board["as_of"], "2026-12-16")
        self.assertEqual(board["active_loans"], 3)
        self.assertEqual(
            board["loans_outstanding_minor"],
            loan1["outstanding_minor"] + 500000 + 300000,
        )
        self.assertEqual(board["loans_overdue_minor"], loan1["overdue_minor"])
        self.assertEqual(board["due_today_minor"], 500000)
        self.assertEqual(board["khata_get_minor"], 100000)
        self.assertEqual(board["khata_give_minor"], 50000)
        self.assertEqual([i["id"] for i in board["overdue"]], [loan1["id"]])
        self.assertEqual([i["id"] for i in board["due_today"]], [loan2["id"]])
        self.assertEqual(board["months"][-1]["value_minor"], 0)

        paid = self.client.post(f"/api/ghostbook/loans/{loan1['id']}/payments", json={
            "amount_minor": 200000, "method": "UPI", "date": "2026-12-16",
        })
        self.assertEqual(paid.status_code, 200, paid.text)
        board = self.client.get("/api/ghostbook/dashboard").json()
        self.assertEqual(board["collected_month_minor"], 200000)
        self.assertEqual(board["months"][-1]["key"], "2026-12")
        self.assertEqual(board["months"][-1]["value_minor"], 200000)
        self.assertGreater(board["interest_earned_minor"], 0)

        collections = self.client.get("/api/ghostbook/collections",
                                      params={"days": 7}).json()
        self.assertEqual(collections["as_of"], "2026-12-16")
        self.assertEqual([i["id"] for i in collections["overdue"]], [loan1["id"]])
        loan1_now = self.client.get(f"/api/ghostbook/loans/{loan1['id']}").json()
        self.assertEqual(collections["overdue"][0]["amount_minor"],
                         loan1_now["overdue_minor"])
        self.assertEqual(loan1_now["overdue_minor"],
                         loan1["overdue_minor"] - 200000)
        self.assertEqual([i["id"] for i in collections["due_today"]], [loan2["id"]])
        self.assertEqual(collections["due_today"][0]["amount_minor"], 500000)
        self.assertEqual(len(collections["upcoming"]), 1)
        upcoming = collections["upcoming"][0]
        self.assertEqual(upcoming["loan_id"], loan3["id"])
        self.assertEqual(upcoming["amount_minor"], 300000)
        self.assertEqual(upcoming["due_date"], "2026-12-20")
        self.assertEqual(upcoming["relative_day"], "in 4 days")
        self.assertEqual(self.client.get(
            "/api/ghostbook/collections", params={"days": 0}).status_code, 422)

        report = self.client.get("/api/ghostbook/report",
                                 params={"range": "month", "type": "all"}).json()
        self.assertEqual(report["from"], "2026-12-01")
        self.assertEqual(report["to"], "2026-12-16")
        self.assertEqual(report["as_of"], "2026-12-16")
        self.assertEqual(report["loans"]["lent_minor"], 1800000)
        self.assertEqual(report["loans"]["loans_count"], 3)
        self.assertEqual(report["loans"]["collected_minor"], 200000)
        self.assertGreater(report["loans"]["interest_approx_minor"], 0)
        self.assertEqual(report["loans"]["waived_minor"], 0)
        self.assertEqual(report["khata"], {"gave_minor": 100000, "got_minor": 50000})
        self.assertEqual(len(report["transactions"]["payments"]), 1)
        self.assertEqual(len(report["transactions"]["entries"]), 2)
        self.assertEqual(report["transactions"]["count"], 3)
        self.assertIn("LOANS", report["summary_text"])
        self.assertIn("KHATA", report["summary_text"])
        self.assertIn("18,000", report["summary_text"])

        supplier_report = self.client.get("/api/ghostbook/report", params={
            "range": "month", "type": "supplier"}).json()
        self.assertEqual(supplier_report["khata"], {"gave_minor": 0, "got_minor": 50000})
        self.assertEqual(len(supplier_report["transactions"]["entries"]), 1)
        self.assertEqual(
            supplier_report["transactions"]["entries"][0]["party_name"], "Vendor")

        custom = self.client.get("/api/ghostbook/report", params={
            "range": "custom", "date_from": "2026-12-10", "date_to": "2026-12-10",
        }).json()
        self.assertEqual(custom["loans"]["loans_count"], 0)
        self.assertEqual(custom["loans"]["collected_minor"], 0)
        self.assertEqual(custom["khata"]["gave_minor"], 100000)
        self.assertEqual(custom["khata"]["got_minor"], 50000)
        self.assertEqual(custom["transactions"]["count"], 2)

        self.assertEqual(self.client.get(
            "/api/ghostbook/report", params={"range": "bad"}).status_code, 400)
        self.assertEqual(self.client.get("/api/ghostbook/report", params={
            "range": "custom", "date_from": "2026-12-16",
            "date_to": "2026-12-10"}).status_code, 400)
        self.assertEqual(self.client.get(
            "/api/ghostbook/report", params={"type": "bad"}).status_code, 400)

        emi = self.client.post("/api/ghostbook/emi", json={
            "principal_minor": 1000000, "rate_type": "flat", "rate": 2,
            "rate_unit": "month", "freq": "monthly", "count": 12,
            "start_date": "2026-12-16",
        })
        self.assertEqual(emi.status_code, 200, emi.text)
        e = emi.json()
        self.assertEqual(e["total_interest_minor"], 240000)
        self.assertEqual(e["total_payable_minor"], 1240000)
        self.assertEqual(len(e["schedule"]), 12)
        self.assertEqual(sum(r["amount_minor"] for r in e["schedule"]), 1240000)
        self.assertEqual(e["emi_minor"], e["schedule"][0]["amount_minor"])
        self.assertEqual(e["last_instalment_minor"], e["schedule"][-1]["amount_minor"])
        self.assertGreater(e["flat_to_reducing_annual_pct"], 0)

        reducing = self.client.post("/api/ghostbook/emi", json={
            "principal_minor": 1000000, "rate_type": "reducing", "rate": 12,
            "rate_unit": "year", "freq": "monthly", "count": 12,
            "start_date": "2026-12-16",
        })
        self.assertEqual(reducing.status_code, 200, reducing.text)
        r = reducing.json()
        self.assertIsNone(r["flat_to_reducing_annual_pct"])
        self.assertEqual(r["total_interest_minor"], sum(
            row["interest_minor"] for row in r["schedule"]))
        self.assertGreater(r["total_payable_minor"], 1000000)
        self.assertLess(r["total_interest_minor"], 240000)

        none = self.client.post("/api/ghostbook/emi", json={
            "principal_minor": 500000, "rate_type": "none", "count": 1,
            "start_date": "2026-12-16",
        }).json()
        self.assertEqual(none["total_interest_minor"], 0)
        self.assertEqual(none["total_payable_minor"], 500000)

        daily = self.client.post("/api/ghostbook/emi", json={
            "principal_minor": 500000, "rate_type": "flat", "rate": 1,
            "rate_unit": "month", "freq": "daily", "count": 5,
            "start_date": "2026-12-18", "skip_sundays": True,
        }).json()
        self.assertTrue(all(
            date.fromisoformat(row["due_date"]).weekday() != 6
            for row in daily["schedule"]
        ))
        self.assertEqual(self.client.post("/api/ghostbook/emi", json={
            "principal_minor": 100000, "count": 0}).status_code, 422)
        self.assertEqual(self.client.post("/api/ghostbook/emi", json={
            "principal_minor": 100000, "count": 2,
            "start_date": "not-a-date"}).status_code, 400)

    def test_settings_pin_backup_restore_merge_import_csv_and_wipe(self):
        settings = self.client.get("/api/ghostbook/settings").json()
        self.assertEqual(settings["business"], "My Business")
        self.assertFalse(settings["has_pin"])
        self.assertEqual(settings["methods"], ["Cash", "UPI", "Bank", "Cheque"])
        self.assertNotIn("pin_hash", settings)
        self.assertNotIn("ghostbook25_pin_hash", settings)

        updated = self.client.post("/api/ghostbook/settings", json={
            "business": "Sharma Kirana", "upi": "sharma@upi",
            "remind": False, "remindAt": "08:30",
            "tplLoan": "Hi {name}, loan {amount}",
            "tplKhata": "Hi {name}, balance {balance}",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["business"], "Sharma Kirana")
        self.assertEqual(updated.json()["upi"], "sharma@upi")
        self.assertFalse(updated.json()["remind"])
        self.assertEqual(updated.json()["remindAt"], "08:30")
        self.assertEqual(self.client.post(
            "/api/ghostbook/settings", json={"remindAt": "25:00"}).status_code, 400)

        self.assertEqual(self.client.post(
            "/api/ghostbook/pin", json={"pin": "123"}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/ghostbook/pin", json={"pin": "abcd"}).status_code, 400)
        pin_set = self.client.post("/api/ghostbook/pin", json={"pin": "2468"})
        self.assertEqual(pin_set.status_code, 200, pin_set.text)
        self.assertTrue(pin_set.json()["has_pin"])
        self.assertNotIn("2468", json.dumps(pin_set.json()))
        self.assertNotIn("pin_hash", json.dumps(pin_set.json()))
        conn = self._db()
        try:
            stored_pin = clock.get_setting(conn, "ghostbook25_pin_hash")
        finally:
            conn.close()
        self.assertEqual(stored_pin, hashlib.sha256(b"ghostbook:2468").hexdigest())
        self.assertEqual(self.client.post(
            "/api/ghostbook/pin/verify", json={"pin": "0000"}).status_code, 401)
        self.assertEqual(self.client.post(
            "/api/ghostbook/pin/verify", json={"pin": "2468"}).status_code, 200)
        removed = self.client.delete("/api/ghostbook/pin")
        self.assertEqual(removed.status_code, 200)
        self.assertFalse(removed.json()["has_pin"])
        self.assertEqual(self.client.post(
            "/api/ghostbook/pin/verify", json={"pin": "0000"}).status_code, 200)
        self.client.post("/api/ghostbook/pin", json={"pin": "1357"})

        ravi = self._party(name="Ravi Kumar", phone="98765 43210",
                           opening_minor=100000, date="2026-12-10")
        self.client.post(f"/api/ghostbook/parties/{ravi['id']}/entries", json={
            "kind": "got", "amount_minor": 25000, "note": "part payment",
            "date": "2026-12-12",
        })
        loan = self._loan(ravi["id"], principal_minor=1000000,
                          loan_date="2026-12-01", start_date="2026-12-16",
                          count=2)
        payment = self.client.post(f"/api/ghostbook/loans/{loan['id']}/payments", json={
            "amount_minor": 100000, "method": "UPI", "date": "2026-12-16",
        })
        self.assertEqual(payment.status_code, 200, payment.text)
        charge = self.client.post(f"/api/ghostbook/loans/{loan['id']}/charges", json={
            "amount_minor": 1000, "note": "Late fee", "date": "2026-12-16",
        })
        self.assertEqual(charge.status_code, 200, charge.text)

        backup_resp = self.client.get("/api/ghostbook/backup")
        self.assertEqual(backup_resp.status_code, 200)
        self.assertIn("attachment; filename=\"GhostBook-backup-2026-12-16.json\"",
                      backup_resp.headers["content-disposition"])
        backup = backup_resp.json()
        self.assertEqual(backup["app"], "GhostBook")
        self.assertEqual(backup["version"], 2)
        self.assertEqual(backup["data"]["business"], "Sharma Kirana")
        self.assertIsNone(backup["data"]["pin"])
        self.assertEqual(len(backup["data"]["parties"]), 1)
        self.assertEqual(len(backup["data"]["entries"]), 2)
        self.assertEqual(len(backup["data"]["loans"]), 1)
        self.assertEqual(len(backup["data"]["loans"][0]["payments"]), 1)
        self.assertEqual(len(backup["data"]["loans"][0]["charges"]), 1)
        self.assertEqual(backup["data"]["settings"]["upi"], "sharma@upi")
        self.assertNotIn(stored_pin, backup_resp.text)
        self.assertNotIn("ghostbook25_pin_hash", backup_resp.text)

        self.assertEqual(self.client.post(
            "/api/ghostbook/restore", content=b"").status_code, 400)
        self.assertEqual(self.client.post(
            "/api/ghostbook/restore", content=b"{bad").status_code, 400)
        self.assertEqual(self.client.post(
            "/api/ghostbook/restore", json={"app": "Other", "version": 2}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/ghostbook/restore", params={"mode": "bad"},
            json=backup).status_code, 400)

        extra = self._party(name="Extra Person")
        restore = dict(backup)
        restore["data"] = dict(backup["data"], business="Restored Shop")
        restored = self.client.post("/api/ghostbook/restore",
                                    params={"mode": "replace"}, json=restore)
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["restore_mode"], "replace")
        parties = self.client.get("/api/ghostbook/parties").json()
        self.assertEqual(parties["count"], 1)
        self.assertEqual(parties["rows"][0]["name"], "Ravi Kumar")
        self.assertEqual(self.client.get(
            f"/api/ghostbook/parties/{extra['id']}").status_code, 404)
        restored_settings = self.client.get("/api/ghostbook/settings").json()
        self.assertEqual(restored_settings["business"], "Restored Shop")
        self.assertEqual(restored_settings["upi"], "sharma@upi")
        self.assertFalse(restored_settings["remind"])
        self.assertEqual(restored_settings["remindAt"], "08:30")
        self.assertFalse(restored_settings["has_pin"])  # backup never carries a PIN
        loans_after = self.client.get("/api/ghostbook/loans").json()
        self.assertEqual(loans_after["count"], 1)
        restored_loan = loans_after["rows"][0]
        self.assertEqual(restored_loan["paid_minor"], 100000)
        self.assertEqual(restored_loan["charges_minor"], 1000)
        detail = self.client.get(f"/api/ghostbook/loans/{restored_loan['id']}").json()
        self.assertEqual(len(detail["payments"]), 1)
        self.assertEqual(detail["payments"][0]["method"], "UPI")
        self.assertEqual(len(detail["schedule"]), 2)

        # Merge keeps local-only parties and idempotently ignores existing rows.
        keep = self._party(name="Merge Keep")
        same_merge = self.client.post("/api/ghostbook/restore",
                                      params={"mode": "merge"}, json=backup)
        self.assertEqual(same_merge.status_code, 200, same_merge.text)
        parties = self.client.get("/api/ghostbook/parties").json()
        self.assertEqual(parties["count"], 2)
        self.assertEqual({p["name"] for p in parties["rows"]},
                         {"Ravi Kumar", "Merge Keep"})

        merge_payload = {
            "app": "GhostBook", "version": 2,
            "exported": "2026-12-16T10:00:00.000Z",
            "data": {
                "business": "Ignore On Merge",
                "parties": [{"id": "pmerge", "name": "New Merge Party",
                             "phone": "90000 00123", "type": "customer"}],
                "entries": [{"id": "emerge", "pid": "pmerge", "kind": "gave",
                             "amount": 40000, "note": "opening",
                             "date": "2026-12-14"}],
                "loans": [],
            },
        }
        merged = self.client.post("/api/ghostbook/restore",
                                  params={"mode": "merge"}, json=merge_payload)
        self.assertEqual(merged.status_code, 200, merged.text)
        parties = self.client.get("/api/ghostbook/parties").json()
        self.assertEqual(parties["count"], 3)
        self.assertIn("New Merge Party", {p["name"] for p in parties["rows"]})
        self.assertEqual(parties["summary"]["get_minor"], 115000)
        self.assertEqual(self.client.get(
            "/api/ghostbook/settings").json()["business"], "Restored Shop")

        lenddesk = {"loans": [
            {"id": "ld1", "name": "Meena Devi", "phone": "90000 11122",
             "principal": 10000, "rate": 2, "months": 2,
             "firstDue": "2026-12-16", "notes": "old book",
             "payments": [{"amount": 5200, "date": "2026-12-16",
                           "method": "Not specified"}]},
            {"id": "ld2", "name": "Ravi Alias", "phone": "09876543210",
             "principal": 5000, "rate": 0, "months": 1,
             "firstDue": "2026-12-16"},
            {"id": "ldbad", "name": "Bad Loan", "phone": "90000009999",
             "principal": 5000, "rate": 2, "months": "abc",
             "firstDue": "2026-12-16"},
        ]}
        imported = self.client.post("/api/ghostbook/restore", json=lenddesk)
        self.assertEqual(imported.status_code, 200, imported.text)
        ibody = imported.json()
        self.assertEqual(ibody["source"], "lenddesk")
        self.assertEqual(ibody["added"], 2)
        self.assertEqual(ibody["skipped"], 1)
        self.assertEqual(len(ibody["loan_ids"]), 2)
        parties = self.client.get("/api/ghostbook/parties").json()
        self.assertEqual(parties["count"], 4)  # Meena added, Ravi reused
        meena = self.client.get("/api/ghostbook/loans",
                                params={"q": "Meena"}).json()["rows"][0]
        self.assertEqual(meena["principal_minor"], 1000000)
        self.assertEqual(meena["rate_type"], "flat")
        self.assertEqual(meena["rate"], 2)
        self.assertEqual(meena["rate_unit"], "month")
        self.assertEqual(meena["count"], 2)
        self.assertEqual(meena["loan_date"], "2026-11-16")
        self.assertEqual(meena["first_due_date"], "2026-12-16")
        self.assertEqual(meena["paid_minor"], 520000)
        self.assertEqual(meena["outstanding_minor"], 520000)
        meena_detail = self.client.get(
            f"/api/ghostbook/loans/{meena['id']}").json()
        self.assertEqual(len(meena_detail["payments"]), 1)
        self.assertEqual(meena_detail["payments"][0]["method"], "Cash")
        self.assertEqual(meena_detail["payments"][0]["date"], "2026-12-16")
        self.assertEqual(meena_detail["payments"][0]["amount_minor"], 520000)
        conn = self._db()
        try:
            meta = json.loads(conn.execute(
                "SELECT gb_meta_json FROM loans WHERE id = ?", (meena["id"],)
            ).fetchone()["gb_meta_json"])
            self.assertEqual(meta["srcId"], "ld1")
        finally:
            conn.close()
        ravi_detail = self.client.get(
            f"/api/ghostbook/parties/{ravi['id']}").json()
        # Restored loan plus the LendDesk loan attached by phone number.
        self.assertEqual(len(ravi_detail["loans"]), 2)
        again_ld = self.client.post("/api/ghostbook/restore", json=lenddesk)
        self.assertEqual(again_ld.status_code, 200, again_ld.text)
        self.assertEqual(again_ld.json()["added"], 0)
        self.assertEqual(again_ld.json()["skipped"], 3)
        self.assertEqual(again_ld.json()["loan_ids"], [])

        loans_csv = self.client.get("/api/ghostbook/export.csv",
                                    params={"kind": "loans"})
        self.assertEqual(loans_csv.status_code, 200)
        self.assertIn("text/csv", loans_csv.headers["content-type"])
        self.assertIn("GhostBook-loans-2026-12-16.csv",
                      loans_csv.headers["content-disposition"])
        self.assertTrue(loans_csv.text.lstrip("\ufeff").startswith('"Borrower","Phone"'))
        self.assertIn("Ravi Kumar", loans_csv.text)
        self.assertIn("Meena Devi", loans_csv.text)
        payments_csv = self.client.get("/api/ghostbook/export.csv",
                                       params={"kind": "payments"}).text
        self.assertTrue(payments_csv.lstrip("\ufeff").startswith('"Date","Borrower"'))
        self.assertIn("UPI", payments_csv)
        khata_csv = self.client.get("/api/ghostbook/export.csv",
                                    params={"kind": "khata"}).text
        self.assertTrue(khata_csv.lstrip("\ufeff").startswith('"Date","Name"'))
        self.assertIn("New Merge Party", khata_csv)
        self.assertEqual(self.client.get(
            "/api/ghostbook/export.csv", params={"kind": "bad"}).status_code, 400)

        wiped = self.client.post("/api/ghostbook/wipe")
        self.assertEqual(wiped.status_code, 200, wiped.text)
        self.assertTrue(wiped.json()["deleted"])
        self.assertGreater(wiped.json()["counts"]["customers"], 0)
        empty = self.client.get("/api/ghostbook/dashboard").json()
        self.assertTrue(empty["first_run"])
        self.assertEqual(empty["active_loans"], 0)
        self.assertEqual(self.client.get("/api/ghostbook/parties").json()["count"], 0)
        self.assertEqual(self.client.get("/api/ghostbook/loans",
                                         params={"filter": "all"}).json()["count"], 0)
        kept = self.client.get("/api/ghostbook/settings").json()
        self.assertEqual(kept["business"], "Restored Shop")
        self.assertEqual(kept["upi"], "sharma@upi")


if __name__ == "__main__":
    unittest.main()
