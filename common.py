"""
Shared helpers for the MemPalace bridge and admin server.

- SQLite access (WAL mode, busy timeout, connections always closed)
- Schema creation + idempotent migrations (safe when both services start at once)
- Token hashing: only SHA-256 hashes of bearer tokens are stored
- A small in-memory failed-login limiter
- Startup checks for secrets
"""

import hashlib
import ipaddress
import logging
import os
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get("DB_PATH", "/palace/tokens.db")

SCHEMA_VERSION = 2

# Passwords that must never be accepted at startup.
_WEAK_PASSWORDS = {"", "changeme", "change_this_to_a_strong_password", "admin", "password"}
MIN_PASSWORD_LEN = 16


# ── Time ─────────────────────────────────────────────────────────────────────

def now() -> datetime:
    return datetime.now(timezone.utc)

def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat()

def in_days(days: float) -> str:
    return iso(now() + timedelta(days=days))


# ── Tokens ───────────────────────────────────────────────────────────────────

def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def new_access_token() -> str:
    return f"mp_{secrets.token_urlsafe(32)}"

def new_refresh_token() -> str:
    return f"mpr_{secrets.token_urlsafe(32)}"

def token_hint(raw: str) -> str:
    """What the admin UI may show: a prefix and the last 4 characters."""
    return f"{raw[:3]}…{raw[-4:]}"


# ── Database ─────────────────────────────────────────────────────────────────

@contextmanager
def db():
    """Yield a connection inside a transaction; commit on success, always close."""
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _columns(conn, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def init_db() -> None:
    """Create/upgrade the schema. Idempotent and safe to run from both services."""
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    # WAL must be set outside a transaction.
    c = sqlite3.connect(DB_PATH, timeout=15)
    try:
        c.execute("PRAGMA journal_mode=WAL")
    finally:
        c.close()

    with db() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        # v1 → v2: replace plaintext tokens with hashes, add expiry.
        if "tokens" in tables and "token" in _columns(conn, "tokens"):
            logger.warning("Migrating tokens table: hashing stored tokens")
            rows = conn.execute(
                "SELECT id, label, token, created_at, last_used, active FROM tokens"
            ).fetchall()
            conn.execute("ALTER TABLE tokens RENAME TO tokens_v1")
            tables.discard("tokens")
            _create_tokens(conn)
            for r in rows:
                conn.execute(
                    "INSERT INTO tokens (id, label, token_hash, token_hint, kind, grant_id, created_at, "
                    "last_used, expires_at, active) VALUES (?,?,?,?,?,?,?,?,NULL,?)",
                    (r["id"], r["label"], hash_token(r["token"]), token_hint(r["token"]),
                     "oauth" if r["label"].startswith("oauth:") else "manual",
                     r["id"], r["created_at"], r["last_used"], r["active"]),
                )
            conn.execute("DROP TABLE tokens_v1")
            logger.warning(f"Migrated {len(rows)} token(s) to hashed storage")
        elif "tokens" not in tables:
            _create_tokens(conn)

        # Auth codes are short-lived; the v1 layout pointed at a pre-issued token.
        # Recreating the table only drops codes that are at most 10 minutes old.
        if "oauth_auth_codes" in tables and "token_id" in _columns(conn, "oauth_auth_codes") \
                and "issued_token_id" not in _columns(conn, "oauth_auth_codes"):
            conn.execute("DROP TABLE oauth_auth_codes")
            tables.discard("oauth_auth_codes")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS oauth_clients (
                client_id     TEXT PRIMARY KEY,
                client_name   TEXT NOT NULL,
                redirect_uris TEXT NOT NULL,
                created_at    TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS oauth_auth_codes (
                code_hash             TEXT PRIMARY KEY,
                client_id             TEXT NOT NULL,
                redirect_uri          TEXT NOT NULL,
                code_challenge        TEXT NOT NULL,
                code_challenge_method TEXT NOT NULL DEFAULT 'S256',
                expires_at            TEXT NOT NULL,
                used                  INTEGER DEFAULT 0,
                issued_token_id       TEXT,
                created_at            TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
                token_hash  TEXT PRIMARY KEY,
                client_id   TEXT NOT NULL,
                access_id   TEXT NOT NULL,
                family_id   TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                used        INTEGER DEFAULT 0,
                created_at  TEXT NOT NULL
            )
        """)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def _create_tokens(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tokens (
            id          TEXT PRIMARY KEY,
            label       TEXT NOT NULL,
            token_hash  TEXT UNIQUE NOT NULL,
            token_hint  TEXT NOT NULL,
            kind        TEXT NOT NULL DEFAULT 'manual',
            grant_id    TEXT,
            created_at  TEXT NOT NULL,
            last_used   TEXT,
            expires_at  TEXT,
            active      INTEGER DEFAULT 1
        )
    """)


def lookup_token(raw: str) -> str | None:
    """Return the token id if `raw` is an active, unexpired token, stamping last_used."""
    if not raw or len(raw) > 256:
        return None
    h = hash_token(raw)
    with db() as conn:
        row = conn.execute(
            "SELECT id, expires_at FROM tokens WHERE token_hash=? AND active=1", (h,)
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] and datetime.fromisoformat(row["expires_at"]) < now():
            return None
        conn.execute("UPDATE tokens SET last_used=? WHERE id=?", (iso(), row["id"]))
        return row["id"]


def token_is_active(token_id: str) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT expires_at FROM tokens WHERE id=? AND active=1", (token_id,)
        ).fetchone()
    if not row:
        return False
    return not (row["expires_at"] and datetime.fromisoformat(row["expires_at"]) < now())


