# LedgerBook

A money ledger with reminder outbox and a proposal-only agent — plus a
customer-facing khata app.

- **LedgerBook (Business)** — control room: recovering amount, inbox of
  automated reminders (with WhatsApp click-to-chat handoff), collections,
  book inspector, simulated devices, agent proposals.
- **LedgerBook (Khata)** — mobile web app: phone + PIN login/signup,
  dashboard centred on **amount transferred** under a large green verified
  tick, khata entries, loans, and GhostBook v2 backup import.

Money is exact integer minor units; partial payments allocate FIFO;
installment state is derived, never stored; the agent only proposes —
a human approves before anything sends or records money.

![LedgerBook logo](business/web/ledgerbook-mark.svg)

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m business demo            # http://127.0.0.1:8100/
# Khata app:                               http://127.0.0.1:8100/mobile
```

Demo login (auto-created on a fresh demo book):
phone `9000000001`, PIN `1234`. New users can also tap **Create account**
in the Khata app; imported GhostBook parties sign in with phone + last-4
digits until they set a PIN.

```bash
.venv/bin/python -m business import-ghostbook ghostbook-backup.json
.venv/bin/python -m business mobile-users
make test   # offline suite: venv python -m unittest tests.test_business_ledger
```

## Deploy free on Render (one blueprint)

This repo is Render-ready: `render.yaml` + root `Dockerfile` define a
free-plan Docker web service with a `/health` check.

1. Push this repo to GitHub (see below).
2. Render Dashboard → **New → Blueprint** → connect this repo → **Apply**.
   (Or **New → Web Service**, runtime *Docker*, Dockerfile path `./Dockerfile`.)
3. Render injects `PORT`; the app seeds a synthetic demo book and creates
   the demo login automatically. Open:
   - `https://<your-service>.onrender.com/` — LedgerBook (Business)
   - `https://<your-service>.onrender.com/mobile` — LedgerBook (Khata)

Free-plan notes: the service sleeps when idle (first hit wakes in ~1 min)
and the filesystem is ephemeral, so the SQLite demo book resets on
redeploy (seed + demo login are recreated). **Demo only:** the control
room and backup-import endpoints have no operator authentication yet —
never put real customer backups on a public deployment until that lands.
More free options (Cloudflare Quick Tunnel, Hugging Face Spaces, LAN):
[`docs/hosting-free.md`](docs/hosting-free.md).

## Push this standalone repo to GitHub

```bash
gh auth login          # one-time, interactive
cd /path/to/ledgerbook
gh repo create ledgerbook --public --source=. --push
# then in Render: New -> Blueprint -> select the ledgerbook repo
```

## Layout

| Path | What |
|---|---|
| `business/` | The app: ledger service, importer, mobile auth/dashboard, API, CLI, web UI (`business/web/`, logo `ledgerbook-mark.svg`) |
| `business/hosted.py` | Hosted entry point (`python -m business.hosted`), env-driven port/DB/demo seed |
| `core/`, `tools/`, `ui/`, `memory.py`, `providers.py`, `web_search.py` | Shared `GenericAgentLoop` the proposal agent extends (vendored so this repo stands alone) |
| `docs/business-ledger.md` | Full design: schema v4, import mapping, APIs, safety rules |
| `docs/hosting-free.md` | Free hosting options and trade-offs |
| `tests/test_business_ledger.py` | Offline test suite (49 tests, no network/model server) |

Configuration is via environment variables — see `.env.example`.
