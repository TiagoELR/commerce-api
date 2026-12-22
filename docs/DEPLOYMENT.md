# Plano de implantação

## 0. Pré-requisitos

- Cluster Kubernetes 1.28+ com ingress-nginx, metrics-server e (recomendado)
  cert-manager.
- PostgreSQL 16 gerenciado (RDS/Cloud SQL/CNPG) com backup PITR — ou
  auto-gerenciado com pgBackRest ([BACKUP.md](BACKUP.md)).
- Redis 7 gerenciado (ElastiCache/Memorystore) com autenticação/TLS.
- Registry de imagens (GHCR) e acesso do cluster ao registry.
- Domínio e certificado TLS.

## 1. Preparação (uma vez)

```bash
# 1.1 Segredos (nunca commitar)
kubectl create namespace commerce
kubectl -n commerce create secret generic commerce-api-secrets \
  --from-literal=SECRET_KEY="$(openssl rand -base64 48)" \
  --from-literal=JWT_KEYS="{\"v1\":\"$(openssl rand -base64 48 | tr -d '\n')\"}" \
  --from-literal=DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/commerce" \
  --from-literal=REDIS_URL="rediss://:pass@host:6379/0" \
  --from-literal=PAYMENT_WEBHOOK_SECRET="$(openssl rand -hex 32)" \
  --from-literal=SMTP_USER="..." \
  --from-literal=SMTP_PASSWORD="..."
# Adicione JWT_ACTIVE_KID no ConfigMap/ambiente (padrão v1) e, se usar captcha,
# CAPTCHA_PROVIDER + CAPTCHA_SECRET. SMTP_HOST fica no ConfigMap base (ajuste
# para o provedor real); em produção EMAIL_BACKEND deve ser smtp, senão a API
# recusa iniciar. ADMIN_MFA_REQUIRED=true já vem no patch de produção/staging:
# crie o admin e habilite MFA (/auth/mfa/setup + /auth/mfa/enable).

# 1.2 Ajuste configmap/ingress/hosts do overlay (troque your-domain.com pelo domínio real)
$EDITOR deploy/k8s/base/configmap.yaml
$EDITOR deploy/k8s/overlays/production/patch-configmap.yaml  # ALLOWED_HOSTS, CORS_ORIGINS, FRONTEND_URL, PAYMENT_PROVIDER
$EDITOR deploy/k8s/overlays/production/patch-ingress.yaml
$EDITOR deploy/k8s/examples/cert-manager-certificate.yaml

# 1.3 Valide os manifests e os guardrails de configuração
make k8s-validate       # kustomize build + kubeconform (strict)
make k8s-config-check   # ConfigMaps renderizados validados contra app.core.config.Settings
kubectl kustomize deploy/k8s/overlays/production | kubectl apply --dry-run=server -f -
```

> `make k8s-config-check` executa `scripts/validate_manifest_config.py`, que
> renderiza os overlays `local`, `staging` e `production` e passa o ConfigMap
> `commerce-api-config` por `Settings` com segredos sintéticos. Qualquer
> combinação que a API recusaria no startup (host wildcard em ambiente
> endurecido, CORS HTTP em produção, `PAYMENT_PROVIDER=fake` em produção etc.)
> falha o comando e o CI. Mantenha `ALLOWED_HOSTS`, `CORS_ORIGINS` e
> `FRONTEND_URL` de produção alinhados ao domínio do `patch-ingress.yaml`.

> Em produção use External Secrets/Sealed Secrets/Vault. O arquivo
> `secret.example.yaml` é apenas referência; há exemplos de External Secret,
> cert-manager, Kyverno (assinatura cosign/registries), CloudNativePG,
> Alertmanager e segredo do PgBouncer em `deploy/k8s/examples/`. O overlay de
> produção inclui PgBouncer (`pgbouncer:6432`, requer o Secret
> `pgbouncer-secrets` e `DATABASE_URL` apontando para ele). Com o pooler em
> transaction pooling, o patch de produção define
> `DB_PREPARED_STATEMENT_CACHE_SIZE=0` (desliga os caches do SQLAlchemy e do
> asyncpg) e o manifest do PgBouncer usa `MAX_PREPARED_STATEMENTS=0`,
> `IGNORE_STARTUP_PARAMETERS=extra_float_digits` e `emptyDir` graváveis em
> `/etc/pgbouncer` e `/tmp` (root filesystem read-only). Timeouts de sessão
> opcionais em milissegundos podem ser ligados via `DB_STATEMENT_TIMEOUT_MS`,
> `DB_LOCK_TIMEOUT_MS` e `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` (`0` desabilita).
> O overlay `deploy/k8s/overlays/staging` usa `ENVIRONMENT=staging`, 2 réplicas
> e `ADMIN_MFA_REQUIRED=true`.

