#!/usr/bin/env bash
set -euo pipefail

IMAGE="ghcr.io/carlosvargasvip/mempalace-mcp:latest"
PALACE_DIR="/opt/mempalace"
DATA_DIR="$PALACE_DIR/data"
HOME_DIR="$PALACE_DIR/home"   # mounted at /home/app/.mempalace (knowledge graph)
CACHE_DIR="$PALACE_DIR/cache" # embedding model cache
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
NC='\033[0m'

info()  { echo -e "${GREEN}[+]${NC} $*"; }
warn()  { echo -e "${YELLOW}[!]${NC} $*"; }
error() { echo -e "${RED}[✗]${NC} $*" >&2; exit 1; }

# ── Prerequisites ────────────────────────────────────────────────────────────
command -v docker >/dev/null 2>&1 || error "Docker is not installed."
docker compose version >/dev/null 2>&1 || error "Docker Compose V2 is not installed."

cd "$SCRIPT_DIR"

# ── 1. Data directory ────────────────────────────────────────────────────────
sudo mkdir -p "$DATA_DIR" "$HOME_DIR" "$CACHE_DIR" "$PALACE_DIR/certs"
# Containers run as UID/GID 1000.
sudo chown -R 1000:1000 "$PALACE_DIR"
info "Data directories ready under $PALACE_DIR (owned by 1000:1000)"

# ── 2. Environment file ─────────────────────────────────────────────────────
if [ ! -f .env ]; then
    PASSWORD=$(openssl rand -base64 24 | tr -d '/+=' | head -c 24)
    CONSENT=$(openssl rand -base64 24 | tr -d '/+=' | head -c 20)
    read -rp "  Public URL for OAuth (e.g. https://mempalace.yourdomain.com): " PUB_URL
    LAN_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
    cat > .env <<EOF
ADMIN_USER=admin
ADMIN_PASSWORD=$PASSWORD
OAUTH_CONSENT_PASSWORD=$CONSENT
PUBLIC_URL=$PUB_URL
ADMIN_TLS_HOSTS=${LAN_IP:-localhost},localhost,127.0.0.1
EOF
    chmod 600 .env
    info "Generated .env"
    echo ""
    echo -e "  ${BOLD}Admin credentials (save these now):${NC}"
    echo "    Username: admin"
    echo "    Password: $PASSWORD"
    echo "    OAuth consent password: $CONSENT"
    echo ""
else
    info ".env already exists — skipping"
fi

# ── 3. Pull image ───────────────────────────────────────────────────────────
info "Pulling images..."
docker compose pull

# ── 4. Initialize palace ────────────────────────────────────────────────────
if [ ! -f "$DATA_DIR/mempalace.yaml" ]; then
    info "Initializing MemPalace data store..."
    echo "" | docker run --rm -i -v "$PALACE_DIR:/palace" -v "$HOME_DIR:/home/app/.mempalace" -v "$CACHE_DIR:/home/app/.cache" "$IMAGE" mempalace init /palace/data
    info "Building ChromaDB index..."
    docker run --rm -v "$PALACE_DIR:/palace" -v "$HOME_DIR:/home/app/.mempalace" -v "$CACHE_DIR:/home/app/.cache" "$IMAGE" mempalace mine /palace/data
else
    info "Palace already initialized"
fi

# ── 5. Start services ──────────────────────────────────────────────────────
info "Starting services..."
docker compose up -d

# ── 6. Status ───────────────────────────────────────────────────────────────
echo ""
SERVER_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "localhost")

info "MemPalace Bridge is running"
echo ""
echo "  Admin portal : https://$SERVER_IP:7892  (self-signed certificate)"
sleep 3
FP=$(openssl x509 -in "$PALACE_DIR/certs/cert.pem" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2)
[ -n "$FP" ] && echo "  Cert SHA-256 : $FP  (check it matches in the browser before accepting)"
echo "  MCP endpoint : http://$SERVER_IP:7891/sse"
echo "  Health check : http://$SERVER_IP:7891/health"
echo ""
echo "  Next steps:"
echo "    1. Open the admin portal and create a token"
echo "    2. Configure Cloudflare Tunnel (see CLOUDFLARE_SETUP.md)"
echo "    3. Add MCP server in Claude.ai with your token"
echo ""
