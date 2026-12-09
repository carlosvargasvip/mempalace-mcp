"""
MemPalace MCP Bridge — remote transport for the stdio MemPalace MCP server.

Port : 7891  (expose via Cloudflare Tunnel)
Auth : OAuth 2.1 + PKCE with refresh tokens (Claude.ai) and static Bearer tokens

Transports
  /mcp   Streamable HTTP (current MCP spec)  — POST / DELETE
  /sse   HTTP+SSE (legacy MCP spec)          — GET /sse + POST /messages

Each MCP session runs its own `python -m mempalace.mcp_server` subprocess.
"""

import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import sys
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlsplit

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

import common
from common import db, iso, in_days, now

logging.basicConfig(level=logging.INFO, format="%(asctime)s [MCP] %(levelname)s %(message)s")
logger = logging.getLogger("mcp_bridge")

PALACE_PATH      = os.environ.get("PALACE_PATH", "/palace/data")
PORT             = int(os.environ.get("MCP_PORT", "7891"))
ADMIN_PASSWORD   = os.environ.get("ADMIN_PASSWORD", "")
CONSENT_PASSWORD = os.environ.get("OAUTH_CONSENT_PASSWORD", "") or ADMIN_PASSWORD
PUBLIC_URL       = os.environ.get("PUBLIC_URL", "").rstrip("/")

ACCESS_TTL_DAYS   = float(os.environ.get("OAUTH_ACCESS_TOKEN_DAYS", "30"))
REFRESH_TTL_DAYS  = float(os.environ.get("OAUTH_REFRESH_TOKEN_DAYS", "180"))
MAX_SESSIONS      = int(os.environ.get("MAX_SESSIONS", "12"))
MAX_PER_GRANT     = int(os.environ.get("MAX_SESSIONS_PER_TOKEN", "6"))
IDLE_TIMEOUT      = int(os.environ.get("SESSION_IDLE_SECONDS", "1800"))
REQUEST_TIMEOUT   = int(os.environ.get("MCP_REQUEST_TIMEOUT", "300"))
MAX_BODY          = 1 * 1024 * 1024          # client → server message cap
STREAM_LIMIT      = 64 * 1024 * 1024         # server → client line cap (was 64 KB)

# Env vars never handed to the MemPalace subprocess.
_SECRET_ENV = {"ADMIN_PASSWORD", "OAUTH_CONSENT_PASSWORD", "ADMIN_USER"}

# Redirect hosts that get no "unrecognized destination" warning on the consent page.
KNOWN_REDIRECT_HOSTS = {"claude.ai", "claude.com", "localhost", "127.0.0.1", "::1"}
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_PKCE_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")

login_limiter    = common.LoginLimiter()
register_limiter = common.RateLimiter(limit=10, window=3600)
token_limiter    = common.RateLimiter(limit=60, window=60)


# ── Sessions ─────────────────────────────────────────────────────────────────

class Session:
    def __init__(self, grant_id: str, transport: str):
        self.id = str(uuid.uuid4())
        self.grant_id = grant_id
        self.transport = transport                 # "sse" | "http"
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.pending: dict[str, asyncio.Future] = {}
        self.last_active = asyncio.get_running_loop().time()
        self.proc: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task] = []
        self.closed = False
        self.write_lock = asyncio.Lock()

    async def start(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV}
        env["MEMPALACE_PALACE_PATH"] = PALACE_PATH
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "mempalace.mcp_server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=STREAM_LIMIT,
        )
        self._tasks = [
            asyncio.create_task(self._read_stdout()),
            asyncio.create_task(self._drain_stderr()),
        ]
        logger.info(f"Session opened  {self.id[:8]} ({self.transport}, pid {self.proc.pid})")

    def touch(self) -> None:
        self.last_active = asyncio.get_running_loop().time()

    async def _read_stdout(self) -> None:
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except ValueError:
                    logger.error(f"Session {self.id[:8]}: message exceeded {STREAM_LIMIT} bytes")
                    break
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                self.touch()
                if self.pending:
                    try:
                        msg = json.loads(text)
                    except json.JSONDecodeError:
                        msg = None
                    if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
                        fut = self.pending.pop(json.dumps(msg["id"]), None)
                        if fut and not fut.done():
                            fut.set_result(msg)
                            continue
                if self.transport == "sse":
                    await self.queue.put(text)
                else:
                    logger.debug(f"Session {self.id[:8]}: dropped unsolicited server message")
        finally:
            await self.close()

    async def _drain_stderr(self) -> None:
        # Must be read continuously or the subprocess blocks once the pipe fills.
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                logger.info(f"[{self.id[:8]}] {text[:500]}")

    async def send(self, message) -> None:
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        async with self.write_lock:
            self.proc.stdin.write(data)
            await self.proc.stdin.drain()
        self.touch()

    async def request(self, message: dict) -> dict:
        key = json.dumps(message["id"])
        fut = asyncio.get_running_loop().create_future()
        self.pending[key] = fut
        try:
            await self.send(message)
            return await asyncio.wait_for(fut, REQUEST_TIMEOUT)
        finally:
            self.pending.pop(key, None)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        _sessions.pop(self.id, None)
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("session closed"))
        self.pending.clear()
        await self.queue.put(None)
        current = asyncio.current_task()
        for t in self._tasks:
            if t is not current:
                t.cancel()
        logger.info(f"Session closed  {self.id[:8]}")


