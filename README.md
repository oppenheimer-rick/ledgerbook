<p align="center">
  <img src="business/web/ledgerbook-mark.svg" alt="LedgerBook logo" width="96" />
</p>

<h1 align="center">LedgerBook</h1>

<p align="center">
  A money ledger with a reminder outbox, a proposal-only agent, and a customer-facing Khata app.
</p>

<p align="center">
  <a href="https://ledgerbook-demo.onrender.com/"><strong>Live Demo</strong></a>
  ·
  <a href="docs/media/ledgerbook-demo.mp4"><strong>Watch the demo video</strong></a>
  ·
  <a href="docs/business-ledger.md"><strong>Design Doc</strong></a>
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" />
  <img alt="SQLite" src="https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white" />
  <img alt="Render" src="https://img.shields.io/badge/Deploy-Render-46E3B7?logo=render&logoColor=black" />
</p>

## Demo

[![LedgerBook demo](docs/media/ledgerbook-demo.gif)](docs/media/ledgerbook-demo.mp4)

▶ **[Watch the full MP4 demo](docs/media/ledgerbook-demo.mp4)**

Try it live: **https://ledgerbook-demo.onrender.com/**

| Surface | URL | Demo login |
|---|---|---|
| LedgerBook (Business) control room | `/` | no login (demo) |
| LedgerBook (Khata) mobile app | `/mobile` | phone `9000000001`, PIN `1234` |

> The Render free service sleeps after inactivity (first load may take ~1 min) and uses
> an ephemeral SQLite file. The synthetic demo book and demo login are recreated on each
> restart/redeploy. **Demo only** — do not put real customer data or backups on this instance.

## What is LedgerBook?

Two connected apps over one SQLite book:

- **LedgerBook (Business)** — control room for loans, collections, recovering amount,
  automated reminder inbox (with WhatsApp click-to-chat handoff), book inspector,
  simulated devices, and an agent that only proposes actions for human approval.
- **LedgerBook (Khata)** — phone-first customer app with phone + PIN login/signup,
  a dashboard centred on **amount transferred** under a green verified tick, khata
  entries, loans, and GhostBook v2 backup import.

### Highlights

- **Exact money** — integer minor units (paise); `Decimal` only at input/output boundaries.
- **Derived installment state** — balance and state come from allocations + business date;
  no mutable status column to drift.
- **Safe payments** — FIFO allocation, partial payments, explicit unapplied credit, and
  idempotency keys.
- **Durable reminder outbox** — claim → revalidate balance → send → retry/backoff →
  dead letter; cancels reminders already settled.
- **Proposal-only agent** — the agent reads and proposes; a human approves before anything
  sends or records money.
- **Inspectable book** — read-only schema/row explorer and append-only domain events.
- **Standalone repo** — the shared `GenericAgentLoop` is vendored under `core/`, `tools/`,
  and `ui/`.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m business demo
```

Open:

- Business control room: **http://127.0.0.1:8100/**
- Khata mobile app: **http://127.0.0.1:8100/mobile**
- Demo login: phone `9000000001`, PIN `1234`

Useful commands:

```bash
.venv/bin/python -m business import-ghostbook ghostbook-backup.json
.venv/bin/python -m business mobile-users
make test PYTHON=.venv/bin/python   # offline suite, no network/model server
```

## Architecture

```
Browser / PWA / simulated phone
                │
                ▼
        business/api.py  (FastAPI)
          ├─ service.py      ledger rules, FIFO payments, derived balances
          ├─ notify.py       reminder scans → notifications + deliveries
          ├─ proposals.py    agent proposals gated by approval
          ├─ mobile.py       Khata auth, sessions, dashboard
          ├─ importer.py     GhostBook v2 backup import
          ├─ inspector.py    read-only book explorer
          └─ worker.py       outbox claim → revalidate → send → retry
                │
                ▼
        business/db.py
                │
                ▼
    SQLite: ledger + outbox + audit + khata + mobile
```

## Deploy on Render (free demo)

This repo includes `render.yaml` and a root `Dockerfile` for a Render Docker web service.

1. In Render: **New → Blueprint** and select this repo.
2. Render injects `PORT`; the app seeds a synthetic book and demo login automatically.
3. Open `https://<your-service>.onrender.com/` and `/mobile`.

Environment variables are documented in [`.env.example`](.env.example). More free hosting
options (tunnel, Hugging Face Spaces, LAN): [`docs/hosting-free.md`](docs/hosting-free.md).

**Demo limitations:** no operator authentication on the control room/import endpoints yet;
free hosting has ephemeral storage and sleeps when idle. Real customer books need persistent
storage with backups, operator auth, and a persistent worker.

## Project layout

| Path | What |
|---|---|
| `business/` | FastAPI app, ledger service, outbox worker, importer, CLI, Khata auth/dashboard, web UI |
| `business/hosted.py` | Hosted demo entry point (`python -m business.hosted`) |
| `business/web/` | Control room, Khata mobile app, simulated device pages, logo/icons |
| `core/`, `tools/`, `ui/` | Vendored `GenericAgentLoop` used by the proposal agent |
| `docs/business-ledger.md` | Full design: schema, money rules, APIs, safety rules |
| `docs/hosting-free.md` | Free hosting options and trade-offs |
| `docs/media/` | Demo screen recording (MP4 + GIF preview) |
| `tests/test_business_ledger.py` | Offline test suite |

Configuration is via environment variables — see [`.env.example`](.env.example).

## License

MIT — see [LICENSE](LICENSE).
