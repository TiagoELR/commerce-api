#!/usr/bin/env bash
# Restore drill: restores the latest pgBackRest backup into a throwaway PVC and
# temporary PostgreSQL pod, verifies the data, then removes the drill resources.
# Usage: scripts/restore-drill.sh [namespace] [pgbackrest-image]
# Requires kubectl access to the cluster running the local overlay.
set -euo pipefail

NAMESPACE="${1:-commerce}"
IMAGE="${2:-commerce-postgres:16-local}"
POD="postgres-restore-drill"
PVC="postgres-restore-drill-data"
CONFIG="pgbackrest --stanza=commerce --config=/etc/pgbackrest/pgbackrest.conf"

cleanup() {
  kubectl -n "$NAMESPACE" delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1 || true
  kubectl -n "$NAMESPACE" delete pvc "$PVC" --ignore-not-found --wait=false >/dev/null 2>&1 || true
}
trap cleanup EXIT

kubectl -n "$NAMESPACE" delete pod "$POD" --ignore-not-found --wait=true >/dev/null
kubectl -n "$NAMESPACE" delete pvc "$PVC" --ignore-not-found --wait=true >/dev/null

cat <<EOF | kubectl apply -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: ${PVC}
  namespace: ${NAMESPACE}
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 2Gi
---
apiVersion: v1
kind: Pod
metadata:
  name: ${POD}
  namespace: ${NAMESPACE}
  labels:
    app.kubernetes.io/name: postgres-restore-drill
spec:
  restartPolicy: Never
  securityContext:
    runAsUser: 999
    runAsGroup: 999
    fsGroup: 999
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: postgres
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      command: ["/bin/bash", "-c"]
      args:
        - |
          set -euo pipefail
          ${CONFIG} --pg1-path=/var/lib/postgresql/data/pgdata --delta restore
          exec docker-entrypoint.sh postgres -c archive_mode=off
      env:
        - name: PGDATA
          value: /var/lib/postgresql/data/pgdata
        - name: POSTGRES_USER
          value: commerce
        - name: POSTGRES_DB
          value: commerce
      readinessProbe:
        exec:
          command: ["pg_isready", "-U", "commerce", "-d", "commerce"]
        periodSeconds: 5
        failureThreshold: 30
      volumeMounts:
        - name: data
          mountPath: /var/lib/postgresql/data
        - name: pgbackrest-config
          mountPath: /etc/pgbackrest
          readOnly: true
        - name: pgbackrest-repo
          mountPath: /var/lib/pgbackrest
          readOnly: true
        - name: pgbackrest-log
          mountPath: /var/log/pgbackrest
  volumes:
    - name: data
      persistentVolumeClaim:
        claimName: ${PVC}
    - name: pgbackrest-config
      configMap:
        name: pgbackrest-config
    - name: pgbackrest-repo
      persistentVolumeClaim:
        claimName: pgbackrest-repo
        readOnly: true
    - name: pgbackrest-log
      emptyDir: {}
EOF

echo "Waiting for restored PostgreSQL pod to become ready..."
kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/${POD}" --timeout=180s

echo "Verifying restored data..."
ALEMBIC_VERSION="$(kubectl -n "$NAMESPACE" exec "$POD" -- \
  psql -U commerce -d commerce -tAc 'SELECT version_num FROM alembic_version')"
TABLE_SUMMARY="$(kubectl -n "$NAMESPACE" exec "$POD" -- \
  psql -U commerce -d commerce -tAc "
    SELECT 'users=' || (SELECT count(*) FROM users)
        || ' products=' || (SELECT count(*) FROM products)
        || ' orders=' || (SELECT count(*) FROM orders)
        || ' outbox_messages=' || (SELECT count(*) FROM outbox_messages)")"

echo "alembic_version=${ALEMBIC_VERSION}"
echo "$TABLE_SUMMARY"
test -n "$ALEMBIC_VERSION"
echo "Restore drill OK"