## 2. Banco e migrações

1. Provisione o banco e o usuário da aplicação com privilégios apenas no schema
   `public` do banco `commerce`.
2. Habilite backup automático + PITR e teste uma restauração antes do go-live.
   Se o banco for auto-gerenciado, aplique `deploy/k8s/backup/overlays/production`
   e siga [BACKUP.md](BACKUP.md) (pgBackRest + S3-compatível).
3. Aplique migrações como Job, **antes** do rollout:

```bash
kubectl -n commerce delete job commerce-api-migrate --ignore-not-found
kubectl kustomize deploy/k8s/overlays/production | kubectl apply -f -
kubectl -n commerce wait --for=condition=complete job/commerce-api-migrate --timeout=300s
```

Regras: migrações devem ser compatíveis com a versão anterior (expand/contract).
Nunca remova colunas no mesmo release que deixa de usá-las.

## 3. Build e publicação

```bash
docker build -t ghcr.io/tiagoelr/commerce-api:0.1.0 .
docker push ghcr.io/tiagoelr/commerce-api:0.1.0
```

O CI (`.github/workflows/ci.yml`) roda lint, tipos (`mypy app scripts tests`),
migrações, testes com gate de cobertura de 90% em Python 3.12 e 3.13,
`pip-audit`, Bandit/Semgrep, actionlint/zizmor nos workflows, OpenAPI/breaking
(`oasdiff`), OWASP ZAP baseline
(warnings revisados em `.zap/rules.tsv`), E2E em container
(`scripts/e2e_smoke.py`), manifestos (`make k8s-validate` +
`scripts/validate_manifest_config.py`) e scan do repositório; constrói a
imagem, roda Trivy, gera SBOM CycloneDX e assina com cosign em `main`/tags. A
imagem só é publicada depois de passar pelos scans. A promoção para staging/produção é feita pelo
workflow `.github/workflows/deploy.yml` (verifica cosign, fixa a tag no overlay,
commita e aguarda o Argo CD; ver [`DELIVERY.md`](DELIVERY.md) e
[`CHANGE_MANAGEMENT.md`](CHANGE_MANAGEMENT.md)).

## 4. Rollout

```bash
kubectl -n commerce apply -k deploy/k8s/overlays/production
kubectl -n commerce rollout status deployment/commerce-api --timeout=300s
kubectl -n commerce rollout status deployment/commerce-worker --timeout=300s
```

Estratégia: `maxUnavailable: 0`, `maxSurge: 1`, `preStop` de 5 s e grace period
de 30 s para drenar conexões. O readiness só libera tráfego com Postgres OK.

O `commerce-worker` consome o outbox de e-mail/webhooks
(`EMAIL_DELIVERY=outbox`), expõe métricas em `:9100/metrics` e roda com 2+
réplicas (HPA 2–10, PDB `minAvailable: 1`, rolling update `maxUnavailable: 0`, probes em `/metrics`,
`topologySpreadConstraints` por hostname e `PriorityClass commerce-api-critical`);
o claim usa `FOR UPDATE SKIP LOCKED`. Mensagens em `processing` com lease vencido voltam a
`pending`; se já esgotaram `max_attempts`, viram `failed` (dead-letter) com
`processed_at`/`last_error`, e o retry administrativo usa `FOR UPDATE` com
auditoria no mesmo commit. O worker também exporta OTel/Sentry como
`commerce-api-worker`, continua o trace da requisição via `traceparent` e faz
flush dos spans no `SIGTERM`. O `CronJob commerce-cleanup` roda diariamente às
03:00 UTC (`python -m app.cli cleanup`) para aplicar a retenção em lotes
(`CLEANUP_BATCH_SIZE`, padrão 1000, commit por lote): tokens expirados,
idempotency keys (`CLEANUP_IDEMPOTENCY_DAYS`), outbox entregue/morto
(`CLEANUP_OUTBOX_DAYS`), `payment_events` (`CLEANUP_PAYMENT_EVENTS_DAYS`, 90
dias), `audit_logs` (`CLEANUP_AUDIT_LOGS_DAYS`, 365 dias), API keys expiradas
ou revogadas (`CLEANUP_API_KEYS_DAYS`, 180 dias) e carrinhos abandonados
(`CLEANUP_CART_DAYS`); todos os settings de retenção são validados positivos no
startup. Falhas transitórias de lote são logadas e o loop continua no próximo
poll; o shutdown isola erros de flush do OTel/Sentry, Redis e engine para não
mascarar o encerramento.

