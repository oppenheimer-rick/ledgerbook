# LedgerBook — App Design Context

Prototype source: `/home/prime/Downloads/GhostBook-v2.apk`
Prototype rendered screenshots: `/tmp/opencode/ghostbook-screens/`
Contact sheets: `/tmp/opencode/ghostbook-sheet1.png`, `/tmp/opencode/ghostbook-sheet2.png`
Reviewed: 2026-12-17

Screenshots were rendered from the APK's bundled `assets/index.html` at a
390×844 mobile viewport with realistic sample data injected into its
localStorage (the APK itself starts empty).

---

## 1. What GhostBook 2.0 is

GhostBook 2.0 is a **business-owner-only, local/offline Android WebView app**:

- A single `index.html` using `localStorage`; no backend, no login.
- Dark purple mobile UI, max-width 640 px.
- Fixed bottom navigation: **Home · Khata · Loans · More**
  (Loans shows an overdue badge).
- Bottom sheets for forms, dialogs for confirmations, fixed bottom CTA bars on
  account and loan screens.
- Native Android bridge adds notifications, text sharing, backup/CSV file
  saving, file picking, and opening WhatsApp/SMS/call links.
- **There is no WhatsApp inbox or WhatsApp API integration.** The WhatsApp
  buttons are click-to-chat handoffs only: they open
  `wa.me/<phone>?text=<prefilled message>` and the owner presses Send in
  WhatsApp.

The main product idea is GhostBook 2.0, rebuilt on LedgerBook's stronger
backend foundations (server persistence, service-layer ledger rules, outbox,
customer Khata app, and agent proposal safety).

---

## 2. Screen-by-screen feature inventory

### Home / Dashboard

Placement: sticky header, hero card, 2×2 stats grid, sections, chart, quick
actions, bottom nav.

- Header: GhostBook logo, business name, today's date, Collections icon,
  Report icon.
- Empty-state hero: “Welcome to GhostBook”, **New loan**, **Open khata**.
- Populated hero: active loan count, total loans outstanding, overdue amount,
  due-today amount.
- Stats cards: **Collected this month**, **Interest earned**,
  **Khata · You'll get**, **Khata · You'll give**.
- **Overdue** section: count, **Remind all**, rows with avatar/name/amount/days
  late, WhatsApp button, **Collect** button, “See all”.
- **Due today** section: count, **All collections**, same row actions.
- “All caught up” state when nothing is overdue or due.
- **Money received · last 6 months** bar chart.
- **Quick actions**: `+ New loan`, `EMI calculator`, `Collections`.

### Khata

Placement: header, Customers/Suppliers tabs, summary, search, list, FAB above
bottom nav.

- Tabs: **Customers** / **Suppliers**.
- Summary: You'll get / You'll give.
- Search by name or phone.
- List rows: avatar, name, last activity/active loans, balance, status
  `You'll get` / `You'll give` / `Settled`.
- FAB: **Add Customer** or **Add Supplier**.
- Add/Edit sheet:
  - Name
  - Mobile number (optional)
  - Address/note (optional)
  - Opening balance + direction:
    - Customer: “They owe you” / “You owe them”
    - Supplier: “You paid in advance” / “You owe them”
  - Add/Save, Delete party with confirmation (also deletes entries/loans).
- Supplier tab tracks “You paid” vs “You bought”.

### Party / Khata account detail

Placement: sticky profile header, balance card, action row, loans list, entry
table, fixed bottom buttons.

- Header: back, avatar, name, phone/type, three-dot edit button.
- Balance card: `You'll get` / `You'll give` / `Settled` with amount and entry
  count.
- Action row: **WhatsApp**, **SMS**, **Call**, **Statement**, **New loan**
  (customers only).
- Loans section with compact loan cards.
- Khata entry table: date, note, running balance pill, gave/got amounts.
- Tap an entry to edit/delete.
- Fixed bottom bar: **GAVE ₹** / **GOT ₹** (or **PAID** / **BOUGHT** for
  suppliers).
