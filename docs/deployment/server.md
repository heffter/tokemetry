# Server with Postgres, or without Docker

For most people [docker.md](docker.md) is the right guide: one container with a
SQLite file, on any machine. Choose this page instead when you want

- **Postgres**, for example because you want [Grafana](grafana.md) or other
  programs to query the database directly:
  [Docker Compose with Postgres](#docker-compose-with-postgres), or
- **no Docker** on the machine: [native systemd](#native-systemd-without-docker).

Choose before you collect a long history: there is no command that moves data
from SQLite to Postgres.

Both run on any Linux machine, at home or rented. You do not need a VPS or a VPN
for them. What matters is that the port is never open to the internet without
encryption; see [who can reach it](#who-can-reach-it).

## Docker Compose with Postgres

You need Docker with the Compose plugin. The server image is built from the
clone.

```bash
git clone https://github.com/heffter/tokemetry.git
cd tokemetry/deploy
cp .env.example .env
chmod 600 .env
```

Edit `.env`:

| Setting | Value |
|---|---|
| `WG_ADDRESS` | The address of this machine on which the server listens. `127.0.0.1` for this machine only (also right behind a reverse proxy), its address in your home network, or its VPN address. The name comes from WireGuard, but any address of the machine works. The example value is `127.0.0.1`. |
| `POSTGRES_PASSWORD` | A long random password. Use letters and digits only, because it becomes part of an address. |
| `TOKEMETRY_API_BOOTSTRAP_TOKEN` | The administrator token, long and random: `echo "tkm_$(openssl rand -hex 32)"`. The server refuses the example value. |
| `TOKEMETRY_SUBSCRIPTION_MONTHLY_USD` | What you pay for subscriptions per month, as a number. Leave it empty if you have none. |

```bash
docker compose up -d --build
```

Open `http://<WG_ADDRESS>:8787` and sign in with the administrator token.
Then [connect your AI tools](docker.md#connect-your-ai-tools).

### What runs

| Service | Role |
|---|---|
| `server` | FastAPI API + dashboard SPA (from `TOKEMETRY_STATIC_DIR=/app/static`), migrations on startup, alert loop |
| `db` | Postgres 16 with a persistent volume |
| `backup` | nightly `pg_dump` to the `backups` volume, 14-day file retention (`deploy/backup.sh`) |

By default the background retention worker is **disabled**
(`TOKEMETRY_RETENTION_WORKER_ENABLED=false`), so usage rows are never pruned and
only backup files age out. To enforce policy-based row retention (by
default 180 days for raw events), set
`TOKEMETRY_RETENTION_WORKER_ENABLED=true` in `.env`. See [data retention](../architecture/retention.md) for the
policy and per-category defaults.

## Configuration

All settings are environment variables that start with `TOKEMETRY_`. The common
ones are explained in [docker.md](docker.md#settings), all of them in
[`config.py`](../../apps/server/src/tokemetry_server/config.py).

- **Compose with Postgres**: put the variable into `deploy/.env` and run
  `docker compose up -d`. Every `TOKEMETRY_` setting there reaches the server.
- **systemd**: every variable in `/etc/tokemetry/server.env` counts.

`TOKEMETRY_BACKUP_DIR` only works with SQLite. The Compose setup backs Postgres up
with the `backup` service instead.

## Who can reach it

The server speaks plain HTTP, and tokens must not cross the internet that way.
Let it listen on one of these, and nothing else:

- `127.0.0.1`, with a reverse proxy that adds HTTPS,
- an address in your home network, without forwarding the port in the router,
- the address of a VPN, such as WireGuard.

[docker.md](docker.md#reach-it-from-other-computers) has examples for Caddy and
nginx. Behind HTTPS set `TOKEMETRY_ENABLE_HSTS=true`, so that responses carry
`Strict-Transport-Security`.

## Built-in limits

The server also enforces, whatever is in front of it:

- **Rate limiting** — separate token buckets for ingest and query traffic so an
  ingest burst never starves query reads. A limited request gets `429` with a
  `Retry-After` header. Tune with `TOKEMETRY_INGEST_RATE_CAPACITY` /
  `_INGEST_RATE_PER_SECOND` and `TOKEMETRY_QUERY_RATE_CAPACITY` /
  `_QUERY_RATE_PER_SECOND`.
- **Request-size cap** — bodies over `TOKEMETRY_MAX_REQUEST_BYTES` (default
  4 MiB) are refused with `413`. JSON nesting depth is bounded on v2 events
  (`TOKEMETRY_PRIVACY_MAX_JSON_DEPTH`); every other endpoint uses strict
  fixed-shape request schemas, so arbitrarily nested payloads are rejected by
  validation.
- **CORS** — no cross-origin browser access by default (the dashboard is served
  same-origin). Grant specific origins with `TOKEMETRY_CORS_ALLOW_ORIGINS` (a
  comma-separated allowlist).
- **Interactive API pages** — `/docs` and `/redoc` are off, because they load
  scripts from a CDN next to the dashboard. Turn them on for development with
  `TOKEMETRY_API_DOCS_ENABLED=true`.
- **Secure headers** — a Content-Security-Policy that only allows what the
  server itself delivers; every response carries `X-Content-Type-Options`,
  `X-Frame-Options`, `Referrer-Policy`, and `Cross-Origin-Opener-Policy`.
- **WebSocket cap** — at most `TOKEMETRY_WS_MAX_CONNECTIONS_PER_TOKEN` (default
  8) concurrent stream connections per token.

## Backup and restore

The `backup` service dumps Postgres every night. How to restore a dump, and how
to back up a native installation, is in [backup-restore.md](backup-restore.md).

## Upgrades

Make a [backup](backup-restore.md) first. For Compose, in the `deploy` folder:

```bash
docker compose exec backup /usr/local/bin/backup.sh
git pull && docker compose up -d --build
```

Migrations run automatically on startup (`TOKEMETRY_AUTO_MIGRATE=true`).

## Native systemd (without Docker)

This runs the server from a Python environment as a systemd service. By default
it stores its data in SQLite; for a Postgres server that you already have, set
`TOKEMETRY_DATABASE_URL`.

You need git, [uv](https://docs.astral.sh/uv/) where every user finds it (for
example in `/usr/local/bin`), and Node.js 22 with npm to build the dashboard.

```bash
# 1. Install as a dedicated user under /opt/tokemetry.
sudo useradd --system --home /opt/tokemetry --shell /usr/sbin/nologin tokemetry
sudo git clone https://github.com/heffter/tokemetry.git /opt/tokemetry
sudo chown -R tokemetry:tokemetry /opt/tokemetry

# 2. Create the virtualenv and install the server + build the dashboard.
cd /opt/tokemetry
sudo -u tokemetry env UV_PROJECT_ENVIRONMENT=/opt/tokemetry/apps/server/.venv \
  uv sync --frozen --no-dev --package tokemetry-server
sudo -u tokemetry npm --prefix apps/dashboard ci --ignore-scripts
sudo -u tokemetry npm --prefix apps/dashboard run build

# 3. Data directory (for the SQLite database).
sudo install -d -o tokemetry -g tokemetry /var/lib/tokemetry

# 4. Environment file with the secrets (mode 0600).
sudo install -d /etc/tokemetry
sudo cp deploy/server/tokemetry-server.env.example /etc/tokemetry/server.env
sudo chmod 600 /etc/tokemetry/server.env
# Edit /etc/tokemetry/server.env: a long random TOKEMETRY_API_BOOTSTRAP_TOKEN, and
# TOKEMETRY_BIND_HOST: 127.0.0.1 or an address that this machine has.
# For daily backups add: TOKEMETRY_BACKUP_DIR=/var/lib/tokemetry/backups

# 5. Install and start the unit.
sudo cp deploy/server/systemd/tokemetry-server.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tokemetry-server
```

Open the address in a browser and sign in.

Logs: `journalctl -u tokemetry-server -f`.

To upgrade, make a [backup](backup-restore.md#native-installation), update the
clone with `sudo -u tokemetry git -C /opt/tokemetry pull`, repeat step 2, and run
`sudo systemctl restart tokemetry-server`. Migrations run at the start.