O checkout, o cancelamento e o reembolso aplicam
`PAYMENT_PROVIDER_TIMEOUT_SECONDS` (padrão 10 s no ConfigMap) às chamadas ao
provedor e retornam `502 PAYMENT_PROVIDER_ERROR` em timeout ou falha
inesperada. O checkout faz rollback de estoque/cupom/idempotência; o reembolso
persiste a reserva `pending` antes do gateway, marca o `Refund` como `failed`
em falha/timeout/rejeição (liberando a reserva) e não altera `refunded_amount`.
Para `PAYMENT_PROVIDER=hyperswitch`, defina `PAYMENT_WEBHOOK_SECRET` (igual ao
`payment_response_hash_key` do business profile) e `PAYMENT_PROVIDER_OPTIONS` no
Secret com `{"api_key":"snd_...","api_base":"https://hyperswitch.example.com"}`
e aponte o webhook de saída para `/api/v1/webhooks/payments/hyperswitch`.
Staging e produção validam no startup que `PAYMENT_WEBHOOK_SECRET` tem ≥32
caracteres, CORS usa apenas HTTPS sem wildcard, `EMAIL_DELIVERY=outbox`,
`RATE_LIMIT_ENABLED=true` e `ADMIN_MFA_REQUIRED=true`; produção também recusa
`PAYMENT_PROVIDER=fake`. O checkout mantém o pedido e a resposta de replay de
`Idempotency-Key` no mesmo commit; claims em andamento frescas retornam `409
IDEMPOTENCY_REQUEST_IN_PROGRESS` e podem ser recuperadas após
`IDEMPOTENCY_IN_PROGRESS_TIMEOUT_SECONDS` (padrão 120 s).

## 5. Verificação pós-deploy

```bash
kubectl -n commerce get pods,hpa,pdb,cronjob
kubectl -n commerce logs deployment/commerce-worker --tail=20
kubectl -n commerce port-forward svc/commerce-api 8000:80 &
curl -fsS localhost:8000/health/ready | jq
curl -fsS localhost:8000/metrics | head
# smoke test autenticado
curl -fsS -X POST https://api.your-domain.com/api/v1/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"email":"smoke@example.com","password":"Str0ng-Password-123","full_name":"Smoke"}'
```

Checklist: erro 5xx < 0,1%, p95 < 300 ms, HPA estável, sem restarts, logs JSON
sem stack traces, fila de webhooks sendo processada e duplicatas ignoradas.
Outbox: `commerce_outbox_messages_total{result="sent"}` crescendo e nenhum
`failed` inesperado; `kubectl -n commerce get jobs` mostra a limpeza recente.
Dead-letters podem ser inspecionados/reprocessados em
`/api/v1/admin/outbox/dead-letters`. Backup (banco auto-gerenciado):
`kubectl -n commerce get cronjob | grep pgbackrest` e `pgbackrest info` com
`status: ok`; o job `pgbackrest-check` diário sem falhas; workflow semanal
`restore-drill` verde. GitOps: com Argo CD, a Application
`commerce-production` sincronizada e o hook de migração concluído
([GITOPS.md](GITOPS.md)). Load smoke semanal (`load-smoke.yml`) e
`make load-smoke` dentro dos thresholds de SLO ([LOAD_TESTING.md](LOAD_TESTING.md)).

