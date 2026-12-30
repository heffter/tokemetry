#!/usr/bin/env bash
#
# Try a server image in the two ways it is meant to run, and then with the
# commands of docs/deployment/docker.md for restoring a backup:
#
#   1. like deploy/synology: folders of another user, a read-only system, no
#      capabilities and limited memory;
#   2. with deploy/standalone/docker-compose.yml: the user of the image, a new
#      named volume, backups inside it, and settings in tokemetry.env.
#
# Checks the API, the dashboard, sign-in, an upload, the backup, and that data
# survives a restart. Uses throwaway names and removes them.
#
# Usage: deploy/smoke-test-image.sh IMAGE [PORT]
# Needs: docker with Compose 2.24.4 or later, curl

set -euo pipefail

IMAGE="${1:?usage: smoke-test-image.sh IMAGE [PORT]}"
PORT="${2:-18787}"
NAME="tokemetry-smoke-$$"
BASE="http://127.0.0.1:${PORT}"
TOKEN="tkm_smoke_test"
OWNER="1026:100"
STANDALONE="$(cd "$(dirname "$0")" && pwd)/standalone"
WORK="$(mktemp -d)"

compose() {
    docker compose --progress quiet --project-name "${NAME}" --project-directory "${WORK}" "$@"
}

cleanup() {
    [[ ! -f "${WORK}/docker-compose.yml" ]] || compose down --volumes >/dev/null 2>&1 || true
    rm -rf "${WORK}"
    docker rm -f "${NAME}" >/dev/null 2>&1 || true
    docker volume rm "${NAME}-data" "${NAME}-backups" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
    printf 'FAIL: %s\n' "$*" >&2
    docker logs --tail 40 "${NAME}" >&2 || true
    exit 1
}

wait_healthy() {
    local state=""
    for _ in $(seq 1 90); do
        state="$(docker inspect -f '{{.State.Health.Status}}' "${NAME}")"
        [[ "${state}" != healthy ]] || return 0
        sleep 1
    done
    fail "not healthy after 90 s (${state})"
}

api() { curl -fsS -H "Authorization: Bearer ${TOKEN}" "$@"; }

# check BACKUPS: try the running container, which writes its backups there.
check() {
    local backups="$1" page code logs machines
    wait_healthy
    page="$(curl -fsS "${BASE}/")"
    [[ "${page}" == *'<div id="app"'* ]] || fail "the dashboard is not served"
    [[ "$(curl -s -w '\n%{http_code}' "${BASE}/api/v1/machines" | tail -n 1)" == 401 ]] ||
        fail "the API answers without a token"

    api -H 'Content-Type: application/json' "${BASE}/api/v1/ingest/events" -d '{
  "machine": {"name": "smoke", "platform": "Linux", "collector_version": "0"},
  "events": [{"event_id": "smoke:1", "provider": "anthropic",
    "native_model": "claude-sonnet-4-5", "ts": "2026-01-02T03:04:05+00:00",
    "input_tokens": 10, "output_tokens": 5}]}' >/dev/null || fail "an upload is refused"

    [[ -n "$(docker exec "${NAME}" sh -c "ls ${backups}/tokemetry-*.db")" ]] || fail "no backup was written"

    # A large sort, as in the list of sessions, needs more room than /tmp has.
    docker exec "${NAME}" python -c "import sqlite3
sqlite3.connect('/data/tokemetry.db').execute('create temp table big as with recursive n(i) as (select 1 union all select i + 1 from n where i < 500000) select hex(randomblob(40)) h from n order by h')" ||
        fail "no room for the temporary files of a large query"

    # Without a token nothing of a body is taken, and no token ends up in the log.
    head -c 20000000 /dev/zero | curl -s -X POST -T - \
        -H 'Transfer-Encoding: chunked' "${BASE}/api/v1/ingest/events" >/dev/null || true
    code="$(curl -s -w '\n%{http_code}' -X POST -d '{}' "${BASE}/api/v1/ingest/events" | tail -n 1)"
    [[ "${code}" == 401 ]] || fail "a body without a token got ${code}"
    logs="$(docker logs "${NAME}" 2>&1)"
    [[ "${logs}" != *"${TOKEN}"* ]] || fail "the token is in the log"

    docker restart "${NAME}" >/dev/null
    sleep 3
    wait_healthy
    machines="$(api "${BASE}/api/v1/machines")"
    [[ "${machines}" == *'"smoke"'* ]] || fail "the data did not survive a restart"
}

# nocopy: Docker otherwise gives an empty volume the owner it has in the image.
docker run --rm --user 0:0 --entrypoint chown \
    -v "${NAME}-data:/data:nocopy" -v "${NAME}-backups:/backups:nocopy" \
    "${IMAGE}" "${OWNER}" /data /backups

docker run -d --name "${NAME}" --user "${OWNER}" --read-only --tmpfs /tmp:size=16m \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --memory 768m --pids-limit 200 \
    --health-interval 2s \
    -e TOKEMETRY_API_BOOTSTRAP_TOKEN="${TOKEN}" -e TOKEMETRY_BACKUP_DIR=/backups \
    -p "127.0.0.1:${PORT}:8787" \
    -v "${NAME}-data:/data:nocopy" -v "${NAME}-backups:/backups:nocopy" \
    "${IMAGE}" >/dev/null

check /backups
docker rm -f "${NAME}" >/dev/null
printf 'OK: %s with folders of another user\n' "${IMAGE}"

cp "${STANDALONE}/docker-compose.yml" "${WORK}/"
sed "s/^TOKEMETRY_API_BOOTSTRAP_TOKEN=.*/TOKEMETRY_API_BOOTSTRAP_TOKEN=${TOKEN}/" \
    "${STANDALONE}/tokemetry.env.example" >"${WORK}/tokemetry.env"
# Only what must differ to test this image next to a server that is in use.
cat >"${WORK}/docker-compose.override.yml" <<EOF
services:
  tokemetry:
    image: ${IMAGE}
    container_name: ${NAME}
    ports: !override
      - '127.0.0.1:${PORT}:8787'
EOF
compose up -d || fail "the standalone Compose file does not start"
check /data/backups
[[ "$(docker exec "${NAME}" id -u)" != 0 ]] || fail "the standalone container runs as root"

# Restore: what is uploaded after the backup must be gone, and only that.
compose exec -T tokemetry python -m tokemetry_server backup --to /data/backups/test.db >/dev/null ||
    fail "no backup on request"
api -H 'Content-Type: application/json' "${BASE}/api/v1/ingest/events" -d '{
  "machine": {"name": "later"}, "events": [{"event_id": "later:1", "provider": "openai",
    "native_model": "gpt-5", "ts": "2026-01-02T03:04:05+00:00"}]}' >/dev/null
compose stop
# shellcheck disable=SC2016 # expanded in the container
compose run --rm -T tokemetry sh -c 'cd /data && test -f backups/test.db && old=replaced-$(date +%s) && mkdir $old && (test ! -e tokemetry.db || mv tokemetry.db* $old/) && cp backups/test.db tokemetry.db' \
    || fail "the restore command of docker.md fails"
compose up -d
wait_healthy
machines="$(api "${BASE}/api/v1/machines")"
[[ "${machines}" == *'"smoke"'* && "${machines}" != *'"later"'* ]] ||
    fail "the backup was not restored"
printf 'OK: %s with deploy/standalone\n' "${IMAGE}"
