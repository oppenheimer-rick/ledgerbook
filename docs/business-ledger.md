# LedgerBook (Business) — money ledger, reminder outbox and proposal-only agent

A visually inspectable money-ledger / payment-due prototype built as an
extension of `core/generic_loop.py`. The control room is a local web app
(minimal, low-saturation Omarchy-inspired shell) plus CLI commands and a REPL
`/ledger` entry point. Every arrow is an explicit contract boundary:

```
control room / CLI / simulated phone
        │  typed HTTP commands + read-only queries
        ▼
   business/api.py  (FastAPI :8100)
        │
        ├── business/service.py     deterministic ledger rules + payment transactions
        ├── business/notify.py      reminder preview + deduped scan → notifications + deliveries
        ├── business/proposals.py   agent actions gated behind human approval
        └── business/worker.py      outbox claim / revalidate / retry / deliver
                │
                ▼
        business/channels.py        ChannelAdapter protocol
                └── LocalInboxAdapter → device_inbox (simulated phones)
        │
        ▼
   SQLite (one book: ledger + outbox + proposals + agent trace + events)

   business/agent.py + tools.py + scripted_llm.py
        │  prompt + tool schemas/handlers → existing GenericAgentLoop
        └── read tools + propose_* tools only (no direct money/send mutation)
```

There is no new ReAct machinery: the agent integration is a domain system
prompt, a small tool set and a recording renderer around the existing
`GenericAgentLoop`. The **scripted model** (`business/scripted_llm.py`) drives
that real loop by default so demos and tests are deterministic and never touch
the shared local model server. A live local LLM is opt-in.

## What is in the book

| Module | Responsibility |
|---|---|
| `business/money.py` | Exact money: integer minor units (paise), `Decimal` at boundaries, EMI in minor units, rate bps conversion |
| `business/clock.py` | UTC wall-clock timestamps (`…Z`), configured timezone/business date (real local date or demo override), day-before reminder trigger calculation, schedule settings and data-freshness metadata |
| `business/db.py` | v5 normalized schema, WAL/busy timeout, v1→v2→v3→v4→v5 in-place migration (v5 adds `loans.closed_on`, instalment principal/interest breakdown, `payments.paid_on`), synthetic seed, CSV/real-data import with timestamped events, devices, khata/provenance/backup/mobile tables |
| `business/schedule.py` | Shared GhostBook-compatible EMI/instalment math: flat/reducing/none rates, month/year units, monthly/weekly/daily schedules, skip-Sundays, principal/interest breakdown and flat-to-reducing annual equivalent |
| `business/ghostbook.py` | GhostBook 2.5 owner-domain rules: business settings/PIN lock, parties & khata entries, loans, derived FIFO state, payments/charges, settle/waive/reopen, collections, reports, EMI calculator, messages/statements, backup/restore, LendDesk import, CSV export, wipe |
| `business/phone.py` | Shared phone normalisation (`98765 43210` / `098765…` → `91…`) for import dedupe and Khata login |
| `business/importer.py` | Idempotent GhostBook v2 backup importer: validation, raw snapshot, party/loan/instalment/payment/khata/charge mapping, provenance, event, freshness |
| `business/mobile.py` | LedgerBook (Khata) signup/login, bearer sessions, operator-set PINs, demo-account provisioning and the signed-in read-only dashboard |
| `business/hosted.py` | Hosted/live-demo entry point (`python -m business.hosted`): env-driven port/DB, synthetic seed + ready demo login, optional demo controls |
| `business/Dockerfile`, `business/requirements.txt`, `render.yaml` | Minimal container image and Render blueprint for a free-tier web demo |
| `business/service.py` | Derived balances/state, grace rules, due lists, customer ledger, FIFO idempotent payments, unapplied credit, read-only SQL guard |
| `business/notify.py` | Reminder preview, manual or scheduled (trigger-time) queueing, dedupe per instalment/kind/trigger day/channel, atomic notification + delivery queueing |
| `business/worker.py` | Atomic claim when `next_attempt_at` arrives, settle-before-send revalidation, retry with backoff, dead letter, cancellation, auto-scheduling of day-before reminders, background loop |
| `business/channels.py` | `ChannelAdapter`/`Receipt` seam, `LocalInboxAdapter` (idempotent on `delivery_id`), and `whatsapp_url()` click-to-chat handoff builder |
| `business/proposals.py` | Create/list/reject/approve proposals; approval revalidates and executes via the same service functions |
| `business/tools.py` | Tool schemas/handlers: summary, due, customer ledger, safe SELECT, `propose_reminder_campaign`, `propose_payment` |
| `business/agent.py` | Business prompt + `GenericAgentLoop` wiring |
| `business/agent_runtime.py` | Persisted agent runs, recording renderer → `agent_steps`, final message and loop trace |
| `business/scripted_llm.py` | Deterministic `llm_call` implementation compatible with the real loop |
| `business/inspector.py` | Allowlisted read-only schema/row explorer for the Book view |
| `business/events.py` | Local append-only `domain_events` audit trail behind the live pipeline/SSE view |
| `business/api.py` | FastAPI routes, background worker lifespan, SSE, static control room and device page |
| `business/ops.py` | Deterministic dashboard/seed/notify/debtor helpers shared by REPL and CLI |
| `business/cli.py` | `python -m business …` |
| `business/web/` | `index.html`, `styles.css`, `app.js` LedgerBook (Business) control room; `device.html`, `device.js` standalone simulated phone; `ghostbook.html` restyled LedgerBook (Khata) mobile app with login, dashboard, khata/loans views and backup upload; `ghostbook25.html/css/js` GhostBook 2.5 mobile-first business-owner app (dark owner theme, async `/api/ghostbook/*` calls, hash router, sheets/dialogs, PIN keypad lock); `ledgerbook-mark.svg` the shared open-ledger-with-verified-check logo used on every surface (sidebar, mobile brand bar, login hero, app bar, device pages, favicons) |
| `docs/hosting-free.md` | Free-only hosting: LAN demo, Cloudflare Quick Tunnel, Render free blueprint, Hugging Face Spaces Docker |