## 6. Rollback

1. `kubectl -n commerce rollout undo deployment/commerce-api` (imagem anterior).
2. Migrações: mantenha compatibilidade para não precisar de downgrade. Se
   inevitável, `alembic downgrade -1` exige janela e backup verificado.
3. Se o problema for de dados, restaure PITR para uma instância nova e aponte o
   `DATABASE_URL` — nunca sobrescreva o banco atual.

## 7. Operação contínua

| Item | Meta |
|---|---|
| Disponibilidade | 99,9% (SLO e orçamento em [`SLO.md`](SLO.md)) |
| p95 latência | < 300 ms (leitura), < 800 ms (checkout); SLO de alerta 500 ms |
| RPO / RTO | 1 min (WAL contínuo) / 30 min |
| Réplicas mínimas | 3 (produção 4) |
| Pool DB total | pods × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) < `max_connections` (ou via PgBouncer) |

Alertas implementados em `deploy/observability/prometheus-rules.yaml` (runbooks
em [`RUNBOOKS.md`](RUNBOOKS.md)):

- SLO: fast burn 14,4x, slow burn 6x e p95 > 500 ms;
- `5xx rate > 1%` por 5 min e p95 > 1 s por 10 min;
- pool de DB > 80% ou overflow em uso;
- taxa de falha de checkout > 20%;
- webhooks assinados inválidos/rejeitados;
- outbox com mensagens em dead-letter (`result="failed"`);
- pedidos criados sem nenhum pago em 1 h;
- pods `commerce-api` com readiness falhando (`CommerceApiPodNotReady`);
- `commerce-worker` sem scrape/fora do ar (`CommerceWorkerDown`);
- Job de migração falhando (`kube_job_status_failed` via kube-state-metrics);
- backup/check pgBackRest falhando (`CommerceBackupJobFailed`) ou full/diff
  atrasados (`CommerceBackupFullStale`, `CommerceBackupDiffStale`);
- probes HTTP/HTTPS e certificado TLS (`BlackboxExporterDown`,
  `CommerceApiEndpointProbeFailed`, `CommerceApiTlsCertificateExpiring`,
  `CommerceApiTlsCertificateCritical`);
- alertas LogQL do ruler do Loki (`worker_batch_failed`,
  `unhandled_exception`, erros de provider/refund, reuso de refresh token e
  falhas de entrega do outbox).

Redis indisponível degrada throttle geral/webhooks (fail-open) e **bloqueia**
auth/MFA/checkout com 503 `RATE_LIMIT_UNAVAILABLE` (fail-closed); monitore o
Redis com o exporter do seu provedor e alerte quando `GET /health/ready`
retornar 503.

Tracing (OTLP), Sentry, métricas de negócio, SLOs e correlação de logs estão
detalhados em [`OBSERVABILITY.md`](OBSERVABILITY.md) e [`SLO.md`](SLO.md).
Incidentes em [`INCIDENT_RESPONSE.md`](INCIDENT_RESPONSE.md).

## 8. Segurança operacional

- Rotacione `JWT_KEYS`/`JWT_ACTIVE_KID` sem downtime: adicione a nova chave,
  ative o novo `kid`, aguarde o TTL dos tokens e remova a antiga
  ([`SECURITY.md`](SECURITY.md), [`adr/0003`](adr/0003-jwt-key-rotation.md)).
- Exija MFA para admins (`ADMIN_MFA_REQUIRED=true` em staging/produção) e
  habilite captcha se cadastro/login estiverem expostos.
- Rotacione credenciais de banco/Redis via secret manager; em produção prefira
  PgBouncer + PostgreSQL HA gerenciado (exemplo CloudNativePG).
- Restrinja `/metrics` e `/docs` (docs já desabilitado em produção).
- Mantenha as NetworkPolicies ativas: a API/worker só recebem ingress do
  ingress-nginx/observability e saem apenas para DNS, Postgres/Redis, OTel,
  SMTP e HTTPS; `observability` tem default-deny com liberações por componente;
  `mail` aceita apenas SMTP (`1025`) do commerce/Alertmanager e Postgres/Redis
  locais aceitam apenas os pods da aplicação.