_sessions: dict[str, Session] = {}


async def open_session(grant_id: str, transport: str) -> Session | Response:
    if len(_sessions) >= MAX_SESSIONS:
        return Response("Too many sessions", status_code=429)
    if sum(1 for s in _sessions.values() if s.grant_id == grant_id) >= MAX_PER_GRANT:
        # Free the least recently used idle Streamable HTTP session for this grant.
        stale = sorted(
            (s for s in _sessions.values() if s.grant_id == grant_id and s.transport == "http"),
            key=lambda s: s.last_active,
        )
        if not stale:
            return Response("Too many sessions for this token", status_code=429)
        await stale[0].close()
    session = Session(grant_id, transport)
    _sessions[session.id] = session
    try:
        await session.start()
    except Exception:
        _sessions.pop(session.id, None)
        logger.exception("Failed to start MemPalace subprocess")
        return Response("Failed to start MCP server", status_code=500)
    return session


async def _reaper() -> None:
    """Close idle Streamable HTTP sessions and sessions whose token was revoked."""
    while True:
        await asyncio.sleep(60)
        try:
            t = asyncio.get_running_loop().time()
            for s in list(_sessions.values()):
                if s.transport == "http" and t - s.last_active > IDLE_TIMEOUT:
                    await s.close()
                elif not await asyncio.to_thread(_grant_active, s.grant_id):
                    logger.info(f"Session {s.id[:8]}: token revoked, closing")
                    await s.close()
            await asyncio.to_thread(common.cleanup_expired)
        except Exception:
            logger.exception("reaper error")


# ── Auth helpers ─────────────────────────────────────────────────────────────

def _lookup_grant(raw: str) -> str | None:
    """Token → grant_id (sessions are bound to the grant, which survives refresh)."""
    token_id = common.lookup_token(raw)
    if not token_id:
        return None
    with db() as conn:
        row = conn.execute("SELECT grant_id FROM tokens WHERE id=?", (token_id,)).fetchone()
    return (row["grant_id"] if row else None) or token_id


def _grant_active(grant_id: str) -> bool:
    with db() as conn:
        rows = conn.execute(
            "SELECT expires_at FROM tokens WHERE (grant_id=? OR id=?) AND active=1",
            (grant_id, grant_id),
        ).fetchall()
    return any(not r["expires_at"] or r["expires_at"] > iso() for r in rows)


