# ── Builder ──────────────────────────────────────────────────────────────────
FROM python:3.13-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        git build-essential \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir --upgrade setuptools urllib3 msgpack \
    && pip check

# ── Runtime ──────────────────────────────────────────────────────────────────
FROM python:3.13-slim

LABEL org.opencontainers.image.source=https://github.com/carlosvargasvip/mempalace-mcp

# onnxruntime (chromadb dep) needs libgomp at runtime
# Pull Debian security fixes on top of the base image.
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Run as an unprivileged user. UID/GID 1000 matches the owner of /opt/mempalace
# on the host so bind-mounted files stay writable.
RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/app app \
    && mkdir -p /palace/data /home/app/.mempalace /home/app/.cache \
    && chown -R app:app /palace /home/app

COPY --from=builder /opt/venv /opt/venv
# pip is not needed at runtime, and its vendored libraries carry their own CVEs.
RUN /opt/venv/bin/python -m pip uninstall -y pip \
    && python -m pip uninstall -y pip \
    && rm -rf /usr/local/lib/python3.13/ensurepip
ENV PATH="/opt/venv/bin:$PATH" \
    HOME=/home/app \
    MEMPALACE_CONFIG_DIR=/home/app/.mempalace \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY common.py mcp_bridge.py admin_server.py ./
COPY static/ ./static/

USER app

EXPOSE 7891 7892