- Pod Security Admission: `commerce` e `mail` aplicam `restricted`;
  `observability` usa `enforce: privileged` com `audit/warn: restricted` porque
  o DaemonSet `promtail` lê `/var/log/pods` via `hostPath` como root (os demais
  workloads da stack passam em `restricted`). Mantenha os `securityContext`
  non-root, seccomp `RuntimeDefault`, `allowPrivilegeEscalation: false`,
  `drop: ["ALL"]` e rootfs read-only sempre que possível.
- `ResourceQuota` + `LimitRange` em `commerce`, `observability` e `mail` limitam
  CPU/memória/pods/PVCs e aplicam defaults/máximos por container;
  `PriorityClass commerce-api-critical` prioriza API/worker/migração/cleanup/
  PgBouncer. O worker é escalado pelo HPA (2–10) com PDB `minAvailable: 1`.
- Ingress com HSTS (`preload`), rate limit/burst/conexões e headers de segurança
  no nginx; TLS termina no ingress e não exponha interfaces administrativas
  (Grafana exige credenciais fortes fora do ambiente local).
- Rode `pip-audit` e Trivy no CI (já configurado) e atualize dependências
  semanalmente via Dependabot.
- Teste restore de backup trimestralmente e o fluxo de rollback em staging.

## 10. Cluster local completo (Docker Desktop Kubernetes)

O cluster local single-node sobe **todos os componentes como workloads
separados** em namespaces próprios: plataforma de ingress/métricas, stack de
observabilidade, servidor SMTP de desenvolvimento e a aplicação commerce.

Pré-requisitos: Docker Desktop com Kubernetes habilitado (recomendado alocar
pelo menos 4 CPUs e 4–6 GiB de memória), `kubectl`, `kustomize`, `kubeconform`
e `openssl` no `PATH`.

```bash
# Bootstrap idempotente: build das imagens locais, apply da plataforma,
# segredos/TLS, overlay commerce, espera dos rollouts e da migração.
make cluster-up

# Visão consolidada de nodes, pods, services, HPA, PDB, NetworkPolicies e PVCs
make cluster-status

# Port-forwards para ingress, Grafana, Prometheus, Alertmanager, Mailpit,
# Tempo e Loki (deixe o terminal aberto)
make cluster-forward
```

O script `scripts/local-cluster.sh up` executa, de forma idempotente:

1. `kubectl apply -k deploy/k8s/platform` (namespaces `ingress-nginx`,
   `kube-system`, `observability` e `mail`);
2. build das imagens locais `commerce-api:local` e
   `commerce-postgres:16-local` (use `SKIP_BUILD=1 ./scripts/local-cluster.sh up`
   para reutilizar as imagens já construídas);
3. espera de rollout dos componentes da plataforma e dos Jobs de admissão do
   ingress-nginx;
4. criação do namespace `commerce`, do Secret `commerce-api-secrets` (apenas
   se ainda não existir) e do Secret TLS self-signed `commerce-api-tls` para
   `api.localhost`;
5. apply do overlay `deploy/k8s/overlays/local`, espera do Postgres/Redis/Job
   de migração e `rollout restart` da API e do worker para garantir que a imagem
   local atualizada seja usada.

### Componentes do cluster local

| Namespace | Componentes | Função |
|---|---|---|
| `ingress-nginx` | `ingress-nginx-controller` (Service NodePort `30080`/`30443`) e Jobs de admissão | Ingress com TLS; bloqueia `/metrics` com HTTP 403 via `server-snippet` |
| `kube-system` | `metrics-server` (`--kubelet-insecure-tls` para o kubelet do Docker Desktop) | Métricas de CPU/memória para `kubectl top` e HPA |
| `observability` | `prometheus`, `blackbox-exporter`, `alertmanager`, `grafana` (PVC `grafana-data`), `kube-state-metrics`, `otel-collector`, `tempo`, `loki` (ruler), `promtail` | Métricas, probes HTTP/TLS, alertas, dashboards, traces e logs; NetworkPolicy default-deny e `ResourceQuota`/`LimitRange` |
| `mail` | `mailpit` (SMTP `1025`, UI/API HTTP `8025`) | Captura SMTP local com PSA `restricted`, NetworkPolicy (só SMTP do commerce/Alertmanager) e quota/limits |
| `commerce` | `postgres` StatefulSet + PVC + pgBackRest, `redis`, 2 réplicas de `commerce-api`, 2 réplicas de `commerce-worker` (HPA 2–10, PDB), Job de migração, CronJobs de backup/cleanup, HPA `2–4`, PDB `minAvailable: 1`, NetworkPolicies, ResourceQuota/LimitRange, `PriorityClass` e Ingress | Aplicação e dependências com PSA `restricted` |