- Add/Edit entry sheet: amount, note, date, kind toggle when editing,
  save/delete.
- Missing phone prompts to edit the customer.
- Statement text generator and balance-aware WhatsApp message.

### Loans list

- Header with logo, total outstanding, overdue total, Collections icon.
- Filters: **Active**, **Overdue**, **Closed**, **All** with counts.
- Search borrower.
- Loan cards: borrower, principal, date, EMI/frequency/instalment count,
  outstanding, progress bar, status pill (`Active`, `Overdue Xd`,
  `Due today`, `Closed`), next due/closed info.
- FAB: **New loan**.

### New Loan

- Borrower selector + **+ New** customer (returns to the loan form).
- Loan amount, interest type: **Flat**, **Reducing balance**, **No interest**.
- Rate % + **% / month** or **% / year**.
- Repayment: **Monthly**, **Weekly**, **Daily**.
- **Skip Sundays** toggle for daily loans.
- Number of instalments, loan date, first instalment due (auto-suggested).
- Collapsible **More options**:
  - Processing fee
  - Late fee per missed instalment
  - Guarantor name/mobile
  - Collateral/security
  - Notes
- Live EMI preview: instalment amount, last instalment if different, total
  interest, total repayable, cash handed over after fee, schedule range,
  expandable full schedule.
- Validation and **Save loan**.

### Loan detail

- Header: back, borrower avatar/name, principal, loan date, three-dot menu.
- Balance card: Outstanding/Closed, status pill, amount, progress bar, paid
  amount, `% of total payable`.
- Tiles: instalment amount, overdue/next due, total interest, interest earned,
  charges/late fees.
- Action row: **Remind** (WhatsApp), **SMS**, **Call**, **Statement**.
- Buttons: **+ Late fee**, **Settle & close**.
- Tabs:
  - **Schedule**: `# Due`, principal, interest, amount, status pills
    (`Paid`, `Overdue`, `Today`, `Part`, `Due`, `Waived`).
  - **Payments (n)**: payments and charges; tap payment → Receipt / Delete /
    Close; tap charge → delete.
  - **Details**: terms, schedule dates, processing fee, late fee, guarantor
    (tap to call), collateral, notes, waived amount.
- Fixed bottom CTA: **COLLECT PAYMENT ₹** or **Reopen loan** (closed).
- Loan menu: **Edit details**, **Delete loan**, **Close**.
- Edit details sheet: guarantor, collateral, late fee, notes; amount/rate/
  schedule locked after payments start.

### Payment / settlement flows

- **Collect payment sheet**:
  - Shows outstanding, overdue, next due.
  - Amount received, quick chips: Next instalment / All overdue / Full
    outstanding.
  - Method: **Cash / UPI / Bank / Cheque**.
  - Date, note/ref no.
  - Validation prevents paying more than outstanding.
  - Auto-closes the loan when fully paid.
  - Post-payment dialog: **Done** / **Send receipt** (WhatsApp receipt message).

- **Add late fee sheet**: suggested amount based on late fee × missed
  instalments, reason, date.

- **Settle & close sheet**:
  - Outstanding, future interest, principal-only payoff.
  - Final amount received, chips: Full / Waive future interest / Nothing
    (write off).
  - Method, date, waiver warning, confirmation.
  - Records final payment, sets waived amount, closes loan.

- **Reopen loan**: removes waiver and marks active again.
- **Delete payment/charge**: recalculates balances.

### Collections

- Header + Overdue and Due Today stat cards.
- Overdue section with **Remind all**, rows with WhatsApp + Collect.
- Due today section with instalment number, WhatsApp + Collect.
- Upcoming toggle: **7 days / 30 days**, rows with date/relative day/
  instalment number, WhatsApp + Collect.
- Empty states for each section.

### EMI Calculator

- Loan amount, Flat/Reducing/No interest, rate + month/year, frequency, number
  of instalments.
- Live preview: instalment, total interest, total repayable, principal vs
  interest bar.
- Flat-rate reducing equivalent note.
- Full schedule preview.
- **Create a loan with these terms** → pre-fills New Loan form.

