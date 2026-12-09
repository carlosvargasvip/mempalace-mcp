"""
MemPalace Admin Server — manages Bearer tokens used by the MCP bridge.

Port : 7892  (bound to 127.0.0.1 on the host — reach it through an SSH tunnel:
              ssh -L 7892:localhost:7892 <user>@<server>  →  http://localhost:7892)
Auth : HTTP Basic (ADMIN_USER / ADMIN_PASSWORD)
"""

import logging
import os
import uuid
from contextlib import asynccontextmanager

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

import common
from common import db, iso, in_days

logging.basicConfig(level=logging.INFO, format="%(asctime)s [ADMIN] %(levelname)s %(message)s")
logger = logging.getLogger("admin")

ADMIN_USER     = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
PORT           = int(os.environ.get("ADMIN_PORT", "7892"))

ADMIN_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
             "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
             "font-src https://fonts.gstatic.com; img-src 'self' data:; "
             "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


@asynccontextmanager
async def lifespan(app: FastAPI):
    common.require_strong_secret("ADMIN_PASSWORD", ADMIN_PASSWORD)
    common.init_db()
    yield


app      = FastAPI(title="MemPalace Admin", docs_url=None, redoc_url=None,
                   openapi_url=None, lifespan=lifespan)
security = HTTPBasic()
limiter  = common.LoginLimiter()


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for k, v in common.BASE_SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    response.headers.setdefault("Content-Security-Policy", ADMIN_CSP)
    response.headers.setdefault("Cache-Control", "no-store")
    return response


def require_admin(request: Request, creds: HTTPBasicCredentials = Depends(security)):
    ip = common.client_ip(request)
    if limiter.blocked(ip):
        raise HTTPException(status_code=429, detail="Too many failed attempts")
    ok = (common.check_password(creds.username, ADMIN_USER) &
          common.check_password(creds.password, ADMIN_PASSWORD))
    if not ok:
        limiter.fail(ip)
        logger.warning(f"Admin login failed from {ip}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    limiter.success(ip)


class TokenCreate(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    expires_days: int | None = Field(default=None, ge=1, le=3650)


_PUBLIC_COLS = "id, label, token_hint, kind, grant_id, created_at, last_used, expires_at, active"


@app.get("/", response_class=HTMLResponse)
async def ui(_: None = Depends(require_admin)):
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
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info",
                proxy_headers=False, server_header=False)
