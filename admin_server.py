"""
MemPalace Admin Server — manages Bearer tokens used by the MCP bridge.

Port : 7892, HTTPS, reachable on the LAN (never add it to the Cloudflare Tunnel)
Auth : login page (ADMIN_USER / ADMIN_PASSWORD) → HttpOnly, Secure, SameSite=Strict
       session cookie. Per-IP lockout after repeated failures.
TLS  : self-signed certificate generated on first start into /palace/certs
       (persisted on the host volume). Replace cert.pem/key.pem with your own to
       avoid the browser warning.
"""

import html
import ipaddress
import logging
import os
import secrets
import subprocess
import time
import uuid
from contextlib import asynccontextmanager

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

import common
from common import db, iso, in_days

logging.basicConfig(level=logging.INFO, format="%(asctime)s [ADMIN] %(levelname)s %(message)s")
logger = logging.getLogger("admin")

ADMIN_USER     = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
PORT           = int(os.environ.get("ADMIN_PORT", "7892"))
CERT_DIR       = os.environ.get("ADMIN_CERT_DIR", "/palace/certs")
CERT_FILE      = os.path.join(CERT_DIR, "cert.pem")
KEY_FILE       = os.path.join(CERT_DIR, "key.pem")
TLS_HOSTS      = [h.strip() for h in os.environ.get("ADMIN_TLS_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]
SESSION_HOURS  = float(os.environ.get("ADMIN_SESSION_HOURS", "8"))
COOKIE         = "__Host-mp_admin"
# Only these networks may reach the admin portal at all (default: private LAN ranges).
ALLOWED_NETS   = [ipaddress.ip_network(n.strip(), strict=False) for n in os.environ.get(
    "ADMIN_ALLOWED_CIDRS", "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128,fc00::/7").split(",") if n.strip()]

ADMIN_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
             "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
             "font-src https://fonts.gstatic.com; img-src 'self' data:; "
             "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

# session id → expiry (monotonic). In memory: a restart logs everyone out.
_sessions: dict[str, float] = {}
limiter = common.LoginLimiter()


# ── TLS ──────────────────────────────────────────────────────────────────────

def ensure_certificate() -> None:
    if os.path.isfile(CERT_FILE) and os.path.isfile(KEY_FILE):
        return
    os.makedirs(CERT_DIR, exist_ok=True)
    san = ",".join(
        (f"IP:{h}" if h.replace(".", "").isdigit() or ":" in h else f"DNS:{h}") for h in TLS_HOSTS
    )
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-days", "825", "-subj", "/CN=MemPalace Admin",
         "-addext", f"subjectAltName={san}",
         "-keyout", KEY_FILE, "-out", CERT_FILE],
        check=True, capture_output=True,
    )
    os.chmod(KEY_FILE, 0o600)
    logger.warning(f"Generated self-signed admin certificate for {san} in {CERT_DIR}")


def cert_fingerprint() -> str:
    out = subprocess.run(["openssl", "x509", "-in", CERT_FILE, "-noout", "-fingerprint", "-sha256"],
                         check=True, capture_output=True, text=True).stdout.strip()
    return out.split("=", 1)[-1]


# ── App ──────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    common.require_strong_secret("ADMIN_PASSWORD", ADMIN_PASSWORD)
    common.init_db()
    yield