### Endpoints após `make cluster-forward`

| Serviço | URL | Observação |
|---|---|---|
| API HTTP | `http://api.localhost:8080` | redireciona para HTTPS; use `curl --resolve api.localhost:8080:127.0.0.1` |
| API HTTPS | `https://api.localhost:8443` | certificado self-signed (`curl -k --resolve api.localhost:8443:127.0.0.1`) |
| Grafana (Ingress) | `https://grafana.localhost:8443` | Ingress `grafana.localhost`; TLS self-signed (`observability/grafana-tls`); home abre o dashboard `Commerce API` (`/d/commerce-api/commerce-api`); use `curl -k --resolve grafana.localhost:8443:127.0.0.1` |
| Grafana (port-forward) | `http://localhost:3000` | `admin` / `admin`; datasources e dashboard provisionados |
| Prometheus | `http://localhost:9090` | targets, regras e alertas |
| Alertmanager | `http://localhost:9093` | envia alertas por e-mail para o Mailpit |
| Mailpit | `http://localhost:8025` | UI/API (`/api/v1/messages`) com SMTP em `1025` |
| Tempo | `http://localhost:3200` | API de traces OTLP |
| Loki | `http://localhost:3100` | API de logs |

O Ingress também responde diretamente nas NodePorts `http://127.0.0.1:30080`
e `https://127.0.0.1:30443` (com `Host: api.localhost`).

```bash
curl -fsS -k --resolve api.localhost:8443:127.0.0.1 \
  https://api.localhost:8443/health/ready
# 403 esperado: /metrics não é exposto pelo Ingress
curl -k -o /dev/null -w '%{http_code}\n' --resolve api.localhost:8443:127.0.0.1 \
  https://api.localhost:8443/metrics
kubectl -n commerce exec deployment/commerce-api -- \
  python -m app.cli create-admin --email admin@commerce.dev
```

### Decisões e notas do ambiente local

- **Migração de instalações antigas (Postgres em `emptyDir`)**: o Deployment
  `postgres` foi substituído por um StatefulSet com PVC; os dados antigos são
  descartados. Remova `kubectl -n commerce delete deployment postgres` e o Job
  de migração antes de aplicar o overlay, e recrie o admin ao final. Com o PVC,
  restarts do pod preservam os dados.
- Se o Job de migração ou o `pgbackrest-stanza-create` esgotarem as tentativas
  por o Postgres ainda não estar pronto, delete o Job e reaplique o overlay (ou
  rode `make backup-bootstrap`).
- O overlay local usa `ENVIRONMENT=local` (logs em console, Swagger exposto
  via `DOCS_ENABLED=true`, CORS HTTP e `ALLOWED_HOSTS` com `*` para o scrape
  por IP do pod). Isso evita acionar os guardrails fail-closed de
  `staging`/`production` sem depender de segredos de produção. Os overlays
  `staging` e `production` continuam com validações rígidas; `make
  k8s-config-check` falha se algum overlay deixar de iniciar.
- E-mail usa `EMAIL_BACKEND=smtp` apontando para
  `mailpit.mail.svc.cluster.local:1025` (`SMTP_STARTTLS=false`) e
  `EMAIL_DELIVERY=outbox`: a API grava no outbox e o `commerce-worker` entrega
  no Mailpit. A UI/API do Mailpit permite inspecionar o link de verificação e
  os alertas do Alertmanager.