## Money and ledger rules

- **Exact money.** Stored as `INTEGER` minor units. Float/string input is
  converted once at the boundary with `Decimal` and `ROUND_HALF_UP`. No ledger
  arithmetic uses binary floats.
- **Derived state, no mutable status column.** An instalment's balance is
  `amount_minor − SUM(allocations)` and its state is computed from the business
  date on every read:

  | State | Meaning |
  |---|---|
  | `paid` | balance is zero |
  | `overdue` | balance > 0 and more than 3 days past due |
  | `grace` | balance > 0, past due but inside the 3-day grace period |
  | `due` | balance > 0 and due today or inside the requested horizon |
  | `upcoming` | balance > 0 and further out than the horizon |

- **Partial and FIFO payments.** Each payment is one transaction: insert the
  receipts row, allocate oldest-first across unpaid instalments, record
  allocations. Anything beyond the loan's outstanding stays as explicit
  `unapplied` credit rather than being silently dropped or forced onto a row.
- **Idempotency.** Payments accept an `Idempotency-Key` (CLI, HTTP, device and
  proposal keys). A replay returns the original payment and never allocates
  again. Manual reminder scans dedupe by
  `installment_id:kind:business_date:channel`; scheduled/scans dedupe by the
  **trigger date** (`installment_id:kind:trigger_date:channel`) so repeated
  worker ticks cannot schedule the same day-before reminder twice.
- **Real time vs. business date.** Every stored timestamp (`created_at`,
  `paid_at`, `delivered_at`, `scheduled_for`, events…) is generated as UTC
  ISO-8601 with a trailing `Z`. The business date used for due/overdue state is
  the real current date in the configured timezone (`meta.timezone`, default
  `Asia/Kolkata`, env `$LEDGER_TIMEZONE`). A demo can pin/advance
  `meta.business_date` for deterministic snapshots; `schedule --use-real-date`
  clears the override. The latest book change time is tracked in
  `meta.data_updated_at` / `data_updated_source` and exposed as `updated_at` /
  `last_updated_at` so the UI shows an accurate "updated" time.

## Reminders, outbox and simulated devices

A reminder is an **intent** (`notifications`), not a sent message. Queueing one
writes the intent and its `deliveries` row in the **same transaction**, with a
`reminder_runs` row and domain event. Delivery is a separate state machine:

```
queued → sending → delivered
              ├── failed → (backoff) → sending → … → dead
              └── cancelled  (instalment was settled before send)
```

- The worker claims one row under `BEGIN IMMEDIATE`, then **revalidates the
  balance**. Money wins: if the instalment was settled while the reminder sat
  in the outbox, the delivery is cancelled and an attempt with outcome
  `skipped` is recorded.
- Adapter failures are data, not crashes: every attempt is persisted; retries
  back off (`5s, 10s, 20s…` capped at 5 minutes) and stop in `dead` after
  `max_attempts`. Delivery is at-least-once; `device_inbox.delivery_id UNIQUE`
  makes the local adapter effectively exactly-once for visible bubbles.
- **Real-time-aware scheduling.** Reminder policy lives in `meta`:
  `timezone`, `reminder_lead_days` (default `1`), `reminder_send_time`
  (default `09:00` local) and `auto_schedule` (default on). For a due date `D`,
  the trigger is local `D − lead_days` at `reminder_send_time`, converted to
  UTC and stored in `deliveries.scheduled_for`; `next_attempt_at` gates the
  worker so the row waits until that instant (catching up immediately if the
  trigger is already past, e.g. after downtime or pinned demo date). Message
  text is built for the trigger day ("tomorrow" for a 1-day lead).
- `ensure_auto_scan()` runs on worker ticks (cheap; checked every few seconds)
  only when `auto_schedule` is enabled, covers the **upcoming** scope with a
  horizon wide enough for `lead_days`, schedules day-before triggers, and stays
  quiet when nothing new was queued. Overdue escalation remains deliberately
  explicit — an operator action or an approved agent proposal.
- Manual sends remain immediate by default (operator **Queue now**, API/CLI
  without `scheduled`). Passing `scheduled=true` / `notify --schedule` /
  **Schedule N** queues rows at their trigger time instead. Turning
  `auto_schedule` off switches the book to manual-only queueing while still
  honouring any rows already scheduled.
- The server lifespan starts a local worker thread (`worker_loop`, 0.25s
  interval for outbox delivery + auto-schedule checks). `POST /api/deliveries/drain`
  and `business.cli deliver` expose the same worker synchronously for scripts/tests.
- **Channel seam:** real SMS/WhatsApp/push is out of scope. A future adapter
  implements the same `send(delivery, notification, customer) -> Receipt`
  signature without touching ledger or worker rules. Seeded contacts are
  fictional (`@example.com`, `555-01xx`).
- **Practical WhatsApp handoff:** preview and notification API payloads include
  a `whatsapp_url` (`https://wa.me/<number>?text=<encoded message>`, or the
  contact chooser for fictional/short numbers). Real 10-digit numbers are
  expanded with the `91` country prefix, `+`/leading-zero formats are
  normalised, and numbers with fewer than 11 digits fall back to
  `https://wa.me/?text=…` so WhatsApp opens a contact chooser with the message
  pre-filled. The Inbox view exposes **WhatsApp** and **Copy** buttons per
  message; clicking WhatsApp in the control room was verified to land on the
  expected `api.whatsapp.com/send/?text=…&type=custom_url&app_absent=0`
  click-to-chat redirect with the message intact. Fully automated sending
  requires a WhatsApp Business account, approved message templates, opt-in
  consent and provider credentials (Meta Cloud API or a BSP such as Twilio)
  behind the same `ChannelAdapter` seam — this prototype deliberately does not
  send external traffic.
- **Seed data is optimistic on purpose:** the demo book starts near the end of
  its loans with a high repayment rate, so the home view shows recovered money
  prominently and only a manageable set of open instalments to follow up.

## Agent boundary: proposals, never direct action

The loop receives read tools (`ledger_summary`, `due_installments`,
`customer_ledger`, `ledger_sql`) and two proposal tools
(`propose_reminder_campaign`, `propose_payment`). There is **no tool** that
records money or sends a reminder. A proposal is stored as `pending` and changes
nothing else. Approval is a separate deterministic command that:

1. claims the pending proposal in a transaction,
2. re-reads the ledger as of the current business date,
3. executes through the same service/notify functions as the UI/CLI,
4. stores the result/error and marks the proposal executed/failed; a second
   decision is a conflict.

