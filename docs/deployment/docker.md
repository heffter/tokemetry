# Run tokemetry with Docker

One container gives you the dashboard, the API and the database (a SQLite file).
It runs on any machine with Docker: a mini PC, a home server, a 64-bit Raspberry
Pi, a NAS or a VPS. The image is built for `amd64` and `arm64`, and the server
needs about 100 MB of memory.

- [Try it](#try-it): one command, on your own computer.
- [Install it](#install-it): four steps, for daily use.
- [Connect your AI tools](#connect-your-ai-tools)
- [Reach it from other computers](#reach-it-from-other-computers)
- [Settings](#settings)
- [Backups](#backups), [moving a database](#move-an-existing-database),
  [upgrades](#upgrades)
- [Limits of the protection](#limits-of-the-protection)
- [Notes per kind of machine](#notes-per-kind-of-machine)
- [When it does not work](#when-it-does-not-work)

If you want Postgres, or no container at all, see [server.md](server.md).

## Try it

```bash
docker run --rm -p 127.0.0.1:8787:8787 -e TOKEMETRY_API_BOOTSTRAP_TOKEN=try-me ghcr.io/heffter/tokemetry-server:0.3.0
```

Open `http://localhost:8787` and enter the token `try-me`. The pages are empty
until a tool sends usage. Only this computer can reach the server. Stop it with
Ctrl+C; its data is deleted then.

The [quick start](../../README.md#quick-start) of the project has a variant that
keeps running and keeps its data. If you started with that one, see
[from the quick start to Compose](#from-the-quick-start-to-compose).

## Install it

You need Docker with the Compose plugin (`docker compose version` prints a
version). Docker Desktop includes it.

### 1. Get the two files

Make a folder named `tokemetry`. Compose uses the name of the folder for the
volume that holds your data, so keep the name later.

Linux and macOS:

```bash
mkdir tokemetry && cd tokemetry
curl -fsSLO https://raw.githubusercontent.com/heffter/tokemetry/master/deploy/standalone/docker-compose.yml
curl -fsSL -o tokemetry.env https://raw.githubusercontent.com/heffter/tokemetry/master/deploy/standalone/tokemetry.env.example
chmod 600 tokemetry.env
```

Windows (PowerShell):

```powershell
mkdir tokemetry; cd tokemetry
curl.exe -fsSLO https://raw.githubusercontent.com/heffter/tokemetry/master/deploy/standalone/docker-compose.yml
curl.exe -fsSL -o tokemetry.env https://raw.githubusercontent.com/heffter/tokemetry/master/deploy/standalone/tokemetry.env.example
```

In a clone of the repository both files are in `deploy/standalone/`.

### 2. Set the administrator token

This token is the password of the dashboard. Make a random one.

Linux and macOS:

```bash
echo "tkm_$(openssl rand -hex 32)"
```

Windows (PowerShell):

```powershell
"tkm_" + [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
```

Open `tokemetry.env` in an editor and put the token behind
`TOKEMETRY_API_BOOTSTRAP_TOKEN=`. Look at the other [settings](#settings) while
you are there; all of them are optional.

### 3. Start it

```bash
docker compose up -d
```

Open `http://localhost:8787`, or `http://ADDRESS-OF-THE-MACHINE:8787` from
another computer, and sign in with the token.

The container starts again by itself after a crash or a reboot, as long as
Docker itself starts. To see what it does, run `docker compose logs tokemetry`.

The server brings prices for the models of many providers and updates them once a
day by itself. [How prices are found](../sources.md#how-prices-are-found) has the
details.

## Connect your AI tools

Give every client its own token, so that you can revoke one without touching the
others. In the dashboard open **Settings > API tokens**, enter a name, choose
the kind, and create it. The token is shown once.

| Kind | For |
|---|---|
| Collector | A computer that uploads usage. It may only upload. |
| Gateway | A gateway such as aiProviderProxy. It may upload and read prices. |
| Read only | You, on every device where you only look. Also for scripts that read the API. |
| Administrator | Changing settings, prices and tokens. |

The browser remembers the token you sign in with. Use one of the kind "Read
only" for daily use and keep the administrator token in `tokemetry.env`.

Then connect what you use. You need at least one of these:

- **[Collector](collector.md)**: a small program on each computer. Today it reads
  the local logs of Claude Code, and the limits of Anthropic, OpenAI Codex and
  Z.ai plans.
- **Gateway, OpenTelemetry or your own code**: for every other tool and provider.
- **[All sources](../sources.md)** explains which way fits which tool.

## Reach it from other computers

The Compose file publishes port 8787 on every network of the machine. The
connection is plain HTTP: tokens and usage are not encrypted. Choose by where
your computers are.

### In your home network

Nothing to change. Use `http://ADDRESS-OF-THE-MACHINE:8787`, reserve that address
in your router so that it stays the same, and allow the port in the firewall of
the machine if it has one. Do **not** forward the port in your router.

### From outside, with a VPN

This is the simplest safe way. With a VPN such as WireGuard or Tailscale on the
server and on your devices, use the VPN address of the server:
`http://VPN-ADDRESS:8787`. The VPN encrypts the traffic.

To let **only** the VPN reach the server, put its address in
`docker-compose.yml`. The VPN must be up before the container starts.

```yaml
    ports:
      - '10.10.0.1:8787:8787'
```

### With HTTPS, through a reverse proxy

Use this on a network you share with others, or when the server must be reachable
from the internet. The proxy accepts HTTPS and passes requests on.

1. Let only the proxy reach the plain port. In `docker-compose.yml`:

   ```yaml
       ports:
         - '127.0.0.1:8787:8787'
   ```

2. Configure the proxy on the same machine. With Caddy, which gets the
   certificate itself, this is all:

   ```
   tokemetry.example.com {
       reverse_proxy 127.0.0.1:8787
   }
   ```

   With nginx, put this into the `server` block that has your certificate. The
   dashboard's live view is a WebSocket, which nginx only passes on when told to,
   and nginx refuses uploads over 1 MB by default, while tokemetry takes 4 MB:

   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8787;
       proxy_http_version 1.1;
       proxy_set_header Host $host;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection "upgrade";
       client_max_body_size 4m;
   }
   ```

3. Run `docker compose up -d`, and give the clients the `https://` address. They
   must trust the certificate; a self-signed one is refused.

If the proxy runs in a container of its own, `127.0.0.1` is that container and
not the machine. Put both on one Docker network and use `http://tokemetry:8787`.

When HTTPS works, you can set `TOKEMETRY_ENABLE_HSTS=true`. Browsers then refuse
plain HTTP for that host name.

## Settings

They go into `tokemetry.env`, one `NAME=value` per line. Afterwards run
`docker compose up -d`; `docker compose restart` does not read the file again.
Leave a setting you do not need out, or keep the `#` in front of it.

| Setting | What it does |
|---|---|
| `TOKEMETRY_API_BOOTSTRAP_TOKEN` | The administrator token. Without it nobody can sign in to a new server. |
| `TOKEMETRY_TIMEZONE` | Time zone for the quiet hours of alerts, for example `Europe/Budapest`. Default: `UTC`. |
| `TOKEMETRY_BILLING_MODE_OVERRIDES` | Rarely needed; the page **Subscriptions** covers all computers. For one that must be booked otherwise: `name=subscription` for each computer, separated by commas, with the machine name from the dashboard. `name=api_billed` says the opposite. Usage from before is booked again at the next start. |
| `TOKEMETRY_SUBSCRIPTION_MONTHLY_USD` | Replaced by the page **Subscriptions**, which knows several plans and their periods. It still counts while that page is empty. |
| `TOKEMETRY_DASHBOARD_URL` | Address of the dashboard, so that tapping an ntfy notification opens it. |
| `TOKEMETRY_PRICE_UPDATES_ENABLED` | `true` by default: the server downloads the public price list from GitHub once a day. With `false` it makes no such connection, and prices only change by hand. |
| `TOKEMETRY_PROJECT_ROOTS` | Names of the folders that hold your projects, for example `devel,src,repos`. The folder below becomes the project name. Default: `devel`; without a match the last folder of the path is used. |
| `TOKEMETRY_OTEL_RECEIVER_ENABLED` | `true` accepts [OpenTelemetry](../integrations/opentelemetry.md) traces. Default: off. |
| `TOKEMETRY_BACKUP_INTERVAL_HOURS` | Hours between two backups. Default: `24`. |
| `TOKEMETRY_BACKUP_KEEP` | How many of them are kept. Default: `7`. |
| `TOKEMETRY_RETENTION_WORKER_ENABLED` | `true` deletes old data by the [retention rules](../architecture/retention.md). Default: off, everything is kept. |
| `TOKEMETRY_ENABLE_HSTS` | Only behind HTTPS, see [above](#with-https-through-a-reverse-proxy). |

Set up ntfy, Telegram and e-mail on the **Alerts** page of the dashboard, or with
[environment variables](../alerting.md#channels). All other settings, with their
defaults, are in
[`config.py`](../../apps/server/src/tokemetry_server/config.py).

To use another port, change the **first** number under `ports:` in
`docker-compose.yml`, for example `'9000:8787'`.

## Backups

The server copies its database once a day to `/data/backups`, checks the copy,
and keeps the last seven. It does so while it runs. Run the commands below in
the folder with `docker-compose.yml`.

List the backups:

```bash
docker compose exec tokemetry ls -l /data/backups
```

Make one now, under a name of your choice. Such a copy is never deleted
automatically:

```bash
docker compose exec tokemetry python -m tokemetry_server backup --to /data/backups/before-upgrade.db
```

**Keep a copy somewhere else.** The backups are in the same Docker volume as the
database. They help after a mistake, but not when the disk fails or the volume is
deleted. `docker compose down` keeps the volume; `docker compose down -v` deletes
it with everything in it. This copies all backups to the folder `backups` next to
`docker-compose.yml`:

```bash
docker compose cp tokemetry:/data/backups/. ./backups
```

A backup contains everything: usage, prices, alert rules, and the login of your
mail server or Telegram bot if you entered one. Store it like a password. Tokens
are in it only as hashes.

### Restore a backup

Put the name of the backup in **both** places of the second command:

```bash
docker compose stop
docker compose run --rm tokemetry sh -c 'cd /data && test -f backups/NAME.db && old=replaced-$(date +%s) && mkdir $old && (test ! -e tokemetry.db || mv tokemetry.db* $old/) && cp backups/NAME.db tokemetry.db'
docker compose up -d
```

The replaced database is not lost: it is in the folder `/data/replaced-...`. If
the second command fails because the name is wrong, nothing has changed.

When the backup is not in the volume but in the current folder of the machine,
use this as the second command:

```bash
docker compose run --rm -v "${PWD}:/in:ro" tokemetry sh -c 'cd /data && test -f /in/NAME.db && old=replaced-$(date +%s) && mkdir $old && (test ! -e tokemetry.db || mv tokemetry.db* $old/) && cp /in/NAME.db tokemetry.db'
```

Check that everything is there. Then delete the replaced database, which frees
its space:

```bash
docker compose exec tokemetry sh -c 'rm -r /data/replaced-*'
```

## Move an existing database

A tokemetry server that ran elsewhere with SQLite can take its history, tokens,
prices and alert rules along. Do not copy `tokemetry.db` by hand while the
server runs: recent rows are in a second file.

1. On the new machine, do steps 1 and 2 of [the installation](#install-it). It
   does not matter whether you have started the server already.
2. Make a copy on the old machine. Collectors may go on; they keep their usage
   until a server answers.

   If the old server runs in a container, in its Compose folder:

   ```bash
   docker compose stop
   docker compose run --rm tokemetry python -m tokemetry_server backup --to /data/move.db
   docker cp tokemetry:/data/move.db move.db
   ```

   If it runs from a clone of the repository, stop it and update the clone
   (`git pull`; the command is new). Then, in the directory where the server
   runs, and with the same `TOKEMETRY_DATABASE_URL` if it has one:

   ```bash
   uv run python -m tokemetry_server backup --to move.db
   ```

3. Copy `move.db` to the folder with `docker-compose.yml` on the new machine, and
   restore it there:

   ```bash
   docker compose stop
   docker compose run --rm -v "${PWD}:/in:ro" tokemetry sh -c 'cd /data && test -f /in/move.db && old=replaced-$(date +%s) && mkdir $old && (test ! -e tokemetry.db || mv tokemetry.db* $old/) && cp /in/move.db tokemetry.db'
   docker compose up -d
   ```

   Tokens that you made on the old server work as before. The administrator token
   is the one in the new `tokemetry.env`.

4. Point the clients at the new address. For a collector, run the installer again
   from a clone of the repository: `deploy/collector/install.sh --server-url
   http://NEW-ADDRESS:8787`, on Windows `deploy\collector\install.ps1 -ServerUrl
   http://NEW-ADDRESS:8787`. Usage that waits on the computer is kept.

Leave the old server off, and keep its database until you have compared the
totals.

### From the quick start to Compose

The quick start uses a container and a volume that are both named `tokemetry`.
The Compose file uses the same container name but another volume, so take the
data along. Do this after steps 1 and 2 of [the installation](#install-it), and
**before** step 3, in the folder with `docker-compose.yml`:

```bash
docker rm -f tokemetry
docker compose run --rm -v tokemetry:/old -e TOKEMETRY_DATABASE_URL=sqlite+aiosqlite:////old/tokemetry.db tokemetry python -m tokemetry_server backup --to /data/tokemetry.db
docker compose up -d
```

The second command copies the database into the new volume and prints `checked`.
If it says that the file exists, the new server has run already. Then make the
copy with `--to /data/backups/quick-start.db` and [restore](#restore-a-backup)
that. The administrator token is now the one in `tokemetry.env`.

The volume `tokemetry` still holds the old data. When you have checked the new
server, `docker volume rm tokemetry` deletes it.

### If the old server is older than the first published image

- **Recalculate the daily totals once.** Earlier servers could count usage twice
  there. On Linux and macOS:

  ```bash
  printf 'Administrator token: '; read -rs ADMIN; echo
  curl -X POST http://ADDRESS:8787/api/v1/admin/rebuild-rollups -H "Authorization: Bearer $ADMIN"
  ```

  In Windows PowerShell:

  ```powershell
  $admin = Read-Host "Administrator token"
  Invoke-RestMethod http://ADDRESS:8787/api/v1/admin/rebuild-rollups -Method Post -Headers @{Authorization="Bearer $admin"}
  ```

- **Replace the old tokens.** They could do everything, and opening the dashboard
  wrote them to the server's log. Do not reuse the old administrator token. Make
  a new token of the kind "Collector" for every computer, and run the installer
  with `--new-token` (Windows: `-NewToken`), which asks for it. Then revoke in
  Settings every token that is marked "administrator" and every one that was used
  to open the dashboard.
- **An upload is refused with `is revoked`**: somebody revoked one of the
  computer's sources on the old server, which had no effect there.
  [Sources](../api/sources.md) says how to undo it.
- Optional: costs calculated by an earlier version can be slightly too low for
  requests whose final token count came late. `POST /api/v2/pricing/reprice` with
  `{"start": "...", "end": "..."}` calculates them again. Do one month at a time:
  it can take minutes, and uploads wait for it.

## Upgrades

The Compose file names a fixed version, so nothing changes by itself. The
published versions are on the
[package page](https://github.com/heffter/tokemetry/pkgs/container/tokemetry-server).

1. Make a backup and copy it out of the volume ([commands](#backups)). The new
   version may change the database when it starts.
2. Change the version behind `tokemetry-server:` in `docker-compose.yml`.
3. Get and start it:

   ```bash
   docker compose pull
   docker compose up -d
   ```

Upgrade the server before the collectors and gateways; older clients keep
working.

To go back, put the old version into `docker-compose.yml` first and then
[restore](#restore-a-backup) the backup of step 1. An older version cannot open a
database that a newer one has changed.

### Your own build

In a clone of the repository:

```bash
docker build -f deploy/Dockerfile -t tokemetry-server:local .
```

Then use `image: tokemetry-server:local` in `docker-compose.yml`, and leave
`docker compose pull` out.

## Limits of the protection

What the setup does:

- Without a token nobody can read or write usage. Uploads without a valid token
  are refused before their content is read.
- A token of the kind "Collector" can upload and nothing else. A stolen laptop
  cannot read your history.
- The container runs as an ordinary user, with a read-only system and without
  special rights. It can write to its volume and to a small temporary folder.
- `docker-compose.yml` limits it to 768 MB of memory.

What it does not do:

- **It does not encrypt.** Over plain HTTP, anyone who can listen on the network
  can read the tokens. Use a VPN or [HTTPS](#with-https-through-a-reverse-proxy)
  outside your own network.
- **There are no user accounts.** Who has a token has its rights. Everyone with a
  "Read only" token sees everything.
- **The database is not encrypted.** Who can read the Docker volume or a backup
  can read what is in it.
- **A device in your network can still keep others out** by holding very many
  connections open. Collectors lose nothing then, because they keep their usage
  and send it later. A reverse proxy with a connection limit prevents it.

To stop a computer from reporting, revoke its token in Settings. To replace the
administrator token, change it in `tokemetry.env` and run `docker compose up -d`.

## Notes per kind of machine

**Linux server or mini PC.** Install Docker Engine with the Compose plugin. If
your user may not use Docker, put `sudo` in front of the `docker` commands. Ports
that Docker publishes usually bypass `ufw`: a rule there does not close port
8787. To close it, publish it on one address only, as in the
[VPN example](#from-outside-with-a-vpn).

**Raspberry Pi.** You need a 64-bit system: `uname -m` must say `aarch64`. Docker
may warn that the kernel does not support memory limits. The server runs anyway,
only without the limit. Copy the backups to another device.

**NAS.** Any NAS that runs Compose files, on an Intel, AMD or 64-bit ARM
processor, can use the files of this page. If its interface expects folders
instead of a Docker volume, use `deploy/synology/docker-compose.yml`, whose
`user:` must be the owner of the folders. For Synology's Container Manager there
is a [page with every click](synology.md). It has not been tested on a real
Synology yet.

**VPS.** Do not open port 8787 to the internet. A VPS has a public address, and
the Compose file publishes the port on it. **Before the first start** change the
line under `ports:` to `'127.0.0.1:8787:8787'`. Then use a
[VPN](#from-outside-with-a-vpn) or
[HTTPS](#with-https-through-a-reverse-proxy). For a first look, an SSH tunnel is
enough; run this on your computer and open `http://localhost:8787`:

```bash
ssh -L 8787:127.0.0.1:8787 user@your-server
```

**Windows and macOS.** Docker Desktop works. The server only runs while Docker
Desktop runs, so a machine that is always on is the better place.

## When it does not work

Start with `docker compose ps` and `docker compose logs --tail 50 tokemetry`.
`http://ADDRESS:8787/api/v1/health` answers `{"status":"ok"}` when the server
runs and you can reach it.

| What you see | Cause |
|---|---|
| `port is already allocated` or `address already in use` | Another program uses port 8787. [Change the first number](#settings) under `ports:`. |
| `env file ... not found` | `tokemetry.env` is missing next to `docker-compose.yml`. |
| The log says `replace the example token by a long random one` | The administrator token is still a placeholder. |
| Version 0.1.0 only: the log says `Input should be a valid number` | A setting that needs a number is empty, such as `TOKEMETRY_SUBSCRIPTION_MONTHLY_USD=`. Remove the line. |
| The log says `unable to open database file` | The container may not write to `/data`. With the named volume of this page that does not happen; with a folder, set `user:` to the owner of the folder. |
| The dashboard refuses your token | It is empty or incomplete in `tokemetry.env`. Correct it and run `docker compose up -d`. |
| It works on the machine, but not from another computer | A firewall, the wrong address, or `127.0.0.1:` in front of the port in `docker-compose.yml`. |
| The live view does not update behind a proxy | The proxy does not pass WebSockets on, see [HTTPS](#with-https-through-a-reverse-proxy). |
| Costs show as "unpriced" | The public price list has no price for that model yet. The cost appears by itself when it does, or when you [add your own price](../sources.md#how-prices-are-found). |
| Everything is empty | No source sends yet. Look at the **Sources** page, and see [all sources](../sources.md). |
| Collector: `cannot reach` | Wrong address, server not running, or a firewall. |
| Collector: `is not a tokemetry server` | Another service answers on that address and port. |
| Collector: `may not upload` | The token is of another kind. Make one of the kind "Collector". |
| Collector: `does not know this api_token` | The token was copied incompletely, or it was revoked. |
| Usage of a subscription shows as money spent | The server only recognizes a subscription when the collector of that computer reports its limits. Otherwise tell it: [Subscription or pay per use](../sources.md#subscription-or-pay-per-use). |
| No new files in `/data/backups` | Look for `database backup failed` in the log; the disk may be full. |
| Restoring from the current folder: `Permission denied` | The container may not read the file. Run `chmod 644` on it. On Fedora and RHEL also write `:ro,z` instead of `:ro`. |