app = FastAPI(title="MemPalace Admin", docs_url=None, redoc_url=None,
              openapi_url=None, lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    try:
        allowed = any(ipaddress.ip_address(_peer(request)) in n for n in ALLOWED_NETS)
    except ValueError:
        allowed = False
    if not allowed:
        logger.warning(f"Refused admin request from {_peer(request)} (not in ADMIN_ALLOWED_CIDRS)")
        return HTMLResponse("Forbidden", status_code=403)
    response = await call_next(request)
    for k, v in common.BASE_SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    response.headers.setdefault("Content-Security-Policy", ADMIN_CSP)
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _peer(request: Request) -> str:
    # No proxy in front of the admin port: use the TCP peer, never forwarded headers.
    return request.client.host if request.client else "unknown"


def _valid_session(request: Request) -> bool:
    sid = request.cookies.get(COOKIE, "")
    exp = _sessions.get(sid)
    if not exp:
        return False
    if exp < time.monotonic():
        _sessions.pop(sid, None)
        return False
    return True


def require_admin(request: Request):
    if not _valid_session(request):
        raise HTTPException(status_code=401, detail="Not logged in")
    # CSRF defence in depth (the cookie is already SameSite=Strict).
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")
        if origin and origin.split("://", 1)[-1] != request.headers.get("host", ""):
            raise HTTPException(status_code=403, detail="Cross-origin request refused")


# ── Login / logout ───────────────────────────────────────────────────────────

LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sign in — MemPalace Admin</title>
<style>
  *{margin:0;padding:0;box-sizing:border-box}
  body{background:#0a0a0f;color:#e0e0e0;font-family:system-ui,-apple-system,"Segoe UI",sans-serif;
       display:flex;align-items:center;justify-content:center;min-height:100vh;padding:1rem}
  .card{background:#12121a;border:1px solid #1e1e2e;border-radius:16px;padding:2.5rem;max-width:380px;width:100%}
  .logo{font-size:1.5rem;font-weight:700;color:#a78bfa}
  .sub{font-size:.85rem;color:#777;margin:.25rem 0 2rem}
  label{display:block;font-size:.85rem;color:#999;margin:1rem 0 .4rem}
  input{width:100%;padding:.7rem 1rem;background:#0a0a0f;border:1px solid #2a2a3e;border-radius:8px;
        color:#e0e0e0;font-size:.95rem;outline:none;font-family:inherit}
  input:focus{border-color:#a78bfa}
  button{width:100%;margin-top:1.5rem;padding:.75rem;border:none;border-radius:8px;background:#7c3aed;
         color:#fff;font-size:.95rem;font-weight:600;cursor:pointer;font-family:inherit}
  button:hover{background:#6d28d9}
  .error{color:#f87171;font-size:.85rem;margin-top:1rem}
</style></head><body>
<form class="card" method="POST" action="/login">
  <div class="logo">MemPalace</div>
  <div class="sub">Token Vault — sign in</div>
  <label for="u">Username</label>
  <input id="u" name="username" autocomplete="username" required autofocus value="{USERNAME}">
  <label for="p">Password</label>
  <input id="p" name="password" type="password" autocomplete="current-password" required>
  {ERROR}
  <button type="submit">Sign in</button>
</form></body></html>"""


def _login_page(error: str = "", username: str = "", status: int = 200) -> HTMLResponse:
    page = (LOGIN_HTML
            .replace("{USERNAME}", html.escape(username, quote=True))
            .replace("{ERROR}", f'<div class="error">{html.escape(error)}</div>' if error else ""))
    return HTMLResponse(page, status_code=status)


@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    if _valid_session(request):
        return RedirectResponse("/", status_code=303)
    return _login_page()


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    username, password = str(form.get("username", ""))[:200], str(form.get("password", ""))
    ip = _peer(request)
    if limiter.blocked(ip):
        return _login_page("Too many failed attempts. Try again in 15 minutes.", username, 429)
    ok = (common.check_password(username, ADMIN_USER) &
          common.check_password(password, ADMIN_PASSWORD))
    if not ok:
        limiter.fail(ip)
        logger.warning(f"Admin login failed from {ip}")
        return _login_page("Incorrect username or password.", username, 401)
    limiter.success(ip)
    # Drop expired sessions; issue a fresh id (no fixation).
    t = time.monotonic()
    for sid, exp in list(_sessions.items()):
        if exp < t:
            _sessions.pop(sid, None)
    sid = secrets.token_urlsafe(32)
    _sessions[sid] = t + SESSION_HOURS * 3600
    logger.info(f"Admin login from {ip}")
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, sid, max_age=int(SESSION_HOURS * 3600), path="/",
                    secure=True, httponly=True, samesite="strict")
    return resp


@app.post("/logout")
async def logout(request: Request):
    _sessions.pop(request.cookies.get(COOKIE, ""), None)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return resp


# ── UI + API ─────────────────────────────────────────────────────────────────

class TokenCreate(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    expires_days: int | None = Field(default=None, ge=1, le=3650)


_PUBLIC_COLS = "id, label, token_hint, kind, grant_id, created_at, last_used, expires_at, active"


@app.get("/", response_class=HTMLResponse)
async def ui(request: Request):
    if not _valid_session(request):
        return RedirectResponse("/login", status_code=303)
    path = os.path.join(os.path.dirname(__file__), "static", "admin.html")
    with open(path, encoding="utf-8") as f:
        return f.read()


@app.get("/api/tokens")
async def list_tokens(_: None = Depends(require_admin)):
    # Hide OAuth access tokens that were superseded by a refresh and have expired.
    with db() as conn:
        rows = conn.execute(
            f"SELECT {_PUBLIC_COLS} FROM tokens "
            "WHERE NOT (kind='oauth' AND expires_at IS NOT NULL AND expires_at < ?) "
            "ORDER BY created_at DESC",
            (iso(),),
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/tokens", status_code=201)
async def create_token(body: TokenCreate, _: None = Depends(require_admin)):
    token_id = str(uuid.uuid4())
    raw = common.new_access_token()
    created = iso()
    expires = in_days(body.expires_days) if body.expires_days else None
    label = body.label.strip()
    with db() as conn:
        conn.execute(
            "INSERT INTO tokens (id, label, token_hash, token_hint, kind, grant_id, created_at, expires_at, active) "
            "VALUES (?,?,?,?,?,?,?,?,1)",
            (token_id, label, common.hash_token(raw), common.token_hint(raw), "manual",
             token_id, created, expires),
        )
    logger.info(f"Token created: {label!r}")
    # The raw token is returned once and never stored.
    return {"id": token_id, "label": label, "token": raw, "token_hint": common.token_hint(raw),
            "kind": "manual", "created_at": created, "expires_at": expires,
            "last_used": None, "active": 1}


def _grant_of(conn, token_id: str) -> str:
    row = conn.execute("SELECT grant_id FROM tokens WHERE id=?", (token_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Token not found")
    return row["grant_id"] or token_id


@app.patch("/api/tokens/{token_id}/revoke")
async def revoke_token(token_id: str, _: None = Depends(require_admin)):
    # Revoking an OAuth token revokes the whole grant, refresh tokens included,
    # so the client cannot silently mint a new access token.
    with db() as conn:
        grant = _grant_of(conn, token_id)
        conn.execute("UPDATE tokens SET active=0 WHERE id=? OR grant_id=?", (token_id, grant))
        conn.execute("DELETE FROM oauth_refresh_tokens WHERE family_id=?", (grant,))
    return {"revoked": True}


@app.patch("/api/tokens/{token_id}/activate")
async def activate_token(token_id: str, _: None = Depends(require_admin)):
    with db() as conn:
        _grant_of(conn, token_id)
        conn.execute("UPDATE tokens SET active=1 WHERE id=?", (token_id,))
    return {"activated": True}


@app.delete("/api/tokens/{token_id}")
async def delete_token(token_id: str, _: None = Depends(require_admin)):
    with db() as conn:
        # Deleting any token of an OAuth grant removes the whole grant.
        grant = _grant_of(conn, token_id)
        conn.execute("DELETE FROM tokens WHERE id=? OR grant_id=?", (token_id, grant))
        conn.execute("DELETE FROM oauth_refresh_tokens WHERE family_id=?", (grant,))
    return {"deleted": True}


if __name__ == "__main__":
    ensure_certificate()
    logger.warning(f"Admin certificate SHA-256 fingerprint: {cert_fingerprint()} "
                   "— compare with your browser's certificate details before signing in")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info",
                proxy_headers=False, server_header=False,
                ssl_certfile=CERT_FILE, ssl_keyfile=KEY_FILE)
