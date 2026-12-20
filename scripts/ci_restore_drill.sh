#!/usr/bin/env bash
# Automated logical backup -> restore verification for CI and scheduled drills.
# Requires PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE or defaults below.
set -euo pipefail

export PGHOST="${PGHOST:-localhost}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-commerce}"
export PGPASSWORD="${PGPASSWORD:-commerce}"
SOURCE_DB="${PGDATABASE:-commerce}"
RESTORE_DB="${RESTORE_DB:-commerce_restore}"

psql -d "$SOURCE_DB" -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS ${RESTORE_DB}" >/dev/null
psql -d "$SOURCE_DB" -v ON_ERROR_STOP=1 -c "CREATE DATABASE ${RESTORE_DB}" >/dev/null

pg_dump -d "$SOURCE_DB" --clean --if-exists --no-owner | psql -d "$RESTORE_DB" -v ON_ERROR_STOP=1 >/dev/null

for table in alembic_version users products orders order_items idempotency_keys audit_logs outbox_messages api_keys webhook_endpoints; do
  source_count=$(psql -d "$SOURCE_DB" -tAc "SELECT count(*) FROM ${table}")
  restore_count=$(psql -d "$RESTORE_DB" -tAc "SELECT count(*) FROM ${table}")
  if [ "$source_count" != "$restore_count" ]; then
    echo "restore mismatch on ${table}: source=${source_count} restore=${restore_count}" >&2
    exit 1
  fi
  echo "ok ${table}=${restore_count}"
done

source_version=$(psql -d "$SOURCE_DB" -tAc "SELECT version_num FROM alembic_version")
restore_version=$(psql -d "$RESTORE_DB" -tAc "SELECT version_num FROM alembic_version")
if [ "$source_version" != "$restore_version" ] || [ -z "$restore_version" ]; then
  echo "alembic_version mismatch: source=${source_version} restore=${restore_version}" >&2
  exit 1
fi
echo "ok alembic_version=${restore_version}"

if [ "$(psql -d "$RESTORE_DB" -tAc "SELECT count(*) FROM users")" -lt 1 ]; then
  echo "restore verification requires at least one seeded user" >&2
  exit 1
fi

echo "restore drill passed: ${SOURCE_DB} -> ${RESTORE_DB}"