async def _auth(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return await asyncio.to_thread(_lookup_grant, header[7:].strip())


def _unauthorized() -> Response:
    return Response(
        "Unauthorized",
        status_code=401,
        headers={"WWW-Authenticate":
                 f'Bearer resource_metadata="{PUBLIC_URL}/.well-known/oauth-protected-resource"'},
    )


def _get_client(client_id: str, conn=None) -> dict | None:
    if conn is None:
        with db() as c:
            return _get_client(client_id, c)
    row = conn.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["redirect_uris"] = json.loads(d["redirect_uris"])
    return d


def _valid_redirect_uri(uri) -> bool:
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    try:
        p = urlsplit(uri)
    except ValueError:
        return False
    if p.fragment or not p.hostname:
        return False
    if p.scheme == "https":
        return True
    return p.scheme == "http" and p.hostname in _LOOPBACK


def _redirect_with(uri: str, **params) -> RedirectResponse:
    sep = "&" if urlsplit(uri).query else "?"
    return RedirectResponse(f"{uri}{sep}{urlencode({k: v for k, v in params.items() if v})}",
                            status_code=302)


# ── App ──────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    common.require_strong_secret("ADMIN_PASSWORD", ADMIN_PASSWORD)
    common.require_strong_secret("OAUTH_CONSENT_PASSWORD", CONSENT_PASSWORD)
    if not PUBLIC_URL.startswith("https://"):
        logger.critical("PUBLIC_URL must be set to the https:// URL of the tunnel")
        sys.exit(1)
    if not os.environ.get("OAUTH_CONSENT_PASSWORD"):
        logger.warning("OAUTH_CONSENT_PASSWORD not set — the consent page uses ADMIN_PASSWORD")
    common.init_db()
    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO oauth_clients (client_id, client_name, redirect_uris, created_at) "
            "VALUES (?,?,?,?)",
            ("claude-ai", "Claude.ai", json.dumps(["https://claude.ai/api/mcp/auth_callback"]), iso()),
        )
    common.cleanup_expired()
    reaper = asyncio.create_task(_reaper())
    logger.info(f"Palace path : {PALACE_PATH}")
    logger.info(f"Public URL  : {PUBLIC_URL}")
    yield
    reaper.cancel()
    for s in list(_sessions.values()):
        await s.close()


app = FastAPI(title="MemPalace MCP Bridge", docs_url=None, redoc_url=None,
              openapi_url=None, lifespan=lifespan)


class _TooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """Enforce MAX_BODY on the bytes actually received (covers chunked uploads)."""

    def __init__(self, app, max_body: int):
        self.app, self.max_body = app, max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        received, started = 0, False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body:
                    raise _TooLarge()
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _TooLarge:
            if not started:
                await Response("Payload too large", status_code=413)(scope, receive, send)


app.add_middleware(BodyLimitMiddleware, max_body=MAX_BODY)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_BODY:
        return Response("Payload too large", status_code=413)
    response = await call_next(request)
    for k, v in common.BASE_SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    return response


@app.get("/health")
async def health():
    return {"ok": True, "sessions": len(_sessions)}


# ── OAuth discovery ──────────────────────────────────────────────────────────

@app.get("/.well-known/oauth-protected-resource")
@app.get("/.well-known/oauth-protected-resource/{path:path}")
async def oauth_protected_resource(path: str = ""):
    return {
        "resource": PUBLIC_URL,
        "authorization_servers": [PUBLIC_URL],
        "bearer_methods_supported": ["header"],
    }


@app.get("/.well-known/oauth-authorization-server")
@app.get("/.well-known/oauth-authorization-server/{path:path}")
async def oauth_authorization_server(path: str = ""):
    return {
        "issuer": PUBLIC_URL,
        "authorization_endpoint": f"{PUBLIC_URL}/authorize",
        "token_endpoint": f"{PUBLIC_URL}/token",
        "registration_endpoint": f"{PUBLIC_URL}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }


# ── Dynamic client registration ──────────────────────────────────────────────

@app.post("/register")
async def register_client(request: Request):
    ip = common.client_ip(request)
    if not register_limiter.allow(ip) or not register_limiter.allow("*global*"):
        return JSONResponse({"error": "too_many_requests"}, status_code=429)
    try:
        body = await request.json()
    except ValueError:  # bad JSON / encoding; oversize bodies propagate to the 413 handler
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)

    redirect_uris = body.get("redirect_uris")
    if (not isinstance(redirect_uris, list) or not 1 <= len(redirect_uris) <= 5
            or not all(_valid_redirect_uri(u) for u in redirect_uris)):
        return JSONResponse({"error": "invalid_redirect_uri",
                             "error_description": "redirect_uris must be https (or http on loopback)"},
                            status_code=400)

    name = body.get("client_name")
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)[:100].strip() if isinstance(name, str) else ""
    name = name or "Unknown Client"
    client_id = str(uuid.uuid4())

    with db() as conn:
        conn.execute(
            "INSERT INTO oauth_clients (client_id, client_name, redirect_uris, created_at) VALUES (?,?,?,?)",
            (client_id, name, json.dumps(redirect_uris), iso()),
        )
    logger.info(f"OAuth client registered: {name!r} ({client_id}) from {ip}")
    return JSONResponse({
        "client_id": client_id,
        "client_name": name,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }, status_code=201)