- Os probes de startup/liveness/readiness usam `GET /health/live` e
  `/health/ready` sem header `Host` customizado: o
  `HealthExemptTrustedHostMiddleware` isenta esses dois caminhos da validação
  de `ALLOWED_HOSTS`, então o kubelet pode usar o IP do pod em qualquer
  overlay sem enfraquecer a checagem de Host nas rotas de API. O overlay local
  inclui `*` em `ALLOWED_HOSTS` para o scrape do Prometheus por IP do pod; a
  NetworkPolicy restringe o ingresso às portas `8000`/`9100` aos namespaces
  `ingress-nginx` e `observability`.
- `OTEL_ENABLED=true` com `OTEL_TRACES_SAMPLE_RATIO=1.0` exportando para
  `otel-collector.observability.svc.cluster.local:4318`; o collector envia para
  o Tempo. O Prometheus descobre os pods da API/worker via Kubernetes SD e
  carrega as regras nativas geradas de `deploy/observability/`.
- O Promtail roda como DaemonSet com `HOSTNAME=spec.nodeName` (o Promtail 3
  filtra pods pelo nó usando essa variável), monta `/var/log/pods` e
  `/var/lib/docker/containers` e usa o stage `docker` porque o Docker Desktop
  grava logs em JSON Docker. Em nós containerd/CRI, troque `docker` por `cri`.
- Hardening no cluster local: `commerce` e `mail` aplicam PSA `restricted`
  (Postgres/Redis/Mailpit com non-root, seccomp `RuntimeDefault`, drop ALL e
  `/tmp`/dados em `emptyDir` graváveis); `observability` usa
  `enforce: privileged` + `audit/warn: restricted` apenas para permitir o
  Promtail com `hostPath`/root, e os demais pods passam em `restricted`.
  `ResourceQuota`/`LimitRange` limitam consumo por namespace, o Grafana persiste
  em PVC `grafana-data` (5 Gi) e as NetworkPolicies isolam Postgres/Redis,
  `mail` e o tráfego interno de `observability`. O script preserva os labels de
  namespace ao criar segredos/TLS em execuções repetidas.
- Se o worker não estiver rodando, e-mails ficam `pending` em
  `outbox_messages`; nada é perdido. Rode `python -m app.worker --once` para
  drenar um lote manualmente.
- Em Docker Desktop as imagens locais ficam disponíveis ao cluster com
  `imagePullPolicy: IfNotPresent`; não é necessário registry.
- O `port-forward` morre ao fechar o terminal; use `make cluster-forward` para
  reabrir toda a stack ou `make k8s-forward` apenas para a API (`8000`/`8080`).
- Backup/restore local: `make backup-info`, `make backup-full`,
  `make backup-check` e `make restore-drill` ([BACKUP.md](BACKUP.md)).
- Validação offline dos manifests (inclui `deploy/k8s/platform`):
  `make k8s-validate` (kustomize v5.8.3 + kubeconform v0.8.0) e
  `make k8s-config-check` (ConfigMaps renderizados contra `Settings`); deploy
  contínuo com Argo CD em [GITOPS.md](GITOPS.md).
- `make k8s-deploy` recompila a imagem, aplica apenas o overlay e reinicia
  API/worker; `make cluster-up` é o bootstrap completo da plataforma + app.
- Testes de carga locais com k6: seed dedicado, `make load-*` e resultados de
  referência em [LOAD_TESTING.md](LOAD_TESTING.md).
- Troubleshooting rápido: pods `Pending` indicam memória insuficiente no Docker
  Desktop; se uma porta do `cluster-forward` estiver ocupada, encerre o
  processo antigo (`pgrep -af port-forward`); se o Promtail ficar `Not ready`,
  confira se `HOSTNAME` está definido com o nome do nó e se os mounts de logs
  existem no nó; para diagnosticar alertas, consulte `kubectl -n observability
  logs deployment/alertmanager` e o Mailpit.

## 9. Capacidade inicial sugerida

| Recurso | Requests | Limits |
|---|---|---|
| API | 250m / 256Mi | 1 CPU / 512Mi |
| Worker | 50m / 128Mi | 500m / 256Mi (HPA 2–10) |
| Postgres | 2 vCPU / 8 GB | conexões via pooler |
| Redis | 1 GB | `allkeys-lru` |

Ajuste com base em carga real; o HPA escala de 4→30 pods em produção e o PDB
mantém no mínimo 2 disponíveis durante manutenção.
