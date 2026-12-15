# Hosting LedgerBook — free options only

This app is a FastAPI + SQLite service (`business/hosted.py`). It needs
nothing but Python; there is no build step and the web UI is static files.
Every option below is **₹0**. Trade-offs are listed honestly — the free
tiers sleep and/or lose the SQLite file on restart, so these are for demos
with synthetic data, not real customer books.

Demo login (created automatically on an empty demo DB):

- Phone: `9000000001` · PIN: `1234` (override with `LEDGER_DEMO_PHONE` / `LEDGER_DEMO_PIN`)

## Option 0 — Right now, on your own Wi-Fi (₹0, already running)

```bash
LEDGER_DB=/tmp/opencode/ledger-live.sqlite3 LEDGER_SEED_DEMO=1 \
  LEDGER_HOST=0.0.0.0 PORT=8110 venv/bin/python -m business.hosted
```

- Laptop: `http://127.0.0.1:8110/mobile`
- Phone (same Wi-Fi): `http://<laptop-LAN-IP>:8110/mobile`
  (find the IP with `ip -4 -o addr show scope global`)

Pros: instant, private, data persists on disk. Cons: only works while the
laptop is on and on the same network.

## Option 1 — Cloudflare Quick Tunnel (₹0, no account, temporary public URL)

Install `cloudflared` once (see https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/),
keep the Option 0 server running, then:

```bash
cloudflared tunnel --url http://127.0.0.1:8110
# prints https://<random-words>.trycloudflare.com
```

Open `https://<random>.trycloudflare.com/mobile` from anywhere.
Pros: real public HTTPS URL in ~10 seconds, no signup, no card.
Cons: URL changes every run; laptop must stay on; tunnel process must stay up.

## Option 2 — Render free web service (₹0, permanent URL, sleeps)

1. Push this repo to GitHub.
2. In Render: **New → Blueprint**, connect the repo — `render.yaml` at the
   repo root is picked up automatically (Docker runtime, free plan,
   env vars already set: `LEDGER_SEED_DEMO=1`, demo phone/PIN).
   Or manually: **New → Web Service → Docker**, set the Dockerfile path to
   `business/Dockerfile`, add the same env vars.
3. Deploy. Your URL looks like `https://ledgerbook-demo.onrender.com/mobile`.

Pros: permanent URL, no laptop needed, HTTPS included.
Cons: free services spin down after ~15 min idle — first visit after idle
takes ~1 min to wake. The filesystem is ephemeral: SQLite data resets on
redeploy/restart (synthetic seed + demo login are recreated automatically).

Verify the image locally first (₹0):

```bash
docker build -f business/Dockerfile -t ledgerbook-demo .
docker run --rm -p 8100:8100 ledgerbook-demo
```

## Option 3 — Hugging Face Spaces, Docker SDK (₹0, permanent URL)

1. Create a Space at huggingface.co → **New Space** → SDK: **Docker**.
2. Push this repo's `business/` package plus a root `Dockerfile` identical
   to `business/Dockerfile` (the Space build uses the repo root as context)
   and a `README.md` whose front-matter is:

   ```yaml
   ---
   title: LedgerBook Demo
   app_port: 8100
   sdk: docker
   ---
   ```

3. Set Space variables `LEDGER_SEED_DEMO=1`, `LEDGER_DB=/tmp/ledger.sqlite3`.
4. URL: `https://<user>-ledgerbook-demo.hf.space/mobile`.

Pros: generous free CPU, permanent URL. Cons: Spaces also sleep; `/tmp`
database resets on restart (seed/demo login recreated).

## What "free" cannot do yet

- **Persistence:** free tiers have ephemeral disks. Real books need a
  persistent disk/volume (paid) or an external Postgres (separate setup).
- **Operator auth:** the control room (`/`) and backup import
  (`POST /api/import/ghostbook`) currently have no login. **Demo with
  synthetic data only** — never put a real GhostBook backup on a public
  free deployment until operator authentication exists.
- **Always-on:** batteries-saver sleep + spin-down mean occasional slow
  first loads. Fine for a demo; not a production SLA.
