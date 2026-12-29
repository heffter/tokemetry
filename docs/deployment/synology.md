# tokemetry on a Synology NAS

The NAS runs the server and the dashboard; every computer on the LAN runs a
small collector that pushes its usage to it.

```
Windows PC --+
Linux PC   --+--> http://NAS:8787  (tokemetry container, data in /volume1/docker/tokemetry)
Mac        --+
```

It is one container with a SQLite file: no database server, about 100 MB of
memory. [server.md](server.md) describes the larger setup with Postgres.

## What you need

- A NAS that offers **Container Manager** in Package Center (DSM 7.2 or later).
  The image is built for Intel/AMD and 64-bit ARM.
- A fixed address for the NAS. Reserve it in your router; the examples use
  `192.168.1.20`.

## 1. Prepare the folder

In File Station create this folder in the shared folder `docker` (Container
Manager creates that one):

```
docker/tokemetry/
  docker-compose.yml     from deploy/synology/
  tokemetry.env          from deploy/synology/tokemetry.env.example
  data/                  empty: the database
  backups/               empty: daily copies of it
```

Create `data` and `backups` yourself; Container Manager may refuse to start when
they are missing.

The files contain the administrator token, and the database later the logins of
your mail server or Telegram bot. Give nobody but yourself access: right-click
the folder in File Station > Properties > Permission.

In `tokemetry.env` set:

| Setting | Value |
|---|---|
| `TOKEMETRY_API_BOOTSTRAP_TOKEN` | A long random token; the file shows how to make one. This is the administrator password. |
| `TOKEMETRY_TIMEZONE` | For example `Europe/Budapest`. |
| `TOKEMETRY_SUBSCRIPTION_MONTHLY_USD` | The price of your plan, if you want its value shown. |
| `TOKEMETRY_BILLING_MODE_OVERRIDES` | `name=subscription` for **every** computer whose Claude Code runs on a subscription. A computer that is missing here shows up as money spent. |

In `docker-compose.yml` set `user:` to the user and group that own the two
folders. To see the numbers, switch on SSH (Control Panel > Terminal & SNMP) and
run `id your-dsm-user`; `uid=1026 gid=100` becomes `'1026:100'`. That is the
first DSM user, and the default in the file. Switch SSH off again afterwards.

## 2. Get the image

**From the registry.** Nothing to do: the project in step 3 downloads
`ghcr.io/heffter/tokemetry-server`.

**From a file**, when the image is not published, or to run your own build. On a
computer with Docker, in a clone of the repository:

```bash
docker build --platform linux/amd64 -f deploy/Dockerfile \
  -t ghcr.io/heffter/tokemetry-server:0.1.0 .
docker save ghcr.io/heffter/tokemetry-server:0.1.0 -o tokemetry-server.tar
```

Use `linux/arm64` for an ARM NAS. In Container Manager choose **Image > Action >
Import > Add from file**. Which one your NAS is: `uname -m` over SSH says
`x86_64` or `aarch64`.

## 3. Start it

Container Manager > **Project** > **Create**: name `tokemetry`, path
`docker/tokemetry`, and use the existing `docker-compose.yml`. Skip the web
portal and start it.

Open `http://192.168.1.20:8787` from a computer and sign in with the token from
`tokemetry.env`. If the DSM firewall is on, allow port 8787 for your LAN
(Control Panel > Security > Firewall).

