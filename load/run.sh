#!/usr/bin/env bash
# Run a k6 scenario with local k6 or the official grafana/k6 Docker image.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOAD_DIR="$ROOT/load"

if [ "$#" -lt 1 ]; then
  echo "usage: $0 scenarios/<name>.js [k6 args...]" >&2
  exit 2
fi

if command -v k6 >/dev/null 2>&1; then
  export BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
  cd "$LOAD_DIR"
  exec k6 run --no-usage-report "$@"
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "k6 or docker is required to run load tests" >&2
  exit 127
fi

K6_IMAGE="${K6_IMAGE:-grafana/k6:2.4.0}"
if [ -z "${BASE_URL:-}" ]; then
  export BASE_URL="http://host.docker.internal:8000"
  export HOST_HEADER="${HOST_HEADER:-127.0.0.1}"
fi
docker_args=(
  --rm
  --add-host=host.docker.internal:host-gateway
  --network host
  -v "$LOAD_DIR:/load:ro"
  -w /load
)
for var in \
  BASE_URL HOST_HEADER WEBHOOK_SECRET LOAD_PASSWORD LOAD_ADMIN_EMAIL LOAD_USERS \
  VUS DURATION INITIAL_STOCK RACE_USERS RUN_ID; do
  if [ -n "${!var:-}" ]; then
    docker_args+=(-e "$var")
  fi
done

exec docker run "${docker_args[@]}" "$K6_IMAGE" run --no-usage-report "$@"
