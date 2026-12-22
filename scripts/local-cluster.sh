#!/usr/bin/env bash
# Local Docker Desktop Kubernetes cluster bootstrap for the complete commerce
# platform (ingress-nginx, metrics-server, observability stack, Mailpit) plus
# the commerce application overlay. Idempotent: safe to run repeatedly.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

export PATH="${HOME}/.local/bin:${PATH}"
KUBECTL="${KUBECTL:-kubectl}"
DOCKER="${DOCKER:-docker}"

log() {
  printf '[local-cluster] %s\n' "$*"
}

wait_rollout() {
  local namespace="$1"
  local resource="$2"
  local timeout="${3:-240s}"
  "$KUBECTL" -n "$namespace" rollout status "$resource" --timeout="$timeout"
}

create_commerce_secrets() {
  if ! "$KUBECTL" get namespace commerce >/dev/null 2>&1; then
    "$KUBECTL" create namespace commerce >/dev/null
  fi

  if "$KUBECTL" -n commerce get secret commerce-api-secrets >/dev/null 2>&1; then
    log "secret commerce/commerce-api-secrets already exists; keeping it"
  else
    log "creating secret commerce/commerce-api-secrets"
    "$KUBECTL" -n commerce create secret generic commerce-api-secrets \
      --from-literal=SECRET_KEY="$("${PYTHON:-python3}" -c 'import secrets; print(secrets.token_urlsafe(48))')" \
      --from-literal=DATABASE_URL="postgresql+asyncpg://commerce:commerce@postgres:5432/commerce" \
      --from-literal=REDIS_URL="redis://redis:6379/0" \
      --from-literal=PAYMENT_WEBHOOK_SECRET="$("${PYTHON:-python3}" -c 'import secrets; print(secrets.token_hex(32))')"
  fi

  if "$KUBECTL" -n commerce get secret commerce-api-tls >/dev/null 2>&1; then
    log "secret commerce/commerce-api-tls already exists; keeping it"
    return
  fi

  log "creating self-signed TLS secret commerce/commerce-api-tls for api.localhost"
  local tmpdir
  tmpdir="$(mktemp -d)"
  openssl req -x509 -nodes -newkey rsa:2048 -days 365 \
    -keyout "$tmpdir/tls.key" \
    -out "$tmpdir/tls.crt" \
    -subj "/CN=api.localhost" \
    -addext "subjectAltName=DNS:api.localhost,DNS:localhost,IP:127.0.0.1" \
    >/dev/null 2>&1
  "$KUBECTL" -n commerce create secret tls commerce-api-tls \
    --cert="$tmpdir/tls.crt" \
    --key="$tmpdir/tls.key" \
    --dry-run=client -o yaml | "$KUBECTL" apply -f - >/dev/null
  rm -rf "$tmpdir"
}

create_grafana_tls() {
  if ! "$KUBECTL" get namespace observability >/dev/null 2>&1; then
    "$KUBECTL" create namespace observability >/dev/null
  fi

  if "$KUBECTL" -n observability get secret grafana-tls >/dev/null 2>&1; then
    log "secret observability/grafana-tls already exists; keeping it"
    return
  fi

  log "creating self-signed TLS secret observability/grafana-tls for grafana.localhost"
  local tmpdir
  tmpdir="$(mktemp -d)"
  openssl req -x509 -nodes -newkey rsa:2048 -days 365 \
    -keyout "$tmpdir/tls.key" \
    -out "$tmpdir/tls.crt" \
    -subj "/CN=grafana.localhost" \
    -addext "subjectAltName=DNS:grafana.localhost,DNS:localhost,IP:127.0.0.1" \
    >/dev/null 2>&1
  "$KUBECTL" -n observability create secret tls grafana-tls \
    --cert="$tmpdir/tls.crt" \
    --key="$tmpdir/tls.key" \
    --dry-run=client -o yaml | "$KUBECTL" apply -f - >/dev/null
  rm -rf "$tmpdir"
}