Do **not** forward this port in your router: the connection is not encrypted.
See [HTTPS](#https) and use a VPN from outside.

## 4. A token for every computer

A computer needs a token that can only upload, and that you can revoke when the
computer goes. In the dashboard open **Settings > API tokens**, enter the name of
the computer, choose **Collector: may only upload**, and create it. The token is
shown once; you need it in the next step.

For your own daily use make one of the kind **Read only** and sign in with that.
Then the administrator token stays in `tokemetry.env` and is not stored in every
browser. Sign in with the administrator token to change settings.

## 5. Install the collector on every computer

As the user who runs Claude Code; no administrator rights or `sudo`. The
installer asks for the token of step 4, checks it against the NAS, and starts
the collector now and at every start.

Windows (PowerShell):

```powershell
git clone https://github.com/heffter/tokemetry.git; cd tokemetry
powershell -ExecutionPolicy Bypass -File deploy\collector\install.ps1 -ServerUrl http://192.168.1.20:8787
```

Linux and macOS:

```bash
git clone https://github.com/heffter/tokemetry.git && cd tokemetry
deploy/collector/install.sh --server-url http://192.168.1.20:8787
```

| | Windows | Linux | macOS |
|---|---|---|---|
| Runs as | supervisor in the Startup folder | systemd user service | launchd agent |
| Runs | while you are signed in | always | while you are signed in |
| Log | `%LOCALAPPDATA%\tokemetry\collector.log` | `journalctl --user -u tokemetry-collector` | `~/Library/Logs/tokemetry-collector.log` |

The installer uses exactly the library versions that this repository has checked
for known security holes. The clone can go afterwards; keep it to upgrade
(`git pull`, run the installer again) or to uninstall (`-Uninstall`, `--uninstall`). While a laptop is away
from home the usage waits on it and is uploaded when it is back.

The collector reads Claude Code's local transcripts. Other tools reach tokemetry
through [aiProviderProxy](https://github.com/heffter/aiProviderProxy) or the API.
On a Mac, Claude Code may keep its sign-in in the keychain instead of a file;
the collector then uploads usage but not the limit gauges, which it logs as
`limits for anthropic unavailable`. Limits belong to the account, so one other
computer that reports them is enough.

## Moving an existing database to the NAS

A server that has run elsewhere with SQLite takes its history, tokens, prices
and alert rules along. Do not copy `tokemetry.db` by hand while the server runs:
recent rows are in a second file. If the old server ever ran with its log on,
make a new administrator token now: earlier versions wrote it to the log.

1. Stop the project on the NAS, and stop the old server. Collectors may go on;
   they queue.
2. On the old machine, update the checkout first (`git pull`; the command is
   new). Then, in the directory where the server runs, and with the same
   `TOKEMETRY_DATABASE_URL` if the server has one:

   ```bash
   uv run python -m tokemetry_server backup --to tokemetry-move.db
   ```

3. Empty `docker/tokemetry/data` on the NAS and upload the file there as
   `tokemetry.db`.
4. Start the project. Tokens that were made on the old server work as before;
   the administrator token is the one in `tokemetry.env`.
5. Recalculate the daily totals once. Servers of an earlier version could count
   usage twice there. On Linux and macOS:

   ```bash
   printf 'Administrator token: '; read -rs ADMIN; echo
   curl -X POST http://192.168.1.20:8787/api/v1/admin/rebuild-rollups -H "Authorization: Bearer $ADMIN"
   ```

   In Windows PowerShell:

   ```powershell
   $admin = Read-Host "Administrator token"
   Invoke-RestMethod http://192.168.1.20:8787/api/v1/admin/rebuild-rollups -Method Post `
     -Headers @{Authorization="Bearer $admin"}
   ```
   Optional: costs that an earlier version calculated can be slightly too low
   for requests whose final token count came late. `POST
   /api/v2/pricing/reprice` with `{"start": "...", "end": "..."}` calculates them
   again. Do it on the old, faster machine before step 1 and one month at a
   time: it can take minutes, and uploads wait for it.
6. Give every computer a new token of the kind "Collector" (step 4) and point it
   at the NAS: run the installer again with the new server URL, and type the new
   token when it asks:

   ```bash
   deploy/collector/install.sh --server-url http://192.168.1.20:8787 --new-token
   ```

   Windows: `-ServerUrl http://192.168.1.20:8787 -NewToken`. The queue is kept.
   If a computer gets the answer `is revoked`, somebody revoked one of its
   sources on the old server, which had no effect there: see
   [sources](../api/sources.md) for how to undo it.

   Then revoke in Settings every token that is marked "administrator" and every
   one that was used to open the dashboard. Tokens of earlier versions could do
   everything, and opening the dashboard wrote them to the server's log.
7. If aiProviderProxy exports to tokemetry, set `integrations.tokemetry.baseUrl`
   to `http://192.168.1.20:8787` and `allowPrivateNetwork` to `true` in its
   configuration, and restart it.

Leave the old server off, or it goes stale unnoticed. Keep its database until
you have compared the totals.

## Backups

The server writes one checked copy a day to `backups/` and keeps seven. They are
on the same NAS: let Hyper Backup copy that folder to another device.

To restore: stop the project, move everything out of `data/` (also
`tokemetry.db-wal` and `tokemetry.db-shm`), copy a backup there as
`tokemetry.db`, and start the project.

## Upgrades

`docker-compose.yml` names a fixed version, so nothing changes by itself.
Migrations run at the start, so make sure there is a recent backup. Then in
Container Manager: Project > `tokemetry` > Stop, change the version behind
`tokemetry-server:` in the YAML configuration (or import the new image file
first), and Action > Build. Collectors of the version before keep
working.

## Limits of the protection

Without a token nobody can read, write or slow down much: requests are refused
before their content is read, and the container cannot take more memory than
`docker-compose.yml` allows. A device on your LAN that opens a thousand
connections can still keep others out while it holds them. Nothing is lost then,
because the collectors keep their queue. A reverse proxy (below) with a
connection limit prevents that too.

To stop a computer from reporting, revoke its **token** in Settings.

## HTTPS

Tokens cross the LAN unencrypted, which is fine at home and not on a network you
share. For HTTPS: Control Panel > Login Portal > Advanced > Reverse Proxy, from
an HTTPS host name of the NAS to `http://localhost:8787`, with the WebSocket
headers under Custom Header (the dashboard's live view needs them). Give the
collectors the `https://` address. They must trust the certificate: use one from
Let's Encrypt, not the self-signed one. In `docker-compose.yml` publish
`'127.0.0.1:8787:8787'` so that only the proxy reaches the plain port.

## When it does not work

| What you see | Cause |
|---|---|
| Container stops; its log ends with `unable to open database file` | `user:` in `docker-compose.yml` may not write to `data/`. Check the numbers with `id`, and the permissions of the folder in File Station. |
| The page asks for a token and refuses yours | `TOKEMETRY_API_BOOTSTRAP_TOKEN` is empty or has a space. Correct it, then stop and build the project: a restart alone does not read the file again. |
| Installer: `cannot reach` | Wrong address, project not running, or the DSM firewall. Try `http://NAS:8787/api/v1/health` in a browser. |
| Installer: `is not a tokemetry server` | Another service answers on that port. |
| Installer: `may not upload` | The token is of another kind. Make one of the kind "Collector". |
| Installer: `does not know this api_token` | Token copied incompletely, or revoked. |
| A computer's usage shows as money spent | It is missing in `TOKEMETRY_BILLING_MODE_OVERRIDES`. It applies to usage that arrives from then on. |
| `backups/` stays empty | See the container log for `database backup failed`. |
