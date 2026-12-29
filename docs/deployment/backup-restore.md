# Backup and restore

Which part you need depends on how you run the server:

| You run | Backups | Read |
|---|---|---|
| One container with SQLite ([docker.md](docker.md)) | automatic, daily, seven kept | [docker.md](docker.md#backups) |
| The same on a Synology with folders | the same | [synology.md](synology.md#backups-and-restore) |
| systemd without Docker | after you set one variable | [Native installation](#native-installation) |
| Docker Compose with Postgres | automatic, nightly, 14 days kept | [Postgres](#postgres-with-compose) |

Three rules for all of them:

- **Copy the backups to another device.** By default they are on the same disk as
  the database.
- **Back up before every upgrade.** The new version may change the database when
  it starts, and an older version cannot open it afterwards.
- **Treat a backup as a secret.** It can contain the login of your mail server or
  Telegram bot.

You lose at most what arrived since the last backup, by default up to one day.

## Native installation

This is for the systemd setup of [server.md](server.md#native-systemd-without-docker)
with SQLite. Do not copy the database file by hand while the server runs: recent
rows are in a second file.

**Daily backups.** Add this line to `/etc/tokemetry/server.env` and run
`sudo systemctl restart tokemetry-server`. Seven copies are kept.

```
TOKEMETRY_BACKUP_DIR=/var/lib/tokemetry/backups
```

**One backup now**, also while the server runs. The file must not exist yet:

```bash
sudo -u tokemetry env TOKEMETRY_DATABASE_URL=sqlite+aiosqlite:////var/lib/tokemetry/tokemetry.sqlite3 \
  /opt/tokemetry/apps/server/.venv/bin/python -m tokemetry_server backup \
  --to /var/lib/tokemetry/before-upgrade.db
```

**Restore.** Replace `NAME.db`:

```bash
sudo systemctl stop tokemetry-server
sudo -u tokemetry sh -c 'cd /var/lib/tokemetry && test -f backups/NAME.db && old=replaced-$(date +%s) && mkdir $old && mv tokemetry.sqlite3* $old/ && cp backups/NAME.db tokemetry.sqlite3'
sudo systemctl start tokemetry-server
```

The replaced database stays in `/var/lib/tokemetry/replaced-...` until you delete
it.

## Postgres with Compose

Run the commands of this section in the `deploy` folder of the clone.

### What happens every night

The `backup` service in `deploy/docker-compose.yml` runs `deploy/backup.sh` when it
starts and then every 24 hours:

- It writes `pg_dump`, compressed, to `/backups/tokemetry-<UTC-stamp>.sql.gz` in
  the volume `backups`. The file only gets this name when the dump succeeded and
  the archive is complete.
- It writes a checksum next to it (`.sha256`), so that later damage is found
  before a restore.
- It deletes dumps older than `RETENTION_DAYS` (default 14). This has nothing to
  do with the [retention of usage data](../architecture/retention.md).

Make a dump now, list all dumps, and copy them out of the volume:

```bash
docker compose exec backup /usr/local/bin/backup.sh
docker compose exec backup ls -l /backups
docker compose cp backup:/backups/. ./tokemetry-dumps
```

### Restore a dump

The dump replaces everything in the database. `deploy/restore.sh` checks the dump
first and does the rest in one step: if anything goes wrong, the old data is still
there. It works with every dump the backup service has made.

1. Make a dump of the present state, in case you want it back:

   ```bash
   docker compose exec backup /usr/local/bin/backup.sh
   ```

2. Stop the server and restore. Replace `STAMP`, and answer `yes`:

   ```bash
   docker compose stop server
   docker compose run --rm -v "${PWD}/restore.sh:/restore.sh:ro" --entrypoint sh backup /restore.sh /backups/tokemetry-STAMP.sql.gz
   ```

   Go on when it prints `done`. If it says that the database is unchanged, nothing
   has happened, and the line before gives the reason.

3. Start the server. If the dump is from an older version, the server brings it up
   to date now:

   ```bash
   docker compose start server
   ```

4. Look at the dashboard, and check the database. The answer must end with
   `result: OK`:

   ```bash
   docker compose exec server sh -c 'python -m tokemetry_server.ops.restore_verify "$(echo "$TOKEMETRY_DATABASE_URL" | sed s/asyncpg/psycopg/)"'
   ```

Try this once before you need it, and note how long it takes with your data.

### The scripts restore.sh and verify-restore.sh

Without Compose they need a machine that has the Postgres tools (`psql`,
`createdb`, `dropdb`), of the same version as the server, and access to the
database and the dumps.

- `deploy/restore.sh [DUMP]` loads the dump, or the newest one, into `PGDATABASE`.
  It refuses a dump without a matching checksum, and one that is cut off. For a
  dump that has no `.sha256` file, set `ALLOW_NO_CHECKSUM=1`. `FORCE=1` leaves the
  question out.
- `deploy/verify-restore.sh` loads the newest dump into a temporary database,
  checks it, and removes that database again. It exits with an error when
  anything is wrong, so a scheduled job can warn you. It also needs the
  `tokemetry_server` Python package.

The check behind it, `python -m tokemetry_server.ops.restore_verify URL`, works
for SQLite and Postgres. It confirms that the database has the current schema,
that all tables and views are there, and that the daily totals add up.
