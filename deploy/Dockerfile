# Server image: the API and the built dashboard. Build it from the repository
# root:  docker build -f deploy/Dockerfile -t tokemetry-server .
#
# Data lives in /data (a SQLite file) unless TOKEMETRY_DATABASE_URL names a
# Postgres server. The container needs no root: run it with the uid and gid that
# own the mounted /data directory (`user:` in Compose).
#
# Base images are pinned by digest; Dependabot proposes newer ones.

# --- Stage 1: build the dashboard SPA ---
# Its output is the same for every platform, so build it on the native one.
FROM --platform=$BUILDPLATFORM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS dashboard
WORKDIR /build
COPY apps/dashboard/package.json apps/dashboard/package-lock.json ./
# Exactly the versions and checksums of the lock file, without running code of
# the packages while installing them.
RUN npm ci --ignore-scripts
COPY apps/dashboard/ ./
RUN npm run build

# --- Stage 2: Python environment ---
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.13@sha256:841c8e6fe30a8b07b4478d12d0c608cba6de66102d29d65d1cc423af86051563 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# Install dependencies first (cached until the lockfile changes). uv wants the
# metadata of every workspace member, also of those that are not installed.
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/
COPY packages/clients/python/pyproject.toml packages/clients/python/
COPY apps/server/pyproject.toml apps/server/
COPY apps/collector/pyproject.toml apps/collector/
RUN uv sync --frozen --no-dev --no-install-workspace --package tokemetry-server

COPY packages/core/ packages/core/
COPY apps/server/ apps/server/
RUN uv sync --frozen --no-dev --package tokemetry-server

# --- Stage 3: runtime ---
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS server
WORKDIR /app
COPY --from=build /app /app
COPY --from=dashboard /build/dist /app/static

# The application stays owned by root, so the process cannot change it.
# Nothing is installed at run time, so pip is only something to attack.
RUN python -m pip uninstall --yes --root-user-action ignore pip \
    && useradd --create-home --uid 10001 app && install -d -o app -g app /data
USER app
VOLUME /data

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TOKEMETRY_STATIC_DIR=/app/static \
    TOKEMETRY_DATABASE_URL=sqlite+aiosqlite:////data/tokemetry.db \
    SQLITE_TMPDIR=/data

EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/api/v1/health', timeout=4)"]

# Bind to all interfaces inside the container; what the host publishes decides
# who can reach it (see the Compose files). Clients only send a token over the
# WebSocket, and nobody may hold more connections than the process can carry.
CMD ["uvicorn", "tokemetry_server.app:create_app", "--factory", \
     "--host", "0.0.0.0", "--port", "8787", \
     "--ws-max-size", "65536", "--limit-concurrency", "1000"]
