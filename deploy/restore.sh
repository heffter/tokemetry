#!/bin/sh
#
# Restore the tokemetry database from a backup (Task 70.6).
#
# Purpose:   restore a chosen (or the latest) dump into the live database, after
#            verifying it. Destructive: what is in the database is replaced by
#            the dump, so it prompts unless FORCE=1. It all happens in one
#            transaction: when anything fails, the old data is still there.
#            Stop the tokemetry server first.
# Usage:     restore.sh [path/to/tokemetry-<stamp>.sql.gz]
#            (no argument restores the most recent dump in BACKUP_DIR)
# Prereqs:   psql on PATH; PG* env pointing at the target server/database.
#
# POSIX sh (runs under the postgres:16-alpine BusyBox sh).

set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
PGDATABASE="${PGDATABASE:-tokemetry}"

dump="${1:-}"
if [ -z "$dump" ]; then
    # Newest dump. Filenames carry an ISO-ordered UTC stamp, so lexical order is
    # chronological; a glob avoids parsing `ls` output (SC2012) and works under
    # BusyBox find, which lacks `-printf`.
    for candidate in "$BACKUP_DIR"/tokemetry-*.sql.gz; do
        [ -f "$candidate" ] && dump="$candidate"
    done
fi
if [ -z "$dump" ] || [ ! -f "$dump" ]; then
    echo "[restore] no dump found (looked for: ${1:-latest in $BACKUP_DIR})" >&2
    exit 1
fi

# A restore must never run on an unverifiable dump. Require the checksum sidecar
# and a passing check; ALLOW_NO_CHECKSUM=1 is the explicit, loudly-warned escape
# hatch for legacy dumps taken before sidecars existed.
if [ -f "${dump}.sha256" ]; then
    echo "[restore] checking dump checksum"
    ( cd "$(dirname "$dump")" && sha256sum -c "$(basename "$dump").sha256" )
elif [ "${ALLOW_NO_CHECKSUM:-0}" = "1" ]; then
    echo "[restore] WARNING: no checksum sidecar for $dump; proceeding because ALLOW_NO_CHECKSUM=1" >&2
else
    echo "[restore] refusing: no checksum sidecar for $dump (set ALLOW_NO_CHECKSUM=1 to override)" >&2
    exit 1
fi

if [ "${FORCE:-0}" != "1" ]; then
    printf '[restore] This OVERWRITES database "%s". Type yes to continue: ' "$PGDATABASE"
    read -r answer
    [ "$answer" = "yes" ] || { echo "[restore] aborted"; exit 1; }
fi

# Stage decompression to a temp file so a truncated archive is caught before
# psql touches the live database.
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

echo "[restore] decompressing $dump"
if ! gzip -dc "$dump" >"$work/dump.sql"; then
    echo "[restore] decompression failed; aborting before touching $PGDATABASE" >&2
    exit 1
fi
# pg_dump writes this line last. Without it the dump is cut off, or no dump.
if ! tail -n 20 "$work/dump.sql" | grep -q '^-- PostgreSQL database dump complete'; then
    echo "[restore] refusing: $dump is not a complete pg_dump file" >&2
    exit 1
fi

# A dump only creates. Remove what is there first, including tables that are
# newer than the dump, or the server could not bring the old schema up to date.
# The schema itself stays, and with it the rights that were granted on it.
cat >"$work/clear.sql" <<'SQL'
SET client_min_messages = warning;
SET lock_timeout = '15s';
DO $$
DECLARE
    item record;
BEGIN
    FOR item IN
        SELECT c.relname,
               CASE c.relkind
                   WHEN 'v' THEN 'VIEW'
                   WHEN 'm' THEN 'MATERIALIZED VIEW'
                   WHEN 'S' THEN 'SEQUENCE'
                   ELSE 'TABLE'
               END AS kind
        FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace
          AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
          )
    LOOP
        EXECUTE format('DROP %s IF EXISTS public.%I CASCADE', item.kind, item.relname);
    END LOOP;
END
$$;
SQL
# Fails, and so undoes everything, when the dump was not one of tokemetry.
echo 'SELECT 1 / count(*) FROM public.alembic_version;' >"$work/check.sql"

echo "[restore] restoring $dump into $PGDATABASE"
if ! psql --quiet --no-psqlrc --set ON_ERROR_STOP=1 --single-transaction \
    --dbname "$PGDATABASE" -f "$work/clear.sql" -f "$work/dump.sql" \
    -f "$work/check.sql" >/dev/null; then
    echo "[restore] failed; $PGDATABASE is unchanged. If the message is about a lock," \
        "stop the tokemetry server and try again" >&2
    exit 1
fi
echo "[restore] done -- start the server; it brings an older schema up to date"
