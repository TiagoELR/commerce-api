#!/usr/bin/env bash
# Automated physical backup -> restore verification using pgBackRest.
#
# Runs against the production-parity `commerce-postgres:16-local` image and
# drives real PostgreSQL/pgBackRest containers:
#   1. start a source PostgreSQL with WAL archiving to a POSIX pgBackRest repo;
#   2. apply Alembic migrations and seed an administrator;
#   3. create the stanza, run `check`, and take a full backup;
#   4. stop the source and restore the backup into a fresh, empty data volume;
#   5. start the restored PostgreSQL and compare alembic_version + every table
#      row count with the source before cleanup.
#
# Requires Docker, uv (`UV` override) and the repository checkout.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

IMAGE="${PGBACKREST_DRILL_IMAGE:-commerce-postgres:16-local}"
DRILL_PORT="${PGBACKREST_DRILL_PORT:-55432}"
STANZA="${PGBACKREST_DRILL_STANZA:-commerce}"
UV="${UV:-uv}"
SECRET_KEY="${SECRET_KEY:-restore-drill-secret-key-with-32-chars-minimum}"
WEBHOOK_SECRET="${PAYMENT_WEBHOOK_SECRET:-restore-drill-webhook-secret}"
RUN_ID="pgbackrest-drill-$$"
SOURCE_CONTAINER="${RUN_ID}-source"
RESTORE_CONTAINER="${RUN_ID}-restore"
SOURCE_VOLUME="${RUN_ID}-source-data"
RESTORE_VOLUME="${RUN_ID}-restore-data"
# Keep bind-mounted paths under the checkout so Docker Desktop file sharing
# also works locally (its defaults often exclude /tmp).
TMP_ROOT="$(mktemp -d "${ROOT_DIR}/.pgbackrest-drill.XXXXXX")"
CONFIG_FILE="${TMP_ROOT}/pgbackrest.conf"
REPO_DIR="${TMP_ROOT}/repo"
LOG_DIR="${TMP_ROOT}/log"
SOURCE_URL="postgresql+asyncpg://commerce:commerce@127.0.0.1:${DRILL_PORT}/commerce"

cleanup() {
  docker rm -f "$SOURCE_CONTAINER" "$RESTORE_CONTAINER" >/dev/null 2>&1 || true
  docker volume rm "$SOURCE_VOLUME" "$RESTORE_VOLUME" >/dev/null 2>&1 || true
  rm -rf "$TMP_ROOT"
}
trap cleanup EXIT

log() {
  printf '[pgbackrest-drill] %s\n' "$*"
}

wait_for_postgres() {
  local container="$1"
  local timeout="${2:-90}"
  local deadline=$((SECONDS + timeout))
  until docker exec "$container" pg_isready -U commerce -d commerce >/dev/null 2>&1; do
    if ((SECONDS >= deadline)); then
      echo "timed out waiting for PostgreSQL in ${container}" >&2
      docker logs "$container" >&2 || true
      exit 1
    fi
    sleep 1
  done
}

run_app() {
  env \
    DATABASE_URL="$SOURCE_URL" \
    ENVIRONMENT=local \
    SECRET_KEY="$SECRET_KEY" \
    PAYMENT_WEBHOOK_SECRET="$WEBHOOK_SECRET" \
    ALLOWED_HOSTS='["localhost","127.0.0.1"]' \
    RATE_LIMIT_ENABLED=false \
    "$UV" run "$@"
}

if [[ "${SKIP_BUILD:-0}" != "1" ]]; then
  log "building ${IMAGE} from deploy/postgres/Dockerfile"
  docker build -t "$IMAGE" deploy/postgres
fi

log "preparing pgBackRest configuration from deploy/k8s/backup/base/configmap.yaml"
awk '
  /^[[:space:]]+pgbackrest\.conf: \|/ { in_conf=1; next }
  in_conf && /^[^[:space:]]/ { in_conf=0 }
  in_conf {
    sub(/^    /, "")
    print
  }
' deploy/k8s/backup/base/configmap.yaml >"$CONFIG_FILE"
test -s "$CONFIG_FILE"

mkdir -p "$REPO_DIR" "$LOG_DIR"
chmod 0777 "$REPO_DIR" "$LOG_DIR"

docker volume create "$SOURCE_VOLUME" >/dev/null
docker volume create "$RESTORE_VOLUME" >/dev/null

log "starting source PostgreSQL with WAL archiving"
docker run -d --name "$SOURCE_CONTAINER" \
  -p "127.0.0.1:${DRILL_PORT}:5432" \
  -e PGDATA=/var/lib/postgresql/data/pgdata \
  -e POSTGRES_USER=commerce \
  -e POSTGRES_PASSWORD=commerce \
  -e POSTGRES_DB=commerce \
  -v "${SOURCE_VOLUME}:/var/lib/postgresql/data" \
  -v "${CONFIG_FILE}:/etc/pgbackrest/pgbackrest.conf:ro" \
  -v "${REPO_DIR}:/var/lib/pgbackrest" \
  -v "${LOG_DIR}:/var/log/pgbackrest" \
  "$IMAGE" postgres \
  -c wal_level=replica \
  -c archive_mode=on \
  -c "archive_command=pgbackrest --stanza=${STANZA} --config=/etc/pgbackrest/pgbackrest.conf archive-push %p" \
  -c archive_timeout=60 >/dev/null
