import hashlib
import hmac
import os
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from .config import Settings
from .db import Database

# Disposable test data only (tests/conftest.py sets it, server subprocesses inherit it): argon2's default 64 MiB x 4 lanes
# costs ~85 ms per hash and much more on a loaded host, ~8 s of the smoke suite. The app itself never sets this.
WEAK_HASH_ENV = "AI_MANAGER_TEST_WEAK_PASSWORD_HASH"


def password_hasher() -> PasswordHasher:
    if os.environ.get(WEAK_HASH_ENV, "").strip() == "1":
        return PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    return PasswordHasher()


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def valid_password(password: str) -> bool:
    try:
        password.encode()  # a lone surrogate cannot be hashed, and the codec's own error would quote it
    except UnicodeEncodeError:
        return False
    return 12 <= len(password) <= 1024


class Auth:
    def __init__(self, db: Database, settings: Settings):
        self.db, self.settings = db, settings
        self.hasher = password_hasher()
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))

    def bootstrap(self):
        if self.db.one("SELECT id FROM owner"):
            return
        path = self.settings.data_dir / "setup-token"
        # No web signup without possession of a local, private one-use token.
        if not path.exists():
            token = secrets.token_urlsafe(32)
            with path.open("x") as stream:
                path.chmod(0o600)
                stream.write(token)
            self.db.set_setting("setup_token_hash", digest(token))

    def setup(self, username, password, token=None):
        if not username or len(username) > 80 or not valid_password(password):
            raise ValueError("Use a username and a password of 12–1024 characters")
        password_hash = self.hasher.hash(password)
        with self.db.transaction() as conn:
            if conn.execute("SELECT id FROM owner").fetchone():
                raise ValueError("Owner account already exists")
            if token is not None:
                row = conn.execute("SELECT value FROM settings WHERE key='setup_token_hash'").fetchone()
                import json

                if not row or not hmac.compare_digest(digest(token), json.loads(row["value"])):
                    raise ValueError("Invalid setup token")
            conn.execute("INSERT INTO owner VALUES(1,?,?)", (username, password_hash))
            conn.execute("DELETE FROM settings WHERE key='setup_token_hash'")
            self.db.event(conn, "owner.created", {})
        (self.settings.data_dir / "setup-token").unlink(missing_ok=True)

    def change_password(self, token, password) -> bool:
        """Set the owner's password from the signed-in session `token` and sign out every other one.

        False, and nothing changed, when that session is no longer valid. The old password is not asked for: this is
        how an owner who forgot it gets back in, so any signed-in device can do it (docs/SECURITY.md).
        """
        if not valid_password(password):
            raise ValueError("Use a password of 12–1024 characters")
        password_hash = self.hasher.hash(password)
        current = digest(token or "")
        with self.db.transaction() as conn:
            # Recheck under the write lock: the session may have been revoked while the password was hashed.
            if not conn.execute(
                "SELECT 1 FROM sessions WHERE token_hash=? AND expires_at>?", (current, time.time())
            ).fetchone():
                return False
            if not conn.execute("UPDATE owner SET password_hash=? WHERE id=1", (password_hash,)).rowcount:
                raise ValueError("There is no owner account")
            conn.execute("DELETE FROM sessions WHERE token_hash<>?", (current,))
            self.db.event(conn, "owner.password_changed", {})
        return True

    def throttle(self, ip):
        """Count one login or setup attempt from ip; ValueError when it or everyone together is over the limit."""
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM login_attempts WHERE at < ?", (now - 900,))
            # Global ceiling also limits attacks rotating client IPs.
            if (
                conn.execute("SELECT count(*) FROM login_attempts WHERE ip=?", (ip,)).fetchone()[0] >= 10
                or conn.execute("SELECT count(*) FROM login_attempts").fetchone()[0] >= 100
            ):
                raise ValueError("Too many attempts; try again in 15 minutes")
            conn.execute("INSERT INTO login_attempts VALUES(?,?)", (ip, now))

    def login(self, username, password, ip, host=""):
        """The one owner account, by its login name or by the short name set for `host` (Settings.login_aliases)."""
        now = time.time()
        self.throttle(ip)
        owner = self.db.one("SELECT * FROM owner")
        try:
            self.hasher.verify(owner["password_hash"] if owner else self.dummy_hash, password)
            names = [owner["username"]] if owner else []
            if alias := self.settings.login_aliases.get((host or "").lower().rstrip(".")):
                names.append(alias)
            valid = owner and any([hmac.compare_digest(name.encode(), username.encode()) for name in names])
        except VerificationError:
            valid = False
        if not valid:
            raise ValueError("Invalid username or password")
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.db.transaction() as conn:
            # A password changed since the check above must not leave a session opened with the old one.
            if not conn.execute("SELECT 1 FROM owner WHERE password_hash=?", (owner["password_hash"],)).fetchone():
                raise ValueError("Invalid username or password")
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO sessions VALUES(?,?,?)", (digest(token), csrf, now + self.settings.session_seconds)
            )
            self.db.event(conn, "owner.login", {})
        return token, csrf

    def session(self, token):
        return self.db.one(
            "SELECT csrf,expires_at FROM sessions WHERE token_hash=? AND expires_at>?",
            (digest(token or ""), time.time()),
        )

    def renew_session(self, token):
        """Renew at most hourly; the caller must also refresh the browser cookie.

        Expiry minus lifetime is the last renewal time, including for sessions
        created before sliding expiry. Short configured lifetimes renew halfway.
        """
        if not token:
            return False
        now = time.time()
        lifetime = self.settings.session_seconds
        due = now + lifetime - min(3600, lifetime / 2)
        params = (digest(token), now, due)
        # Keep ordinary requests read-only. Recheck under the write lock so
        # concurrent requests renew once and logout/revocation cannot resurrect a session.
        if not self.db.one(
            "SELECT 1 FROM sessions WHERE token_hash=? AND expires_at>? AND expires_at<=?", params
        ):
            return False
        with self.db.transaction() as conn:
            return conn.execute(
                "UPDATE sessions SET expires_at=? WHERE token_hash=? AND expires_at>? AND expires_at<=?",
                (now + lifetime, *params),
            ).rowcount == 1

    def logout(self, token):
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (digest(token or ""),))
            self.db.event(conn, "owner.logout", {})
