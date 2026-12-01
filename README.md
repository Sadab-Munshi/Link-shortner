# 🔗 Snip — URL Shortener

A complete, self-hosted link shortener. Paste a long URL, get a short one with a QR code and click tracking. No sign-up, no database server, no external requests.

**Stack:** Python 3 standard library (HTTP server) + vanilla JS/CSS front-end. Zero pip installs required — the one dependency (QR generation) is vendored under `vendor/`.

---

## Run it

```bash
python3 app/server.py
```

Then open <http://localhost:8000>.

Change the port with an env var:

```bash
PORT=3000 python3 app/server.py
```

Useful environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8000` | Port to bind (Render sets this automatically) |
| `HOST` | `0.0.0.0` | Bind address |
| `DATA_DIR` | `./data` | Where `links.json` lives — point at a mounted disk in production |
| `PUBLIC_BASE_URL` | *(auto)* | Force the base URL used in generated short links |

---

## Deploy to Render

This repo ships with a `render.yaml` blueprint, so Render configures itself.

**Option A — Blueprint (fastest)**

1. Render dashboard → **New +** → **Blueprint** → pick `Sadab-Munshi/Link-shortner` → **Apply**.
2. Render creates the web service and sets the start command and health check for you.

**Option B — Manual web service**

| Setting | Value |
|---|---|
| Runtime | Python 3 |
| Build command | `pip install -r requirements.txt` |
| Start command | `python3 app/server.py` |
| Health check path | `/health` |

### Where your links are stored

The app writes links to `DATA_DIR/links.json`.

| Plan | Filesystem | What happens |
|---|---|---|
| **Free** | Ephemeral | Links **vanish** on every deploy, restart, or spin-down after idle |
| **Starter** + disk | Persistent | Links survive indefinitely |

**To make links durable:**

1. Change the instance type to **Starter** (disks are not available on Free).
2. Add a **Disk**: name `snip-data`, mount path `/var/data`, 1 GB is plenty.
3. Add an **Environment variable**: `DATA_DIR` = `/var/data`.

If you deploy with the blueprint, just uncomment the `DATA_DIR` env var and the
`disk:` block in `render.yaml`, and switch `plan: free` to `plan: starter`.

> ⚠️ Without a disk, every redeploy starts from an empty link list. The app prints
> a warning to the logs at boot whenever `DATA_DIR` is unset.

### Custom domain

1. Render service → **Settings** → **Custom Domains** → add e.g. `links.yourdomain.com`.
2. At your DNS provider add a `CNAME` to the `*.onrender.com` hostname Render shows you.
3. Wait for Render to issue the TLS certificate (usually a few minutes).
4. *Optional but recommended:* set the env var `PUBLIC_BASE_URL` to
   `https://links.yourdomain.com` so every generated short link uses your domain
   no matter which hostname the request arrived on.

Without `PUBLIC_BASE_URL` the app still auto-detects the host per request using
`X-Forwarded-Host` / `X-Forwarded-Proto`, so links will match whatever domain the
visitor used.

---

## Features

| | |
|---|---|
| **Short links** | Random 7-char codes, ambiguity-free alphabet (no `0/O`, `1/l/I`) |
| **Custom aliases** | `/my-brand` — 2–32 chars, letters/numbers/`-`/`_`, collision-checked |
| **QR codes** | Generated server-side as clean SVGs — view inline, in a modal, or download |
| **Click tracking** | Per-link counters, timestamps, referrer + user-agent log (last 500 kept) |
| **Expiry** | Auto-expire after 1 / 7 / 30 / 90 / 365 days, or never |
| **Pause / resume** | Disable a link without deleting it (returns HTTP 410) |
| **Search** | Filter by slug, destination, or title |
| **Safe by default** | Only `http`/`https` accepted, open-redirect abuse blocked, self-links rejected |
| **Responsive** | Full mobile layout down to 320 px |
| **Persistent** | Atomic JSON writes to `DATA_DIR/links.json` — survives restarts when a disk is mounted |

---

## API

All endpoints speak JSON. `Content-Type: application/json` on writes.

### Create a link

```bash
curl -X POST http://localhost:8000/api/shorten \
  -H 'Content-Type: application/json' \
  -d '{"url":"example.com/very/long/path","slug":"demo","expires_in":7}'
```

| Field | Type | Notes |
|---|---|---|
| `url` | string | **Required.** `https://` is added if the scheme is missing. |
| `slug` | string | Optional custom alias. |
| `expires_in` | number | Optional lifetime in **days**. |
| `title` | string | Optional label, shown in search. |

```json
{
  "link": {
    "slug": "demo",
    "url": "https://example.com/very/long/path",
    "short_url": "http://localhost:8000/demo",
    "clicks": 0,
    "expires_at": 1796737650.55,
    "expired": false,
    "active": true
  }
}
```

`201 Created` on success. Errors return `400` (bad input), `409` (alias taken), `500`.

### Other endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/links` | List all links + aggregate stats |
| `POST` | `/api/links/{slug}` | `{"active": false}` to pause / `true` to resume |
| `DELETE` | `/api/links/{slug}` | Delete a link permanently |
| `GET` | `/api/qr/{slug}.svg` | QR code as an SVG image |
| `GET` | `/{slug}` | `302` redirect (or `404` / `410`) |
| `GET` | `/health` | `{"ok": true}` liveness probe |

**Proxies & custom domains:** the server honours `X-Forwarded-Host` and `X-Forwarded-Proto`, so links are generated with the public hostname when running behind a reverse proxy or tunnel.

---

## Project layout

```
app/
  server.py       # HTTP server, routing, validation, QR rendering
  index.html      # The whole UI — markup, CSS and JS in one file
data/
  links.json      # Created at runtime; your links live here
vendor/
  qrcode/         # Vendored QR library (no install step)
render.yaml       # One-click Render blueprint (service + disk + env vars)
requirements.txt  # Intentionally empty — nothing to install
run.sh            # Convenience launcher
```

## Notes

- Links are stored unencrypted in `data/links.json` — back that file up, and don't commit it if your links are sensitive.
- Deleting `data/links.json` resets the app to an empty state.
- Built for a single small instance: state is held in memory and flushed on every write. For heavy traffic, swap `Store` in `server.py` for Redis or SQLite.
