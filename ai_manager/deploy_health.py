"""The deploy health check's logged-in session, created and removed by the app itself.

scripts/deploy.py used to INSERT a fake row into the live `sessions` table from the deploy process while the service
ran (and DELETE it afterwards): a second writer into a live database. Now the running app does both writes.

At startup the app stores a random secret in its own `settings` table (a new one at every start). The deploy reads it
through a read-only connection (the access it already needs for the idle check) and presents it, in the
`X-Deploy-Health-Secret` header, to two routes that exist only for it:

  POST /api/deploy/health-session         -> {"token": ...}: a session that lives 60 seconds
  POST /api/deploy/health-session/close   -> deletes that session (header `X-Deploy-Health-Token`)

Both answer only a direct loopback caller that carries no proxy header (Tailscale Serve, cloudflared and every other
forwarder add one) AND the secret; anything else gets 404, as if the route did not exist. The session is a normal one
(same table, same cookie path), so the deploy's `/api/portfolio` request still exercises the real authentication.
"""
import hashlib
import hmac
import ipaddress
import json
import secrets
import sqlite3
import time
from contextlib import closing


def digest(value: str) -> str:  # same as auth.digest; standard library only, because scripts/deploy.py imports this module
    return hashlib.sha256(value.encode()).hexdigest()


KEY = "deploy_health_secret"
SECRET_HEADER, TOKEN_HEADER = "x-deploy-health-secret", "x-deploy-health-token"
PATH = "/api/deploy/health-session"
LIFETIME = 60
CSRF_PREFIX = "deploy-health:"
# A request that went through any forwarder is not a local deploy check.
FORWARDED = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "x-real-ip", "forwarded",
             "via", "cf-connecting-ip", "cf-ray", "tailscale-user-login", "tailscale-user-name")


def issue(db) -> str:
    """Store a fresh secret (replacing the last one) and return it. Done once per app start."""
    secret = secrets.token_urlsafe(32)
    db.run("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
           (KEY, json.dumps(secret)))
    return secret


def is_local(request) -> bool:
    """A direct loopback connection with no forwarding header."""
    peer = request.client.host if request.client else ""
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback and not any(name in request.headers for name in FORWARDED)


def allowed(request, secret: str) -> bool:
    given = request.headers.get(SECRET_HEADER, "")
    return bool(secret) and is_local(request) and hmac.compare_digest(given.encode(), secret.encode())


def open_session(db) -> str:
    """Create the short-lived session; expired health sessions are removed with it."""
    token = secrets.token_urlsafe(32)
    now = time.time()
    with db.transaction() as conn:
        conn.execute("DELETE FROM sessions WHERE csrf LIKE ? AND expires_at < ?", (CSRF_PREFIX + "%", now))
        conn.execute("INSERT INTO sessions VALUES(?,?,?)",
                     (digest(token), CSRF_PREFIX + secrets.token_hex(16), now + LIFETIME))
    return token


def close_session(db, token: str) -> None:
    """Delete only a health session, never a login."""
    db.run("DELETE FROM sessions WHERE token_hash=? AND csrf LIKE ?", (digest(token or ""), CSRF_PREFIX + "%"))


def read_secret(path) -> str | None:
    """Deploy side: the secret of the app that owns database `path`, read-only (never writes)."""
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
        return json.loads(row[0]) if row else None
    except (sqlite3.Error, ValueError):
        return None