Agent runs are recorded as `agent_runs` + `agent_steps` by a renderer that
listens to the existing `GenericAgentLoop` events (`tool_call_queued`,
`tool_call_result`, `error`). The control room's Agent view shows the task,
trace, final grounded answer and proposal cards. The scripted model only reads
numbers from tool results; the final message states that a proposal is waiting
for approval, not that anything happened.

## Running it

All deterministic commands work offline; none require an LLM or model server.

```bash
# demo server + worker + seeded synthetic book + control room
venv/bin/python -m business demo
# or choose a fresh book/port without opening a browser
venv/bin/python -m business --db /tmp/book.sqlite3 demo --port 8100 --reset --no-open

# CLI core
venv/bin/python -m business seed --customers 10 --loans 2
venv/bin/python -m business status
venv/bin/python -m business due --days 7 --scope overdue
venv/bin/python -m business notify --days 7 --scope upcoming
venv/bin/python -m business notify --days 7 --schedule   # queue at day-before triggers
venv/bin/python -m business notify --days 7 --dry-run
venv/bin/python -m business schedule                     # show clock/timezone/auto policy
venv/bin/python -m business schedule --timezone Asia/Kolkata --lead-days 1 --send-time 09:00
venv/bin/python -m business schedule --manual            # manual sends only
venv/bin/python -m business schedule --auto --use-real-date
venv/bin/python -m business pay --loan 1 --amount 5000 --idempotency-key demo-1
venv/bin/python -m business deliver
venv/bin/python -m business advance 1
venv/bin/python -m business import-ghostbook ghostbook-backup.json
venv/bin/python -m business mobile-users
venv/bin/python -m business sql "SELECT COUNT(*) AS n FROM notifications"
venv/bin/python -m business serve --demo

# real GenericAgentLoop with scripted model (default); --live opts into local LLM
venv/bin/python -m business loop "Who is overdue, and prepare overdue reminders for them?"
venv/bin/python -m business loop "Who is overdue?" --live   # may be slow / unavailable
```

Open `http://127.0.0.1:8100/` for the control room:

- **Inbox (home)** — prominent **amount recovered** with recovery progress,
  **to be recovered**, automated-message counters, and a large inbox-style feed
  of messages ready to send plus sent/queued/retrying reminders. Each row has a
  **WhatsApp** deep-link handoff and **Copy** button. The sidebar shows the
  business date, a live ticker for the configured timezone clock, the active
  schedule summary, and the `+1 day` demo control; the inbox footer shows the
  book's last-updated timestamp.
- **Collections** — scope/horizon collection queue with outstanding balances,
  a **Real-time delivery schedule** card (timezone, lead days, local send time,
  auto/manual toggle), reminder preview modal (with planned trigger times and
  per-item WhatsApp/Copy handoff), **Queue now** / **Schedule N** confirmation,
  recent notification intents (future rows marked **Scheduled**) and delivery
  states with `scheduled_for` times.
- **Book** — database map/ERD plus allowlisted read-only table explorer showing
  real SQLite rows (no browser SQL).
- **Agent** — ask the loop a task, choose scripted/live mode, watch the recorded
  tool trace, then approve or reject pending proposal cards.
- **Devices** — simulated phone frames with delivered bubbles and "Pay" buttons.
  Each phone also has a standalone page at `/device/{token}`.
- **Identity/logo/font.** Every surface uses `ledgerbook-mark.svg` — an open
  ledger (ruled left page, verified tick on the right page, bound spine) on a
  charcoal tile — shown large in the Business sidebar (60px), on the mobile
  brand bar, as the 104px Khata login hero, in the Khata app bar (44px), on
  device-inbox pages, as every page favicon, and in simulated-phone footers.
  Wordmark type is an old-style serif stack (`--font-display`: Iowan Old
  Style / Palatino / Georgia) with italic *Ledger* + bold sage *Book* and a
  small `BUSINESS`/`KHATA` edition pill; body type is `--font-body`
  (Avenir Next / Segoe UI / system). No external fonts or assets are fetched.