### Report

- Range chips: **Today, Last 7 days, This month, Last month, All time,
  Custom**.
- Loans section: Lent (count), Collected, Interest in collections (approx.),
  Waived/written off.
- Khata filters: **Everyone / Customers / Suppliers**.
- Khata stats: Gave/paid, Got/bought.
- Combined transaction list: loan payments (Loan pill) and khata entries with
  out/in columns.
- Share summary text.
- Tap transaction opens loan or party.

### More / Settings

- Tools: Collections, Reports, EMI calculator.
- Business: Business name, UPI ID for reminders, Reminder messages.
- Notifications & security:
  - Daily collection reminder toggle + time + test notification.
  - App lock: 4-digit PIN set/remove, keypad lock screen.
- Your data:
  - **Back up to a file** → downloads `GhostBook-backup-YYYY-MM-DD.json`
    (PIN excluded).
  - **Restore or import**: choose backup file or paste `GHOSTBOOK1:` code;
    GhostBook backup replaces current data; LendDesk backup adds loans and
    matches customers by last 10 phone digits.
  - **Export CSV**: Loans, Payments, or Khata.
  - **Delete all data** with two confirmations (keeps business
    name/settings).
- About: GhostBook 2.0 local-only note.

### Native / Android-specific behaviors

- Local WebView loads `file:///android_asset/index.html` — fully offline.
- Daily notification scheduling for collections/overdue summaries.
- Share text, save file, file chooser, open external WhatsApp/SMS/tel links.
- PIN lock on app resume after 60 seconds away.

---

## 3. Important design decisions and cautions for LedgerBook

- The prototype is a **business owner's mobile operating app**, not a
  customer-facing app.
- Current LedgerBook has stronger backend foundations (server SQLite,
  service-layer ledger rules, reminder outbox/worker, customer Khata app,
  proposal-only agent). Keep those and use them rather than copying
  GhostBook's localStorage-only architecture.
- Keep owner-facing workflows simple and mobile-first, like GhostBook.
- Do **not** turn the WhatsApp button into a real WhatsApp inbox/API
  integration in this phase. Keep **click-to-chat handoff** (`wa.me` with
  prefilled reminder text) exactly like the prototype; automated WhatsApp is a
  separate later backend feature.
- The owner app should expose all intended business-owner functionality:
  dashboard, khata customers/suppliers, party accounts, loans, EMI schedules,
  collections, reports, EMI calculator, reminder message settings, UPI ID,
  daily reminder, app lock, backup/restore/import/export, payment collection,
  late fees, settlement/close/reopen, and WhatsApp/SMS/Call/statement actions.

---

## 4. GhostBook 2.5 implementation notes

The owner app is served at `/ghostbook` (alias `/owner`) from
`business/web/ghostbook25.{html,css,js}`. It keeps the GhostBook 2.0 mobile
layout and dark owner styling, but replaces localStorage with the server
ledger:

- `business/schedule.py` is the single GhostBook-compatible EMI/schedule
  engine shared by the owner app, the EMI calculator, and the importer.
- `business/ghostbook.py` derives balances, overdue/due-today state, interest
  earned, settlements, messages/statements and reports from SQLite facts.
- `business/api.py` exposes `/api/ghostbook/*` (JSON, integer `*_minor` paise)
  and the `/ghostbook` page. Existing `/`, `/mobile`, `/device/{token}` routes
  are unchanged.
- Backup exports the GhostBook v2 JSON envelope (without the PIN). Restore
  supports replace or merge; LendDesk loan backups are merged with customer
  matching by last-10-digit phone then exact name and `srcId` dedupe.
- WhatsApp/SMS/call actions remain `wa.me`, `sms:` and `tel:` handoffs; no
  WhatsApp automation or API integration is included.
- Schema v5 adds `loans.closed_on`, `installments.principal_minor`,
  `installments.interest_minor`, and `payments.paid_on`; legacy imported
  schedules are backfilled when they match the computed GhostBook schedule.
