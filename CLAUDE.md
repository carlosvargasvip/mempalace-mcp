# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

MemPalace Bridge is a Python HTTP/SSE bridge that exposes a local MemPalace MCP server to remote AI clients (Claude.ai, Cursor, ChatGPT, n8n). It proxies the stdio-based MCP protocol over HTTP using Server-Sent Events, secured with bearer tokens stored in SQLite.

## Commands

```bash
# Full automated deploy (first-time or redeploy)
./deploy.sh

# Rebuild a single service
docker compose up -d --build mcp
docker compose up -d --build admin

# View logs
docker compose logs -f mcp
docker compose logs -f admin

# Stop services
docker compose down

# Backup data
tar -czf mempalace-backup-$(date +%Y%m%d).tar.gz /opt/mempalace/
```

`deploy.sh` handles: data directory creation, .env generation with random password, image build (multi-stage), palace init, and service startup. Safe to re-run.

There are no committed tests; CI runs `py_compile`, builds the image and a Trivy scan (report-only).

## Architecture

Two FastAPI services sharing a SQLite database and ChromaDB volume:

- **mcp_bridge.py** (port 7891) — SSE transport layer exposed via Cloudflare Tunnel
  - `GET /sse` — Opens SSE stream, validates Bearer token, spawns `mempalace.mcp_server` subprocess
  - `POST /messages?sessionId=X` — Relays JSON-RPC messages to subprocess stdin
  - `GET /health` — Health check
  - Each client session gets an isolated subprocess; sessions tracked in-memory (`_sessions` dict)

- **admin_server.py** (port 7892) — Token management API, internal network only
  - CRUD REST endpoints under `/api/tokens`, session-cookie auth via `/login` (in-memory sessions; restart logs out)
  - Serves `static/admin.html` — self-contained admin UI (dark theme, token lifecycle management)
  - Tokens are `mp_<32-char-urlsafe-random>`, stored in SQLite with active/revoked state

**Data flow:** Client → Cloudflare Tunnel → `/sse` (Bearer auth) → subprocess stdin/stdout → SSE events back to client

**Shared state:** Both services read/write `/palace/tokens.db` (SQLite). ChromaDB data lives at `/palace/data`. MemPalace's `~/.mempalace` (knowledge graph, entity registry, config via `MEMPALACE_CONFIG_DIR`) is bind-mounted from `/opt/mempalace/home` to `/home/app/.mempalace` — without that mount the KG lives in the container layer and is lost on recreate. Host volume is `/opt/mempalace`. `mempalace`/`chromadb` are pinned; upgrade only after a backup.

## Authentication

Two auth methods, both produce the same `mp_*` Bearer tokens stored in SQLite:

- **OAuth 2.1 + PKCE** — For Claude.ai and clients that require OAuth. Endpoints on mcp_bridge.py:
  - `GET /.well-known/oauth-protected-resource` — RFC 9728 discovery
  - `GET /.well-known/oauth-authorization-server` — RFC 8414 metadata
  - `POST /register` — Dynamic Client Registration (RFC 7591)
  - `GET /authorize` — Consent page (OAUTH_CONSENT_PASSWORD required; per-IP lockout)
  - `POST /authorize` — Processes consent, issues auth code
  - `POST /token` — Auth code + PKCE → `mp_*` access token (30d) + rotating `mpr_*` refresh token (180d)
- **Direct Bearer** — For Claude Desktop, Cursor, n8n. Token created in admin portal.

OAuth-issued tokens appear in the admin portal labeled `oauth:<client_name>` and are revocable.

The `/sse` endpoint returns `401` with `WWW-Authenticate` header when unauthenticated, triggering the OAuth discovery chain. Claude.ai hardcodes `/authorize` and `/token` paths (ignores metadata URLs).

## Configuration

Environment variables via `.env` (see `.env.example`):
- `ADMIN_USER` / `ADMIN_PASSWORD` — Admin portal auth (≥16 chars, enforced at startup)
- `OAUTH_CONSENT_PASSWORD` — OAuth consent page password (falls back to ADMIN_PASSWORD)
- `PALACE_PATH` — ChromaDB data directory (default: `/palace/data`)
- `DB_PATH` — SQLite token database (default: `/palace/tokens.db`)
- `MCP_PORT` / `ADMIN_PORT` — Service ports (defaults: 7891 / 7892)
- `PUBLIC_URL` — Public HTTPS URL for OAuth discovery (e.g. `https://mempalace.yourdomain.com`). Required — services refuse to start without it.

## Key Constraints

- Python 3.13, FastAPI, uvicorn — no TypeScript in this repo
- `common.py` holds shared DB access, schema migrations (token hashing), login limiter and startup secret checks; both services import it
- Port 7891 is the only port exposed externally (via Cloudflare Tunnel)
- Port 7892 serves HTTPS (self-signed cert auto-generated in /palace/certs, SANs from ADMIN_TLS_HOSTS) with a login page + session cookie; LAN-only, never in the tunnel
- Containers run as UID 1000, read-only rootfs; /opt/mempalace must be owned by 1000:1000
- Tokens are stored as SHA-256 hashes only; OAuth grants (`grant_id`) bind sessions and survive refresh
- Live deployment: server 192.168.7.49, checkout at ~/mempalace-mcp, public URL https://homer.cavarpe.net (cloudflared runs on a different host, so 7891 must stay LAN-reachable)
- The `mempalace` package is an external dependency installed via pip
- Docker-first: all deployment uses docker-compose with a single shared host volume
- OAuth DB tables (`oauth_clients`, `oauth_auth_codes`) share the same `tokens.db`