- **Mobile app — LedgerBook (Khata)** — `/mobile` (and `/app`, plus the
  "Mobile app" sidebar link) serves `business/web/ghostbook.html`, rebuilt
  with the same quiet charcoal/sage palette as the control room. Users sign in
  with their phone number and their PIN (or the last 4 digits of the phone
  until the operator sets one). The home dashboard puts **amount transferred**
  under a large green circled tick, with paid/outstanding/khata/next-due
  details in small type below; Khata and Loans tabs list only that customer's
  imported rows, and More shows the "Data as of phone export … · imported at
  server time …" provenance plus an in-app GhostBook backup upload.

### HTTP API

Compatibility routes kept for older clients: `GET /health`, `GET /summary`,
`GET /due`, `GET /customers/{id}`, `POST /payments`, `POST /notifications/run`,
`GET /notifications`.

Control-room routes:

- Portfolio/customers: `GET /api/config` (includes timezone/schedule fields),
  `/api/portfolio` (includes `schedule` and `last_updated_at`),
  `/api/customers`, `/api/customers/{id}`
- Clock/schedule: `GET /api/schedule` (UTC/local now, timezone, business date,
  lead days, send time, auto flag, `updated_at`), `POST /api/schedule`
  (422 on malformed send time, 400 on unknown timezone)
- GhostBook import: `POST /api/import/ghostbook` (raw backup JSON; validates,
  snapshots and imports idempotently), `GET /api/import/ghostbook` (freshness
  and latest snapshot metadata); `/api/portfolio` and `/api/config` include
  `last_phone_import` / `phone_import`
- Mobile (Khata): `POST /api/mobile/signup` (alias `/api/auth/signup`),
  `POST /api/mobile/login` (alias `/api/auth/login`; phone +
  `credential`/`password`/`pin`), `GET /api/mobile/me`,
  `GET /api/mobile/dashboard` (Bearer token), `POST /api/mobile/logout`,
  `GET /api/mobile/users`, `POST /api/mobile/credential` (operator sets a PIN)
- Collections/reminders: `GET /api/collections`,
  `GET /api/collections/preview?…&scheduled=bool`,
  `POST /api/reminders/preview` (accepts `scheduled`),
  `POST /api/reminders/run` (accepts `scheduled`), `GET /api/notifications`
  (includes `scheduled_for`/`next_attempt_at` and `whatsapp_handoff`),
  `GET /api/deliveries`, `POST /api/deliveries/drain`