up() {
  log "applying platform (ingress-nginx, metrics-server, observability, mail)"
  # Job templates are immutable; recreate the completed admission jobs so
  # manifest hardening changes can be applied on repeated runs.
  "$KUBECTL" -n ingress-nginx delete job \
    ingress-nginx-admission-create ingress-nginx-admission-patch \
    --ignore-not-found >/dev/null
  "$KUBECTL" apply -k deploy/k8s/platform
  create_grafana_tls

  if [[ "${SKIP_BUILD:-0}" != "1" ]]; then
    log "building local images commerce-api:local and commerce-postgres:16-local"
    "$DOCKER" build -t commerce-api:local .
    "$DOCKER" build -t commerce-postgres:16-local deploy/postgres
  else
    log "SKIP_BUILD=1; reusing local images"
  fi

  log "waiting for platform control-plane components"
  wait_rollout ingress-nginx deployment/ingress-nginx-controller 240s
  "$KUBECTL" -n ingress-nginx wait --for=condition=complete \
    job/ingress-nginx-admission-create --timeout=180s
  "$KUBECTL" -n ingress-nginx wait --for=condition=complete \
    job/ingress-nginx-admission-patch --timeout=180s
  wait_rollout kube-system deployment/metrics-server 180s
  wait_rollout observability deployment/prometheus 240s
  wait_rollout observability deployment/blackbox-exporter 120s
  wait_rollout observability deployment/alertmanager 180s
  wait_rollout observability deployment/grafana 180s
  wait_rollout observability deployment/kube-state-metrics 180s
  wait_rollout observability deployment/otel-collector 180s
  wait_rollout observability deployment/tempo 180s
  wait_rollout observability deployment/loki 240s
  wait_rollout observability daemonset/promtail 180s
  wait_rollout mail deployment/mailpit 180s

  create_commerce_secrets

  log "applying commerce local overlay"
  "$KUBECTL" -n commerce delete job commerce-api-migrate --ignore-not-found >/dev/null
  "$KUBECTL" apply -k deploy/k8s/overlays/local

  log "waiting for commerce dependencies and migration"
  wait_rollout commerce statefulset/postgres 180s
  wait_rollout commerce deployment/redis 120s
  "$KUBECTL" -n commerce wait --for=condition=complete \
    job/commerce-api-migrate --timeout=300s

  log "restarting API/worker to pick up the freshly built local image"
  "$KUBECTL" -n commerce rollout restart deployment/commerce-api deployment/commerce-worker
  wait_rollout commerce deployment/commerce-api 240s
  wait_rollout commerce deployment/commerce-worker 180s

  log "cluster is up"
  status
}

status() {
  echo
  "$KUBECTL" get nodes -o wide
  echo
  "$KUBECTL" -n ingress-nginx get pods,svc
  echo
  "$KUBECTL" -n kube-system get deployment metrics-server
  echo
  "$KUBECTL" -n observability get pods,svc,ingress,pvc,netpol
  echo
  "$KUBECTL" -n mail get pods,svc,netpol
  echo
  "$KUBECTL" -n commerce get pods,svc,ingress,hpa,pdb,netpol,pvc,jobs,cronjobs
  echo
  cat <<'EOF'
Endpoints after `make cluster-forward`:
  API HTTP  : http://api.localhost:8080 (use: curl --resolve api.localhost:8080:127.0.0.1)
  API HTTPS : https://api.localhost:8443 (self-signed; curl -k --resolve api.localhost:8443:127.0.0.1)
  Grafana   : https://grafana.localhost:8443 (self-signed; curl -k --resolve grafana.localhost:8443:127.0.0.1)
  Grafana   : http://localhost:3000 (admin / admin; port-forward direto)
  Prometheus: http://localhost:9090
  Alertmgr  : http://localhost:9093
  Mailpit   : http://localhost:8025
  Tempo     : http://localhost:3200
  Loki      : http://localhost:3100
EOF
}

forward() {
  cleanup() {
    local pids
    pids="$(jobs -pr || true)"
    if [[ -n "$pids" ]]; then
      kill $pids 2>/dev/null || true
    fi
  }
  trap cleanup EXIT INT TERM

  log "forwarding ingress 8080/8443, Grafana 3000, Prometheus 9090, Alertmanager 9093, Mailpit 8025, Tempo 3200, Loki 3100"
  "$KUBECTL" -n ingress-nginx port-forward svc/ingress-nginx-controller 8080:80 8443:443 >/dev/null 2>&1 &
  "$KUBECTL" -n observability port-forward svc/grafana 3000:3000 >/dev/null 2>&1 &
  "$KUBECTL" -n observability port-forward svc/prometheus 9090:9090 >/dev/null 2>&1 &
  "$KUBECTL" -n observability port-forward svc/alertmanager 9093:9093 >/dev/null 2>&1 &
  "$KUBECTL" -n mail port-forward svc/mailpit 8025:8025 >/dev/null 2>&1 &
  "$KUBECTL" -n observability port-forward svc/tempo 3200:3200 >/dev/null 2>&1 &
  "$KUBECTL" -n observability port-forward svc/loki 3100:3100 >/dev/null 2>&1 &
  wait
}

case "${1:-}" in
  up) up ;;
  status) status ;;
  forward) forward ;;
  *)
    echo "Usage: $0 {up|status|forward}" >&2
    exit 2
    ;;
esac
