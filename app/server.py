#!/usr/bin/env python3
"""
Snip — a small, dependency-free URL shortener.

Pure Python standard library HTTP server with:
  * JSON API for creating / listing / deleting short links
  * 302 redirects for short codes
  * SVG QR codes generated on the fly (qrcode lib, vendored, no Pillow needed)
  * Click tracking + optional expiry
  * JSON file persistence (atomic writes)
"""

import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(BASE_DIR)
# On hosts with an ephemeral filesystem (Render, Heroku, etc.) point DATA_DIR at a
# mounted disk, e.g. DATA_DIR=/var/data, or links are lost on every deploy.
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(ROOT_DIR, "data")
STORE_PATH = os.path.join(DATA_DIR, "links.json")
INDEX_PATH = os.path.join(BASE_DIR, "index.html")

sys.path.insert(0, os.path.join(ROOT_DIR, "vendor"))

try:
    import qrcode
except ImportError:  # pragma: no cover - QR is a bonus feature
    qrcode = None

RESERVED = {
    "api", "index.html", "favicon.ico", "assets", "static", "health",
    "robots.txt", "admin", "app", "docs", "about",
}
SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{2,32}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(:\d+)?$")

MAX_CLICKS_STORED = 500  # cap click log per link


class Store:
    """Thread-safe JSON-backed store for short links."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.links = {}
        self._load()

    # ---------- persistence ----------
    def _load(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if not os.path.exists(self.path):
            self.links = {}
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                self.links = raw.get("links", {}) or {}
            elif isinstance(raw, list):
                self.links = {row["slug"]: row for row in raw if "slug" in row}
        except (json.JSONDecodeError, OSError):
            # Never lose the app over a corrupt file — keep a backup and start clean.
            try:
                os.replace(self.path, self.path + ".corrupt-%d" % int(time.time()))
            except OSError:
                pass
            self.links = {}

    def _flush(self):
        tmp = self.path + ".tmp"
        payload = {"version": 1, "links": self.links}
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    # ---------- operations ----------
    def slug_exists(self, slug):
        with self.lock:
            return slug.lower() in {k.lower() for k in self.links}

    def generate_slug(self, length=7):
        alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        for _ in range(50):
            slug = "".join(secrets.choice(alphabet) for _ in range(length))
            if not self.slug_exists(slug) and slug.lower() not in RESERVED:
                return slug
        raise RuntimeError("could not allocate a unique slug")

    def create(self, url, slug=None, title=None, expires_at=None):
        with self.lock:
            if slug:
                if slug.lower() in RESERVED or not SLUG_RE.match(slug):
                    raise ValueError(
                        "Alias must be 2-32 characters: letters, numbers, - or _"
                    )
                if self.slug_exists(slug):
                    raise ValueError("That alias is already taken")
            else:
                slug = self.generate_slug()

            record = {
                "slug": slug,
                "url": url,
                "title": title or "",
                "created_at": time.time(),
                "expires_at": expires_at,
                "clicks": 0,
                "last_clicked": None,
                "click_log": [],
                "active": True,
            }
            self.links[slug] = record
            self._flush()
            return record

    def get(self, slug):
        with self.lock:
            if slug in self.links:
                return self.links[slug]
            lowered = slug.lower()
            for key, rec in self.links.items():
                if key.lower() == lowered:
                    return rec
            return None

    def delete(self, slug):
        with self.lock:
            rec = self.get(slug)
            if not rec:
                return False
            del self.links[rec["slug"]]
            self._flush()
            return True

    def set_active(self, slug, active):
        with self.lock:
            rec = self.get(slug)
            if not rec:
                return None
            rec["active"] = bool(active)
            self._flush()
            return rec

    def record_click(self, slug, meta):
        with self.lock:
            rec = self.get(slug)
            if not rec:
                return None
            rec["clicks"] = int(rec.get("clicks", 0)) + 1
            rec["last_clicked"] = time.time()
            log = rec.setdefault("click_log", [])
            log.append(meta)
            if len(log) > MAX_CLICKS_STORED:
                del log[:-MAX_CLICKS_STORED]
            self._flush()
            return rec

    def all(self):
        with self.lock:
            return sorted(
                self.links.values(), key=lambda r: r.get("created_at", 0), reverse=True
            )

    def stats(self):
        with self.lock:
            rows = list(self.links.values())
        now = time.time()
        active = [
            r
            for r in rows
            if r.get("active", True)
            and not (r.get("expires_at") and r["expires_at"] < now)
        ]
        return {
            "total_links": len(rows),
            "active_links": len(active),
            "total_clicks": sum(int(r.get("clicks", 0)) for r in rows),
            "top_link": max(rows, key=lambda r: r.get("clicks", 0), default=None),
        }


STORE = Store(STORE_PATH)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def normalize_url(raw):
    """Validate/clean a destination URL. Returns (url, error)."""
    if not isinstance(raw, str):
        return None, "URL is required"
    url = raw.strip()
    if not url:
        return None, "URL is required"
    if len(url) > 4000:
        return None, "URL is too long (4000 characters max)"
    if any(ch in url for ch in ("\n", "\r", "\t", " ")):
        return None, "URL cannot contain spaces or line breaks"
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", url):
        url = "https://" + url
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return None, "Only http and https links are supported"
    if not parsed.netloc:
        return None, "That doesn't look like a valid link"
    host = parsed.hostname or ""
    if "." not in host and host.lower() not in ("localhost",):
        return None, "That doesn't look like a valid link"
    return url, None


def public_base(handler):
    """Best-effort public origin, honouring the preview/proxy host."""
    override = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if override:
        return override
    fwd_host = handler.headers.get("X-Forwarded-Host")
    fwd_proto = handler.headers.get("X-Forwarded-Proto")
    host = (fwd_host or handler.headers.get("Host") or "localhost:8000").split(",")[0].strip()
    if not HOST_RE.match(host):
        host = "localhost:8000"
    proto = (fwd_proto or "").split(",")[0].strip() or "http"
    # Anything hitting a public hostname is served over https in practice.
    if host.split(":")[0] not in ("localhost", "127.0.0.1") and not proto:
        proto = "https"
    return f"{proto}://{host}"


def serialize(rec, base):
    now = time.time()
    expired = bool(rec.get("expires_at") and rec["expires_at"] < now)
    return {
        "slug": rec["slug"],
        "url": rec["url"],
        "title": rec.get("title", ""),
        "short_url": f"{base}/{rec['slug']}",
        "created_at": rec.get("created_at"),
        "expires_at": rec.get("expires_at"),
        "expired": expired,
        "active": rec.get("active", True) and not expired,
        "clicks": int(rec.get("clicks", 0)),
        "last_clicked": rec.get("last_clicked"),
        "click_log": rec.get("click_log", [])[-40:],
    }


def qr_svg(text, scale=8, border=2):
    """Render a QR code as a crisp, self-contained SVG string."""
    if qrcode is None:
        raise RuntimeError("QR support unavailable")
    qr = qrcode.QRCode(box_size=1, border=border, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    n = len(matrix)
    size = n * scale
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 {size} {size}" shape-rendering="crispEdges" role="img" '
        f'aria-label="QR code">',
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>',
        '<path fill="#111318" d="',
    ]
    for y, row in enumerate(matrix):
        x = 0
        while x < n:
            if row[x]:
                start = x
                while x < n and row[x]:
                    x += 1
                parts.append(f"M{start * scale} {y * scale}h{(x - start) * scale}v{scale}h-{(x - start) * scale}z")
            else:
                x += 1
    parts.append('"/></svg>')
    return "".join(parts)


# --------------------------------------------------------------------------- #
# request handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "Snip/1.0"
    protocol_version = "HTTP/1.1"

    # ---- low level helpers ----
    def _drain_body(self):
        """Consume any unread request body so keep-alive doesn't desync."""
        if getattr(self, "_body_consumed", False):
            return
        self._body_consumed = True
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        remaining = max(0, min(length, 2_000_000))
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    def _send(self, status, body=b"", content_type="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self._drain_body()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # client hung up; nothing to do

    def _json(self, status, payload, extra=None):
        self._send(status, json.dumps(payload, ensure_ascii=False), extra=extra)

    def _error(self, status, message):
        self._json(status, {"error": message})

    def _body(self):
        self._body_consumed = True
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > 1_000_000:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def handle_one_request(self):
        self._body_consumed = False
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---- routing ----
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)

        if path in ("/", "/index.html"):
            return self._serve_index()
        if path == "/favicon.ico":
            return self._send(204, b"", content_type="image/x-icon")
        if path == "/health":
            return self._json(200, {"ok": True})
        if path == "/api/links":
            base = public_base(self)
            return self._json(
                200,
                {
                    "links": [serialize(r, base) for r in STORE.all()],
                    "stats": STORE.stats(),
                    "base": base,
                },
            )
        if path.startswith("/api/qr/"):
            return self._qr(path[len("/api/qr/"):])
        if path.rstrip("/") == "/api/links":
            return self._json(405, {"error": "Method not allowed"})
        if path.startswith("/api/"):
            return self._error(404, "Unknown endpoint")
        return self._resolve(path, parsed)

    def _serve_index(self):
        try:
            with open(INDEX_PATH, "rb") as fh:
                html = fh.read()
        except OSError:
            return self._error(500, "index.html missing")
        self._send(
            200,
            html,
            content_type="text/html; charset=utf-8",
            extra={"Cache-Control": "no-cache"},
        )

    def _qr(self, slug):
        rec = STORE.get(slug[:-4] if slug.endswith(".svg") else slug)
        if not rec:
            return self._error(404, "Link not found")
        target = f"{public_base(self)}/{rec['slug']}"
        try:
            svg = qr_svg(target)
        except Exception:
            return self._error(500, "Could not render QR code")
        self._send(
            200,
            svg,
            content_type="image/svg+xml; charset=utf-8",
            extra={
                "Cache-Control": "no-cache",
                "Content-Disposition": f'inline; filename="qr-{rec["slug"]}.svg"',
            },
        )

    def _resolve(self, path, parsed):
        slug = path.strip("/")
        if not slug or "/" in slug:
            return self._error(404, "Not found")
        rec = STORE.get(slug)
        if not rec:
            return self._send(
                404,
                NOT_FOUND_HTML.replace("{{slug}}", escape_html(slug)),
                content_type="text/html; charset=utf-8",
            )
        now = time.time()
        if rec.get("expires_at") and rec["expires_at"] < now:
            return self._send(
                410,
                GONE_HTML.replace("{{slug}}", escape_html(rec["slug"])),
                content_type="text/html; charset=utf-8",
            )
        if not rec.get("active", True):
            return self._send(
                410,
                GONE_HTML.replace("{{slug}}", escape_html(rec["slug"])).replace(
                    "This link has expired", "This link has been disabled"
                ),
                content_type="text/html; charset=utf-8",
            )
        STORE.record_click(
            rec["slug"],
            {
                "at": now,
                "referer": (self.headers.get("Referer") or "")[:300],
                "ua": (self.headers.get("User-Agent") or "")[:300],
            },
        )
        self._send(302, b"", extra={"Location": rec["url"], "Cache-Control": "no-store"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/api/shorten":
            return self._shorten()
        if path.startswith("/api/links/"):
            parts = path.split("/")
            if len(parts) == 4:
                return self._toggle(parts[3])
        return self._error(404, "Unknown endpoint")

    def _shorten(self):
        data = self._body()
        url, err = normalize_url(data.get("url"))
        if err:
            return self._error(400, err)

        slug = (data.get("slug") or data.get("alias") or "").strip()
        slug = slug.lstrip("/") if slug else ""

        expires_at = None
        expires_in = data.get("expires_in") or data.get("expires_days")
        if expires_in not in (None, "", 0, "0"):
            try:
                days = float(expires_in)
            except (TypeError, ValueError):
                return self._error(400, "Expiry must be a number of days")
            if days <= 0:
                return self._error(400, "Expiry must be greater than 0 days")
            if days > 3650:
                return self._error(400, "Expiry cannot be longer than 10 years")
            expires_at = time.time() + days * 86400

        base = public_base(self)
        # Guard against linking the shortener to itself.
        if url.startswith(base + "/"):
            rest = url[len(base) + 1:]
            if "/" not in rest and STORE.get(rest):
                return self._error(400, "You cannot shorten one of your own short links")

        try:
            rec = STORE.create(url, slug or None, data.get("title"), expires_at)
        except ValueError as exc:
            return self._error(409, str(exc))
        except RuntimeError as exc:
            return self._error(500, str(exc))
        return self._json(201, {"link": serialize(rec, base)})

    def _toggle(self, slug):
        data = self._body()
        if "active" not in data:
            return self._error(400, "Provide 'active': true/false")
        rec = STORE.set_active(slug, data["active"])
        if not rec:
            return self._error(404, "Link not found")
        return self._json(200, {"link": serialize(rec, public_base(self))})

    def do_DELETE(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if path.startswith("/api/links/"):
            slug = path.split("/")[-1]
            if STORE.delete(slug):
                return self._json(200, {"deleted": slug})
            return self._error(404, "Link not found")
        return self._error(404, "Unknown endpoint")


def escape_html(text):
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


NOT_FOUND_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Link not found · Snip</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;
font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
background:radial-gradient(1200px 600px at 50% -10%,#1d2433 0%,#0b0d12 60%);color:#e8ecf4}
.card{max-width:460px;text-align:center;background:rgba(255,255,255,.04);
border:1px solid rgba(255,255,255,.09);border-radius:24px;padding:44px 36px;
box-shadow:0 30px 80px rgba(0,0,0,.5)}
.badge{font-size:44px;margin-bottom:8px}
h1{margin:8px 0 10px;font-size:26px;letter-spacing:-.02em}
p{margin:0 0 6px;color:#9aa6bd;line-height:1.6;font-size:15px}
code{background:rgba(255,255,255,.08);padding:3px 8px;border-radius:7px;color:#c9d4ea;font-size:14px}
a.btn{display:inline-block;margin-top:24px;padding:13px 26px;border-radius:12px;font-weight:650;
font-size:15px;text-decoration:none;color:#0b0d12;
background:linear-gradient(135deg,#8ef0c8,#63d2ff)}
</style></head><body><div class="card">
<div class="badge">🔍</div><h1>Link not found</h1>
<p>Nothing lives at <code>/{{slug}}</code>.</p>
<p>It may have been deleted, or the address was mistyped.</p>
<a class="btn" href="/">Make a short link</a>
</div></body></html>"""

GONE_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Link unavailable · Snip</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;
font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
background:radial-gradient(1200px 600px at 50% -10%,#2a2030 0%,#0b0d12 60%);color:#e8ecf4}
.card{max-width:460px;text-align:center;background:rgba(255,255,255,.04);
border:1px solid rgba(255,255,255,.09);border-radius:24px;padding:44px 36px;
box-shadow:0 30px 80px rgba(0,0,0,.5)}
.badge{font-size:44px;margin-bottom:8px}
h1{margin:8px 0 10px;font-size:26px;letter-spacing:-.02em}
p{margin:0 0 6px;color:#9aa6bd;line-height:1.6;font-size:15px}
code{background:rgba(255,255,255,.08);padding:3px 8px;border-radius:7px;color:#c9d4ea;font-size:14px}
a.btn{display:inline-block;margin-top:24px;padding:13px 26px;border-radius:12px;font-weight:650;
font-size:15px;text-decoration:none;color:#0b0d12;
background:linear-gradient(135deg,#8ef0c8,#63d2ff)}
</style></head><body><div class="card">
<div class="badge">⌛</div><h1>This link has expired</h1>
<p><code>/{{slug}}</code> is no longer active.</p>
<p>The person who created it set an expiry date.</p>
<a class="btn" href="/">Make a new short link</a>
</div></body></html>"""


def main():
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    print(f"Snip running on http://{host}:{port}", flush=True)
    print(f"Links stored at: {STORE_PATH}", flush=True)
    if os.environ.get("DATA_DIR") is None:
        print(
            "[warning] DATA_DIR not set - on a host with an ephemeral filesystem "
            "(e.g. Render free tier) links are lost on redeploy.",
            flush=True,
        )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