- Payments: `POST /api/payments` (honours `Idempotency-Key`)
- Devices: `GET /api/devices`, `GET /api/device/{token}/inbox`,
  `POST /api/device/{token}/payments` (honours `Idempotency-Key`, token scoped
  to that customer's loans)
- GhostBook 2.5 owner API (all money in integer `*_minor` paise):
  `GET /api/ghostbook/dashboard`, `/collections?days=`, `/report?range=&type=`,
  `/settings`, `/parties?type=&q=`, `/parties/{id}`, `/loans?filter=&q=&customer_id=`,
  `/loans/{id}`, `/payments/{id}/receipt`, `/backup`, `/export.csv?kind=loans|payments|khata`;
  `POST /api/ghostbook/emi`, `/settings`, `/pin`, `/pin/verify`
  (`401` on wrong PIN), `/parties`, `/parties/{id}/entries`,
  `/loans`, `/loans/{id}/payments` (honours `Idempotency-Key`),
  `/loans/{id}/charges`, `/loans/{id}/settle` (full/partial/waiver),
  `/loans/{id}/reopen`, `/restore?mode=replace|merge` (GhostBook v2 backup or
  LendDesk JSON), `/wipe`; `PATCH`/`DELETE` on parties, entries, loans and
  `DELETE` on payments, charges and `/pin`. Writes emit `ghostbook.*` domain
  events; backup excludes the app-lock PIN; restore replace clears the PIN.
- Pages: `GET /` LedgerBook (Business) control room, `GET /ghostbook` (alias
  `/owner`) GhostBook 2.5 owner app, `GET /mobile` (alias `/app`)
  LedgerBook (Khata), `GET /device/{token}` simulated device inbox
- Inspector: `GET /api/inspector/schema`, `GET /api/inspector/tables/{table}`
  (allowlist + limit/offset, no SQL from browser)
- Agent: `POST /api/agent/runs` (202, background thread), `GET /api/agent/runs`,
  `GET /api/agent/runs/{id}`, `GET /api/proposals`,
  `POST /api/proposals/{id}/approve`, `POST /api/proposals/{id}/reject`
- Events: `GET /api/events`, `GET /api/events/stream` (SSE)
- Demo-only controls (403 unless `--demo` / `demo=True`):
  `POST /api/demo/reset`, `POST /api/demo/advance`

The server binds `127.0.0.1` by default. The control room has no external
assets, CDN calls, telemetry or build step.

## REPL `/ledger` and CSV import

`/ledger` in the REPL delegates to `business/ops.py`:

- `/ledger` → dashboard totals + chase list
- `/ledger seed` → rebuild synthetic book
- `/ledger notify [days]` → queue and deliver reminders locally
- `/ledger <task>` → run the scripted business loop (live if configured)

`python -m business import-csv path.csv` loads either an instalment-ledger CSV
(with due dates) or a Kaggle-style loan application CSV. A `paid` row becomes a
payment plus allocation, not a stored status flag. Real-data headers can carry
`phone`/`mobile`/`whatsapp`/`contact` and `email` contacts plus optional
`paid_at`/`paid_on`/`settled_at`/`payment_received_at` timestamps (parsed and
stored in UTC `Z`; otherwise the import time is used for paid rows). The import
records `last_import_at`, `last_import_source`, `last_import_rows`,
`data_updated_at`/`data_updated_source`, emits a `data.imported` event and
returns the accurate `imported_at` in its result. Column aliases live in
`business/db.py:_COLUMN_ALIASES`; invalid rows are counted as skipped.

## GhostBook backup import and LedgerBook (Khata)

Periodic backup import is the supported phone → server path; there is no
connected sync worker. A GhostBook v2 backup is accepted in its exact export
shape (`app: "GhostBook"`, `version: 2`, `exported`, and
`data.{parties,entries,loans}` with nested loan `payments[]` and `charges[]`):

```bash
venv/bin/python -m business import-ghostbook ghostbook-backup.json
# or raw JSON over HTTP
curl -X POST 'http://127.0.0.1:8100/api/import/ghostbook?filename=backup.json' \
     -H 'Content-Type: application/json' --data-binary @ghostbook-backup.json
```

Import behaviour, automatically on every import:

1. **Validate and snapshot.** Unknown app/version or malformed envelope/list
   is rejected (HTTP 400) before writing. The exact raw bytes and their SHA-256
   are stored in `backup_imports` alongside `exported_at`, `received_at`,
   `imported_at`, `data_updated_at`, business name and per-run stats. One row
   is kept per content hash; replaying the same file reuses it.
2. **Parties → customers.** Each party keeps `source='ghostbook'` and its
   exact `source_id`. Duplicate parties with the same normalized phone map to
   the same customer (first reference id/name kept stable). Phones are
   normalised by `business/phone.py` (spaces stripped, 10-digit and leading-0
   Indian numbers get `91`). Each party with a phone becomes a `mobile_users`
   login for LedgerBook (Khata).
3. **Loans → loans + derived installments.** `compute_schedule` ports
   GhostBook's flat/reducing/none, monthly/weekly/daily (including `skipSun`)
   and final-row rounding rules into integer paise. `installments` rows are
   upserted by `(loan_id, seq)` with provenance; fees, late fees, waived
   amount, notes/guarantor/collateral metadata and `loan_charges` are stored.
4. **Payments → receipts + FIFO allocations.** Each nested payment keeps its
   original `paid_at` (parsed from epoch-ms `ts`, fallback date) and a stable
   `ghostbook:<loan>:pay:<payment>` idempotency key, then goes through the
   service layer's FIFO allocator. Re-importing never double-allocates.
5. **Khata entries → `khata_entries`.** `gave` / `got` rows keep party, kind,
   amount, note, date, `source_id` and timestamps, so balances are derived
   consistently and shown in the Khata tab.
6. **Provenance + freshness + events.** Imported customers, loans,
   installments, payments, khata entries and charges carry `source`,
   `source_id`, `exported_at`, `received_at`, `imported_at` and
   `data_updated_at`. `meta.ghostbook_*` and `clock.touch_data` record the
   latest import; `data.imported` and `ghostbook.imported` events are emitted.
   The control room footer shows **Last updated from phone · data as of phone
   export … · imported at server time …**; the Khata dashboard shows the same
   pairing, never a fake real-time claim.

`LedgerBook (Khata)` login + dashboard:

- **Sign up / sign in.** `POST /api/mobile/signup` (alias
  `/api/auth/signup`) takes `name`, `phone` and a PIN (`credential`, or
  `password`/`pin`). A new phone creates a customer (`source='signup'`) and
  signs in immediately. A phone that already exists from a GhostBook import
  with no PIN yet activates that customer with the chosen PIN, keeping all
  imported loans/khata visible; an already-activated account returns 409.
- `POST /api/mobile/login` (alias `/api/auth/login`) accepts the phone number
  and either the chosen/operator-set PIN or, until one is set, the last 4
  digits of the phone (or the phone digits). Sessions are random `mob_…`
  bearer tokens with a 30-day expiry stored in `mobile_sessions`.
- `GET /api/mobile/dashboard` returns only the signed-in customer's data:
  `amount_transferred_*` (customer: loan payments + khata received; supplier:
  khata gave), `paid_*`, `outstanding_*`, `overdue_*`, `khata_balance_*`,
  `next_due`, derived instalment states, loans, khata entries, messages,
  `green_tick: true` and `freshness`. Money fields include integer
  `*_minor`, numeric major-unit and formatted display forms.
- **Business → Users view.** The control room's **Users** page lists every
  Khata account straight from the server database (`GET /api/mobile/users`):
  name, phone number, **date joined** (`mobile_users.created_at`, also exposed
  as `joined_at`/`date_joined`), joined-via source (mobile signup / GhostBook
  import / demo), PIN-set vs last-4 default, login count + last login, loan
  count and amount transferred. A signup in the Khata app appears there
  immediately on refresh — this is the real-life onboarding check.
- `POST /api/mobile/credential` lets the operator replace the default last-4
  credential with a private PIN (`pbkdf2_hmac` salted hash); logout deletes
  the session token.
- Demo seeding: `business demo` on an empty book now also provisions a ready
  synthetic mobile login (default phone `9000000001`, PIN `1234`, overridable
  with `LEDGER_DEMO_PHONE` / `LEDGER_DEMO_PIN` / `LEDGER_DEMO_NAME`). The app
  reads the safe hint from `GET /api/config` (`demo_login`) and shows a
  **Use demo account** button on the sign-in screen.

### Hosted demo storage

The hosted demo uses one local SQLite file (`LEDGER_DB`, default
`/tmp/opencode/ledger-live.sqlite3`) with no external database sync. On Render's
free tier the filesystem is ephemeral, so the synthetic demo book and demo login
are recreated automatically on restart/redeploy. This is intentional for the
demo; real books need a persistent volume/backup or managed Postgres.
`GET /api/config` reports `db_backend: "sqlite-file"`.

### Live demo / hosted deployment

For a laptop/LAN live demo (synthetic data only), run the hosted entry point:

```bash
# LAN-accessible on port 8110, seeds a synthetic book + demo login
LEDGER_DB=/tmp/opencode/ledger-live.sqlite3 LEDGER_SEED_DEMO=1 \
  LEDGER_HOST=0.0.0.0 PORT=8110 venv/bin/python -m business.hosted
# open http://<LAN-IP>:8110/mobile and use phone 9000000001 / PIN 1234
```

A container image is included for free-tier hosts:

```bash
docker build -f business/Dockerfile -t ledgerbook-demo .
docker run -p 8100:8100 ledgerbook-demo
# or import the repo in Render using render.yaml (Docker runtime, free plan)
```

Step-by-step free-only options (LAN, Cloudflare Quick Tunnel, Render free,
Hugging Face Spaces) live in `docs/hosting-free.md`. The hosted deployment is
**demo-only** until operator authentication is added
to the control room/import endpoints and real data is stored with persistent
storage. By default it seeds synthetic data and keeps `LEDGER_DEMO=0` (the
mutating demo reset/advance APIs stay disabled). On free hosts the filesystem
is ephemeral, so SQLite data resets on restart/redeploy.

## Migration and failure-mode notes

- **v1 → v2 → v3 → v4 in place.** Connecting to an old REAL-money/status-column
  SQLite file renames the legacy tables, creates the current schema, converts
  money to minor units, turns legacy payments into payment + FIFO allocation
  rows, creates explicit settlement payments for any legacy `paid` instalment
  lacking one, archives legacy notifications into delivery history, and creates
  one device per customer. A v2 database gains `deliveries.scheduled_for`
  (backfilled from `next_attempt_at`) and its index without rebuilding other
  tables; the v4 step adds provenance columns to customers/loans/installments/
  payments plus `khata_entries`, `loan_charges`, `backup_imports`,
  `mobile_users` and `mobile_sessions`. Reconnecting is a no-op. Existing
  `data/ledger.sqlite3` is migrated on connect, never silently deleted;
  `reset` only happens via an explicit admin/demo action.
- **Crash points.** Notification + delivery are one transaction, so the outbox
  cannot miss work committed with an intent. A worker crash while `sending`
  leaves a lease that becomes claimable again after 60s. Duplicate adapter
  sends are absorbed by the inbox unique key.
- **Money vs. queued messages.** Revalidation at send time prevents reminding a
  customer about an instalment they already paid. Payment allocation is FIFO
  across the loan, so a device payment aimed at a later instalment reduces older
  unpaid instalments first.
- **Agent safety.** Proposals are the only door to mutation; approval is
  idempotent through conflict checks and payment idempotency keys; a failed
  proposal records its error rather than pretending to execute.
- **Privacy.** The local event log, inspector and seed data are synthetic and
  stored in the same local SQLite file. Nothing sends repository content or
  customer data to external services.

## Tests

Offline ledger suite (49 tests, HTTP exercised in-process, no model server,
no outbound network):

```bash
venv/bin/python -m unittest tests.test_business_ledger -v
```

It covers exact money/EMI helpers, grace boundaries, partial/FIFO/overpayment
behaviour, payment idempotency, notification preview/dedupe, worker delivery,
cancellation, retry/dead-letter, adapter exceptions, day-before auto-scheduling
and trigger-time `.waiting`, manual vs. scheduled modes, timezone/send-time
conversion, settled-before-trigger cancellation, trigger-date dedupe, GhostBook
v2 import mapping/dedupe/idempotency/provenance/bad-shape rejection, mobile
login/dashboard isolation/PIN/logout, signup/new-account/activation/409, seeded
demo account, rebranded pages and CLI import, background
worker loop, proposal approvals/rejections, the scripted model through the real
`GenericAgentLoop`, v1 migration, v2→v3 column migration, CSV/real-data import
with contacts/timestamps/freshness metadata, API compatibility + new routes
(schedule and scheduled reminders), device token scoping, allowlisted inspector
and demo-control guards, plus GhostBook 2.5 owner workflows: party/khata CRUD
and delete cascade, loan schedules/state/payments/charges/settle/reopen,
legacy instalment breakdown backfill, dashboard/collections/reports/EMI
calculator and flat-to-reducing conversion, settings/PIN hashing and
non-exposure, backup/restore replace+merge, LendDesk import phone/name
matching and dedupe, CSV export and wipe.

Full project suite (per `AGENTS.md` §8):

```bash
make test PYTHON=venv/bin/python
```

## Adding the next business integration

The pattern stays four small pieces:

1. a store module (schema + migrations),
2. a service module (deterministic rules),
3. a tools module (read + propose schemas/handlers),
4. an agent wiring module that calls `GenericAgentLoop` with a system prompt.

No new planner or ReAct loop is needed; `tools.register(...)` merges tool
schemas/handlers into an existing registry if the main REPL should see them.

## Jev (decision models) — optional ranking, never the source of truth

Decision models are distributions over fixed choices, not an LLM. For money
rules (who is overdue, how much is owed, FIFO allocation, grace boundaries)
deterministic SQL/service logic is auditable and reproducible — a probabilistic
model adds variance where none is wanted. A decision model could earn a place
later as an **optional triage/ranking tool** (for example scoring soft signals
like likelihood to pay or escalation priority), feeding a ranked list beside
`due_installments` while the LLM only writes prose and the ledger remains the
source of truth. That would be one more read-only tool, not a change to the
money boundary; it is not wired in here.