# ── Authorization (consent) ──────────────────────────────────────────────────

CONSENT_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Authorize — MemPalace</title>
<style>
  *{margin:0;padding:0;box-sizing:border-box}
  body{background:#0a0a0f;color:#e0e0e0;font-family:system-ui,-apple-system,"Segoe UI",sans-serif;
       display:flex;align-items:center;justify-content:center;min-height:100vh;padding:1rem}
  .card{background:#12121a;border:1px solid #1e1e2e;border-radius:16px;padding:2.5rem;max-width:440px;width:100%}
  .logo{font-size:1.5rem;font-weight:700;color:#a78bfa;margin-bottom:.25rem}
  .subtitle{font-size:.85rem;color:#777;margin-bottom:2rem}
  .client{background:#1a1a2e;border:1px solid #2a2a3e;border-radius:10px;padding:1rem;margin-bottom:1.25rem;text-align:center}
  .client-name{font-size:1.1rem;font-weight:600;color:#c4b5fd;word-break:break-word}
  .client-desc{font-size:.8rem;color:#999;margin-top:.35rem}
  .dest{font-family:ui-monospace,Menlo,Consolas,monospace;color:#e0e0e0;word-break:break-all}
  .warn{background:#2a1515;border:1px solid #7f1d1d;color:#fca5a5;border-radius:8px;
        padding:.75rem;font-size:.8rem;margin-bottom:1.25rem}
  label{display:block;font-size:.85rem;color:#999;margin-bottom:.4rem}
  input[type=password]{width:100%;padding:.7rem 1rem;background:#0a0a0f;border:1px solid #2a2a3e;
        border-radius:8px;color:#e0e0e0;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.9rem;outline:none}
  input[type=password]:focus{border-color:#a78bfa}
  .error{color:#f87171;font-size:.8rem;margin-top:.5rem}
  .actions{display:flex;gap:.75rem;margin-top:1.5rem}
  .btn{flex:1;padding:.7rem;border:none;border-radius:8px;font-size:.9rem;font-weight:600;
       cursor:pointer;text-align:center;text-decoration:none;font-family:inherit}
  .approve{background:#7c3aed;color:#fff}
  .approve:hover{background:#6d28d9}
  .deny{background:#1e1e2e;color:#aaa}
  .deny:hover{background:#2a2a3e;color:#e0e0e0}
</style>
</head>
<body>
<div class="card">
  <div class="logo">MemPalace</div>
  <div class="subtitle">Authorization Request</div>
  <div class="client">
    <div class="client-name">{CLIENT_NAME}</div>
    <div class="client-desc">wants access to your MemPalace memory tools.<br>
      Access will be sent to <span class="dest">{REDIRECT_HOST}</span></div>
  </div>
  {WARNING}
  <form method="POST" action="/authorize">
    <input type="hidden" name="client_id" value="{CLIENT_ID}">
    <input type="hidden" name="redirect_uri" value="{REDIRECT_URI}">
    <input type="hidden" name="state" value="{STATE}">
    <input type="hidden" name="code_challenge" value="{CODE_CHALLENGE}">
    <input type="hidden" name="code_challenge_method" value="S256">
    <input type="hidden" name="response_type" value="code">
    <label for="password">Consent password</label>
    <input type="password" id="password" name="password" required autofocus autocomplete="current-password">
    {ERROR}
    <div class="actions">
      <a class="btn deny" href="{DENY_URL}">Deny</a>
      <button type="submit" class="btn approve">Approve</button>
    </div>
  </form>
</div>
</body>
</html>"""

CONSENT_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https: http://localhost:* http://127.0.0.1:*; frame-ancestors 'none'; base-uri 'none'"


def _render_consent(client: dict, redirect_uri: str, state: str, code_challenge: str,
                    error: str = "", status: int = 200) -> HTMLResponse:
    e = lambda s: html.escape(s, quote=True)  # noqa: E731
    host = urlsplit(redirect_uri).hostname or "?"
    warning = "" if host in KNOWN_REDIRECT_HOSTS else (
        '<div class="warn">⚠ This destination is not a recognized client. '
        "Only approve if you started this connection yourself.</div>")
    sep = "&" if urlsplit(redirect_uri).query else "?"
    deny_url = f"{redirect_uri}{sep}{urlencode({'error': 'access_denied', 'state': state})}"
    page = CONSENT_HTML
    for key, val in {
        "{CLIENT_NAME}": e(client["client_name"]),
        "{REDIRECT_HOST}": e(host),
        "{WARNING}": warning,
        "{CLIENT_ID}": e(client["client_id"]),
        "{REDIRECT_URI}": e(redirect_uri),
        "{STATE}": e(state),
        "{CODE_CHALLENGE}": e(code_challenge),
        "{DENY_URL}": e(deny_url),
        "{ERROR}": f'<div class="error">{e(error)}</div>' if error else "",
    }.items():
        page = page.replace(key, val)
    return HTMLResponse(page, status_code=status,
                        headers={"Content-Security-Policy": CONSENT_CSP, "Cache-Control": "no-store"})


def _validate_authz(client_id: str, redirect_uri: str):
    client = _get_client(client_id)
    if not client:
        return None, JSONResponse({"error": "invalid_client"}, status_code=400)
    if redirect_uri not in client["redirect_uris"]:
        return None, JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    return client, None


@app.get("/authorize")
async def authorize_get(request: Request):
    p = request.query_params
    redirect_uri, state = p.get("redirect_uri", ""), p.get("state", "")[:1000]
    client, err = _validate_authz(p.get("client_id", ""), redirect_uri)
    if err:
        return err
    if p.get("response_type") != "code":
        return _redirect_with(redirect_uri, error="unsupported_response_type", state=state)
    challenge = p.get("code_challenge", "")
    if p.get("code_challenge_method") != "S256" or not _PKCE_RE.match(challenge):
        return _redirect_with(redirect_uri, error="invalid_request", state=state)
    return _render_consent(client, redirect_uri, state, challenge)


@app.post("/authorize")
async def authorize_post(request: Request):
    form = await request.form()
    redirect_uri = str(form.get("redirect_uri", ""))
    state = str(form.get("state", ""))[:1000]
    challenge = str(form.get("code_challenge", ""))
    password = str(form.get("password", ""))
    client, err = _validate_authz(str(form.get("client_id", "")), redirect_uri)
    if err:
        return err
    if not _PKCE_RE.match(challenge):
        return _redirect_with(redirect_uri, error="invalid_request", state=state)

    ip = common.client_ip(request)
    if login_limiter.blocked(ip):
        return _render_consent(client, redirect_uri, state, challenge,
                               error="Too many failed attempts. Try again in 15 minutes.", status=429)
    if not common.check_password(password, CONSENT_PASSWORD):
        login_limiter.fail(ip)
        logger.warning(f"Consent: wrong password from {ip}")
        return _render_consent(client, redirect_uri, state, challenge,
                               error="Incorrect password", status=401)
    login_limiter.success(ip)

    code = f"oac_{secrets.token_urlsafe(32)}"
    with db() as conn:
        conn.execute(
            "INSERT INTO oauth_auth_codes (code_hash, client_id, redirect_uri, code_challenge, "
            "code_challenge_method, expires_at, created_at) VALUES (?,?,?,?,?,?,?)",
            (common.hash_token(code), client["client_id"], redirect_uri, challenge, "S256",
             in_days(10 / 1440), iso()),
        )
    logger.info(f"OAuth code issued for {client['client_name']!r} from {ip}")
    return _redirect_with(redirect_uri, code=code, state=state)


# ── Token endpoint ───────────────────────────────────────────────────────────

def _token_error(error: str, desc: str = "", status: int = 400) -> JSONResponse:
    body = {"error": error}
    if desc:
        body["error_description"] = desc
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _issue_tokens(conn, client: dict, grant_id: str) -> dict:
    raw = common.new_access_token()
    token_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO tokens (id, label, token_hash, token_hint, kind, grant_id, created_at, expires_at, active) "
        "VALUES (?,?,?,?,?,?,?,?,1)",
        (token_id, f"oauth:{client['client_name']}", common.hash_token(raw), common.token_hint(raw),
         "oauth", grant_id, iso(), in_days(ACCESS_TTL_DAYS)),
    )
    refresh = common.new_refresh_token()
    conn.execute(
        "INSERT INTO oauth_refresh_tokens (token_hash, client_id, access_id, family_id, expires_at, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (common.hash_token(refresh), client["client_id"], token_id, grant_id,
         in_days(REFRESH_TTL_DAYS), iso()),
    )
    return {
        "token_id": token_id,
        "body": {
            "access_token": raw,
            "token_type": "Bearer",
            "expires_in": int(ACCESS_TTL_DAYS * 86400),
            "refresh_token": refresh,
        },
    }


def _revoke_grant(conn, grant_id: str) -> None:
    conn.execute("UPDATE tokens SET active=0 WHERE grant_id=? OR id=?", (grant_id, grant_id))
    conn.execute("DELETE FROM oauth_refresh_tokens WHERE family_id=?", (grant_id,))


def _exchange_code(form) -> JSONResponse:
    code, client_id = str(form.get("code", "")), str(form.get("client_id", ""))
    with db() as conn:
        row = conn.execute("SELECT * FROM oauth_auth_codes WHERE code_hash=?",
                           (common.hash_token(code),)).fetchone()
        if not row:
            return _token_error("invalid_grant")
        if row["used"]:
            if row["issued_token_id"]:
                _revoke_grant(conn, row["issued_token_id"])
            logger.warning(f"Auth code replay detected; revoked grant {row['issued_token_id']}")
            return _token_error("invalid_grant")
        if row["expires_at"] < iso():
            return _token_error("invalid_grant", "code expired")
        if row["client_id"] != client_id or row["redirect_uri"] != str(form.get("redirect_uri", "")):
            return _token_error("invalid_grant")
        verifier = str(form.get("code_verifier", ""))
        if not _PKCE_RE.match(verifier) or not _verify_pkce(verifier, row["code_challenge"]):
            return _token_error("invalid_grant", "PKCE verification failed")
        client = _get_client(client_id, conn)
        if not client:
            return _token_error("invalid_client")
        grant_id = str(uuid.uuid4())
        issued = _issue_tokens(conn, client, grant_id)
        conn.execute("UPDATE oauth_auth_codes SET used=1, issued_token_id=? WHERE code_hash=?",
                     (grant_id, row["code_hash"]))
    logger.info(f"OAuth tokens issued for {client['client_name']!r}")
    return JSONResponse(issued["body"], headers={"Cache-Control": "no-store"})


def _refresh(form) -> JSONResponse:
    raw = str(form.get("refresh_token", ""))
    client_id = str(form.get("client_id", ""))
    with db() as conn:
        row = conn.execute("SELECT * FROM oauth_refresh_tokens WHERE token_hash=?",
                           (common.hash_token(raw),)).fetchone()
        if not row:
            return _token_error("invalid_grant")
        if client_id and client_id != row["client_id"]:
            return _token_error("invalid_grant")
        if row["used"]:
            _revoke_grant(conn, row["family_id"])
            logger.warning(f"Refresh token reuse detected; revoked grant {row['family_id']}")
            return _token_error("invalid_grant")
        if row["expires_at"] < iso():
            return _token_error("invalid_grant", "refresh token expired")
        if not conn.execute("SELECT 1 FROM tokens WHERE grant_id=? AND active=1",
                            (row["family_id"],)).fetchone():
            return _token_error("invalid_grant", "grant revoked")
        client = _get_client(row["client_id"], conn)
        if not client:
            return _token_error("invalid_client")
        conn.execute("UPDATE oauth_refresh_tokens SET used=1 WHERE token_hash=?", (row["token_hash"],))
        # Old access token keeps working for a 10-minute grace period.
        conn.execute("UPDATE tokens SET expires_at=MIN(COALESCE(expires_at, ?), ?) WHERE id=?",
                     (in_days(10 / 1440), in_days(10 / 1440), row["access_id"]))
        issued = _issue_tokens(conn, client, row["family_id"])
    return JSONResponse(issued["body"], headers={"Cache-Control": "no-store"})


def _verify_pkce(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return secrets.compare_digest(computed, challenge)


@app.post("/token")
async def token_exchange(request: Request):
    if not token_limiter.allow(common.client_ip(request)):
        return _token_error("slow_down", status=429)
    form = await request.form()
    grant_type = form.get("grant_type", "")
    if grant_type == "authorization_code":
        return await asyncio.to_thread(_exchange_code, form)
    if grant_type == "refresh_token":
        return await asyncio.to_thread(_refresh, form)
    return _token_error("unsupported_grant_type")


# ── Streamable HTTP transport (/mcp) ─────────────────────────────────────────

def _jsonrpc_error(code: int, message: str, id_=None, status: int = 400) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}},
                        status_code=status)


@app.post("/mcp")
async def mcp_post(request: Request):
    grant_id = await _auth(request)
    if not grant_id:
        return _unauthorized()
    body = await request.body()
    if len(body) > MAX_BODY:
        return Response("Payload too large", status_code=413)
    try:
        msg = json.loads(body)
    except json.JSONDecodeError:
        return _jsonrpc_error(-32700, "Parse error")
    if not isinstance(msg, dict):
        return _jsonrpc_error(-32600, "Batch requests are not supported")

    sid = request.headers.get("mcp-session-id")
    if sid:
        session = _sessions.get(sid)
        if not session or session.grant_id != grant_id or session.transport != "http":
            return _jsonrpc_error(-32001, "Session not found", msg.get("id"), status=404)
    else:
        if msg.get("method") != "initialize":
            return _jsonrpc_error(-32600, "Missing Mcp-Session-Id header", msg.get("id"))
        session = await open_session(grant_id, "http")
        if isinstance(session, Response):
            return session

    headers = {"Mcp-Session-Id": session.id}
    if "method" in msg and "id" in msg:
        try:
            reply = await session.request(msg)
        except asyncio.TimeoutError:
            return _jsonrpc_error(-32603, "Request timed out", msg["id"], status=504)
        except (ConnectionError, BrokenPipeError):
            return _jsonrpc_error(-32603, "MCP server exited", msg["id"], status=502)
        return JSONResponse(reply, headers=headers)
    try:
        await session.send(msg)
    except (ConnectionError, BrokenPipeError):
        return Response(status_code=502)
    return Response(status_code=202, headers=headers)


@app.get("/mcp")
async def mcp_get(request: Request):
    if not await _auth(request):
        return _unauthorized()
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@app.delete("/mcp")
async def mcp_delete(request: Request):
    grant_id = await _auth(request)
    if not grant_id:
        return _unauthorized()
    session = _sessions.get(request.headers.get("mcp-session-id", ""))
    if not session or session.grant_id != grant_id:
        return Response(status_code=404)
    await session.close()
    return Response(status_code=200)


# ── Legacy HTTP+SSE transport (/sse + /messages) ─────────────────────────────

@app.get("/sse")
async def sse(request: Request):
    grant_id = await _auth(request)
    if not grant_id:
        return _unauthorized()
    session = await open_session(grant_id, "sse")
    if isinstance(session, Response):
        return session

    async def stream():
        try:
            yield f"event: endpoint\ndata: /messages?sessionId={session.id}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(session.queue.get(), 25.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                yield f"data: {item}\n\n"
        finally:
            await session.close()

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive",
    })


@app.post("/messages")
async def messages(request: Request):
    grant_id = await _auth(request)
    if not grant_id:
        return _unauthorized()
    session = _sessions.get(request.query_params.get("sessionId", ""))
    if not session or session.grant_id != grant_id or session.transport != "sse":
        return Response("Session not found", status_code=404)
    body = await request.body()
    if len(body) > MAX_BODY:
        return Response("Payload too large", status_code=413)
    try:
        msg = json.loads(body)
    except json.JSONDecodeError:
        return Response("Invalid JSON", status_code=400)
    try:
        await session.send(msg)
    except (ConnectionError, BrokenPipeError):
        return Response("Session closed", status_code=410)
    return Response(status_code=202)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info",
                proxy_headers=False, server_header=False)