wait_for_postgres "$SOURCE_CONTAINER"

log "applying Alembic migrations and seeding representative data"
run_app alembic upgrade head
run_app python -m app.cli create-admin \
  --email restore-drill@example.com \
  --password "Restore-Drill-Password-123"

log "creating stanza, checking configuration/archive and taking a full backup"
docker exec "$SOURCE_CONTAINER" \
  pgbackrest --stanza="$STANZA" --config=/etc/pgbackrest/pgbackrest.conf stanza-create
docker exec "$SOURCE_CONTAINER" \
  psql -U commerce -d commerce -v ON_ERROR_STOP=1 -tAc "SELECT pg_switch_wal()" >/dev/null
docker exec "$SOURCE_CONTAINER" \
  pgbackrest --stanza="$STANZA" --config=/etc/pgbackrest/pgbackrest.conf check
docker exec "$SOURCE_CONTAINER" \
  pgbackrest --stanza="$STANZA" --config=/etc/pgbackrest/pgbackrest.conf backup --type=full
docker exec "$SOURCE_CONTAINER" \
  pgbackrest --stanza="$STANZA" --config=/etc/pgbackrest/pgbackrest.conf info

log "recording source state"
SOURCE_VERSION="$(docker exec "$SOURCE_CONTAINER" \
  psql -U commerce -d commerce -tAc "SELECT version_num FROM alembic_version")"
test -n "$SOURCE_VERSION"
TABLES="$(docker exec "$SOURCE_CONTAINER" \
  psql -U commerce -d commerce -tAc \
  "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")"
test -n "$TABLES"
declare -A SOURCE_COUNTS=()
while IFS= read -r table; do
  [[ -z "$table" ]] && continue
  SOURCE_COUNTS["$table"]="$(docker exec "$SOURCE_CONTAINER" \
    psql -U commerce -d commerce -tAc "SELECT count(*) FROM \"${table}\"")"
done <<<"$TABLES"

log "stopping source and restoring full backup into a fresh data volume"
docker rm -f "$SOURCE_CONTAINER" >/dev/null

docker run --rm \
  -v "${RESTORE_VOLUME}:/var/lib/postgresql/data" \
  -v "${CONFIG_FILE}:/etc/pgbackrest/pgbackrest.conf:ro" \
  -v "${REPO_DIR}:/var/lib/pgbackrest" \
  -v "${LOG_DIR}:/var/log/pgbackrest" \
  "$IMAGE" pgbackrest \
  --stanza="$STANZA" \
  --config=/etc/pgbackrest/pgbackrest.conf \
  --pg1-path=/var/lib/postgresql/data/pgdata \
  restore

log "starting restored PostgreSQL"
docker run -d --name "$RESTORE_CONTAINER" \
  -p "127.0.0.1:$((DRILL_PORT + 1)):5432" \
  -e PGDATA=/var/lib/postgresql/data/pgdata \
  -e POSTGRES_USER=commerce \
  -e POSTGRES_PASSWORD=commerce \
  -e POSTGRES_DB=commerce \
  -v "${RESTORE_VOLUME}:/var/lib/postgresql/data" \
  -v "${CONFIG_FILE}:/etc/pgbackrest/pgbackrest.conf:ro" \
  -v "${REPO_DIR}:/var/lib/pgbackrest" \
  -v "${LOG_DIR}:/var/log/pgbackrest" \
  "$IMAGE" postgres -c archive_mode=off >/dev/null
wait_for_postgres "$RESTORE_CONTAINER"

log "verifying restored alembic_version and table counts"
RESTORE_VERSION="$(docker exec "$RESTORE_CONTAINER" \
  psql -U commerce -d commerce -tAc "SELECT version_num FROM alembic_version")"
if [[ "$RESTORE_VERSION" != "$SOURCE_VERSION" || -z "$RESTORE_VERSION" ]]; then
  echo "alembic_version mismatch: source=${SOURCE_VERSION} restore=${RESTORE_VERSION}" >&2
  exit 1
fi
echo "ok alembic_version=${RESTORE_VERSION}"

while IFS= read -r table; do
  [[ -z "$table" ]] && continue
  restore_count="$(docker exec "$RESTORE_CONTAINER" \
    psql -U commerce -d commerce -tAc "SELECT count(*) FROM \"${table}\"")"
  if [[ "$restore_count" != "${SOURCE_COUNTS[$table]}" ]]; then
    echo "restore mismatch on ${table}: source=${SOURCE_COUNTS[$table]} restore=${restore_count}" >&2
    exit 1
  fi
  echo "ok ${table}=${restore_count}"
done <<<"$TABLES"

if [[ "$(docker exec "$RESTORE_CONTAINER" \
  psql -U commerce -d commerce -tAc "SELECT count(*) FROM users")" -lt 1 ]]; then
  echo "restore verification requires at least one seeded user" >&2
  exit 1
fi

log "restore drill passed: pgBackRest full backup restored and verified"