def cleanup_expired() -> None:
    """Drop expired auth codes/refresh tokens and OAuth access tokens expired > 30 days."""
    cutoff = iso(now() - timedelta(days=30))
    with db() as conn:
        conn.execute("DELETE FROM oauth_auth_codes WHERE expires_at < ?", (iso(),))
        conn.execute("DELETE FROM oauth_refresh_tokens WHERE expires_at < ?", (iso(),))
        conn.execute(
            "DELETE FROM tokens WHERE kind='oauth' AND expires_at IS NOT NULL AND expires_at < ?",
            (cutoff,),
        )


# ── Login throttling ─────────────────────────────────────────────────────────

class LoginLimiter:
    """
    Counts failed password attempts per client IP: `per_ip` failures within
    `window` seconds lock that IP for `lockout` seconds. There is deliberately no
    global lockout — it would let anyone lock the owner out. Distributed guessing
    is defeated by the password strength enforced at startup.
    """

    def __init__(self, per_ip=5, window=900, lockout=900):
        self.per_ip = per_ip
        self.window, self.lockout = window, lockout
        self._fails: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _prune(self, key: str, t: float) -> list[float]:
        lst = [x for x in self._fails.get(key, []) if t - x < self.window]
        self._fails[key] = lst
        return lst

    @staticmethod
    def _key(ip: str) -> str:
        # Group IPv6 clients by /64 so one allocation can't rotate past the limit.
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if addr.version == 6:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
        return ip

    def blocked(self, ip: str) -> bool:
        ip = self._key(ip)
        t = time.monotonic()
        return self._locked_until.get(ip, 0) > t

    def fail(self, ip: str) -> None:
        ip = self._key(ip)
        t = time.monotonic()
        lst = self._prune(ip, t)
        lst.append(t)
        if len(lst) >= self.per_ip:
            self._locked_until[ip] = t + self.lockout
            logger.warning(f"Login lockout engaged for {ip}")
        if len(self._fails) > 10000:        # bound memory under IP rotation
            self._fails = {k: v for k, v in self._fails.items() if v and t - v[-1] < self.window}

    def success(self, ip: str) -> None:
        self._fails.pop(self._key(ip), None)


class RateLimiter:
    """Fixed-window counter: at most `limit` events per `window` seconds per key."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        t = time.monotonic()
        lst = [x for x in self._hits.get(key, []) if t - x < self.window]
        if len(lst) >= self.limit:
            self._hits[key] = lst
            return False
        lst.append(t)
        self._hits[key] = lst
        return True


def _trusted_proxies() -> list:
    raw = os.environ.get("TRUSTED_PROXIES", "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128")
    return [ipaddress.ip_network(x.strip(), strict=False) for x in raw.split(",") if x.strip()]

TRUSTED_PROXIES = _trusted_proxies()


def client_ip(request) -> str:
    """
    Client IP for rate limiting. Forwarded headers (Cloudflare's CF-Connecting-IP,
    X-Forwarded-For) are honoured only when the TCP peer is a trusted proxy —
    cloudflared runs on the LAN — so a direct client cannot pick its own IP.
    """
    peer = request.client.host if request.client else "unknown"
    try:
        trusted = any(ipaddress.ip_address(peer) in n for n in TRUSTED_PROXIES)
    except ValueError:
        trusted = False
    if trusted:
        h = request.headers
        fwd = h.get("cf-connecting-ip") or h.get("x-forwarded-for", "").split(",")[0].strip()
        if fwd:
            return fwd
    return peer


# ── Startup checks ───────────────────────────────────────────────────────────

def require_strong_secret(name: str, value: str) -> None:
    if value.strip().lower() in _WEAK_PASSWORDS or len(value) < MIN_PASSWORD_LEN:
        logger.critical(
            f"{name} is missing, a default, or shorter than {MIN_PASSWORD_LEN} characters. "
            f"Set a strong value in .env and restart."
        )
        sys.exit(1)


def check_password(given: str, expected: str) -> bool:
    return secrets.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


# ── Security headers ─────────────────────────────────────────────────────────

BASE_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
