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
  --from-literal=DATABASE_URL="postgresql+asyncpg://user:pass@host:5432/commerce" \
  --from-literal=REDIS_URL="rediss://:pass@host:6379/0" \
  --from-literal=PAYMENT_WEBHOOK_SECRET="$(openssl rand -hex 32)" \
  --from-literal=SMTP_USER="..." \
  --from-literal=SMTP_PASSWORD="..."
# SMTP_HOST fica no ConfigMap base (ajuste para o provedor real);
# em produção EMAIL_BACKEND deve ser smtp, senão a API recusa iniciar.

# 1.2 Ajuste configmap/ingress/hosts do overlay
$EDITOR deploy/k8s/base/configmap.yaml
$EDITOR deploy/k8s/overlays/production/patch-ingress.yaml

# 1.3 Valide os manifests
make k8s-validate   # kustomize build + kubeconform (strict)
kubectl kustomize deploy/k8s/overlays/production | kubectl apply --dry-run=server -f -
```

> Em produção use External Secrets/Sealed Secrets/Vault. O arquivo
> `secret.example.yaml` é apenas referência.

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
docker build -t ghcr.io/your-org/commerce-api:0.1.0 .
docker push ghcr.io/your-org/commerce-api:0.1.0
```

O CI (`.github/workflows/ci.yml`) roda lint, tipos, migrações, testes com gate de
cobertura, `pip-audit` e scan do repositório; constrói a imagem, roda Trivy,
gera SBOM CycloneDX e assina com cosign em `main`/tags. A imagem só é publicada
depois de passar pelos scans.

## 4. Rollout

```bash
kubectl -n commerce apply -k deploy/k8s/overlays/production
kubectl -n commerce rollout status deployment/commerce-api --timeout=300s
kubectl -n commerce rollout status deployment/commerce-worker --timeout=300s
```

Estratégia: `maxUnavailable: 0`, `maxSurge: 1`, `preStop` de 5 s e grace period
de 30 s para drenar conexões. O readiness só libera tráfego com Postgres OK.

O `commerce-worker` consome o outbox de e-mail (`EMAIL_DELIVERY=outbox`), expõe
métricas em `:9100/metrics` e pode rodar com várias réplicas: o claim usa
`FOR UPDATE SKIP LOCKED`. O `CronJob commerce-cleanup` roda diariamente às 03:00
UTC (`python -m app.cli cleanup`) para aplicar a retenção. Falhas transitórias
de lote são logadas e o loop continua no próximo poll; o shutdown isola erros
de flush do OTel/Sentry, Redis e engine para não mascarar o encerramento.

O checkout aplica `PAYMENT_PROVIDER_TIMEOUT_SECONDS` (padrão 10 s no ConfigMap)
às chamadas ao provedor e retorna `502 PAYMENT_PROVIDER_ERROR` em timeout ou
falha inesperada, com rollback de estoque/cupom/idempotência.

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
Backup (banco auto-gerenciado): `kubectl -n commerce get cronjob | grep pgbackrest`
e `pgbackrest info` com `status: ok`; o job `pgbackrest-check` diário sem falhas.
GitOps: com Argo CD, a Application `commerce-production` sincronizada e o hook
de migração concluído ([GITOPS.md](GITOPS.md)).

## 6. Rollback

1. `kubectl -n commerce rollout undo deployment/commerce-api` (imagem anterior).
2. Migrações: mantenha compatibilidade para não precisar de downgrade. Se
   inevitável, `alembic downgrade -1` exige janela e backup verificado.
3. Se o problema for de dados, restaure PITR para uma instância nova e aponte o
   `DATABASE_URL` — nunca sobrescreva o banco atual.

## 7. Operação contínua

| Item | Meta |
|---|---|
| Disponibilidade | 99,9% |
| p95 latência | < 300 ms (leitura), < 800 ms (checkout) |
| RPO / RTO | 1 min (WAL contínuo) / 30 min |
| Réplicas mínimas | 3 (produção 4) |
| Pool DB total | pods × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) < `max_connections` |

Alertas recomendados (implementados em
`deploy/observability/prometheus-rules.yaml`):

- `5xx rate > 1%` por 5 min;
- p95 > 1 s por 10 min;
- pool de DB > 80% ou overflow em uso;
- taxa de falha de checkout > 20%;
- webhooks assinados inválidos/rejeitados;
- outbox com mensagens em dead-letter (`result="failed"`);
- pedidos criados sem nenhum pago em 1 h;
- pods indisponíveis/readiness falhando;
- Job de migração falhando (`kube_job_status_failed` via kube-state-metrics).

Redis indisponível degrada rate limit/denylist de forma controlada (fail-open);
monitore o Redis com o exporter do seu provedor e alerte quando o readiness
`GET /health/ready` retornar 503.

Tracing (OTLP), Sentry, métricas de negócio e correlação de logs estão
detalhados em [`OBSERVABILITY.md`](OBSERVABILITY.md).

## 8. Segurança operacional

- Rotacione `SECRET_KEY` com janela de dupla validação (emitir novos tokens e
  aceitar antigos até expirarem) ou force re-login.
- Rotacione credenciais de banco/Redis via secret manager.
- Restrinja `/metrics` e `/docs` (docs já desabilitado em produção).
- Mantenha NetworkPolicy ativa: apenas o ingress acessa o pod; saída somente
  para DNS, Postgres e Redis.
- Rode `pip-audit` e Trivy no CI (já configurado) e atualize dependências
  semanalmente via Dependabot.
- Teste restore de backup trimestralmente e o fluxo de rollback em staging.

## 10. Ambiente local (Docker Desktop Kubernetes)

O overlay `deploy/k8s/overlays/local` sobe a API com 1 réplica, PostgreSQL
(StatefulSet `postgres-0` com PVC persistente + pgBackRest/WAL archiving) e
Redis (efêmero) no cluster, sem Ingress/NetworkPolicy da API/HPA/PDB. Inclui
também os CronJobs de backup (`pgbackrest-full/diff/check`). O acesso é feito
por `port-forward`.

```bash
# 1. Build das imagens locais (API e Postgres + pgBackRest)
docker build -t commerce-api:local .
docker build -t commerce-postgres:16-local deploy/postgres

# 2. Namespace + segredos (dados de exemplo apenas para o cluster local)
kubectl create namespace commerce
kubectl -n commerce create secret generic commerce-api-secrets \
  --from-literal=SECRET_KEY="$(openssl rand -base64 48)" \
  --from-literal=DATABASE_URL="postgresql+asyncpg://commerce:commerce@postgres:5432/commerce" \
  --from-literal=REDIS_URL="redis://redis:6379/0" \
  --from-literal=PAYMENT_WEBHOOK_SECRET="$(openssl rand -hex 32)"

# 3. Deploy + migração + stanza do pgBackRest
kubectl apply -k deploy/k8s/overlays/local
kubectl -n commerce rollout status statefulset/postgres --timeout=180s
kubectl -n commerce wait --for=condition=complete job/pgbackrest-stanza-create --timeout=300s
kubectl -n commerce wait --for=condition=complete job/commerce-api-migrate --timeout=300s
kubectl -n commerce rollout status deployment/commerce-api --timeout=180s
kubectl -n commerce rollout status deployment/commerce-worker --timeout=180s

# 4. Acesso + admin
make k8s-forward
kubectl -n commerce exec deployment/commerce-api -- \
  python -m app.cli create-admin --email admin@commerce.dev
```

Notas do ambiente local:

- **Migração de instalações antigas (Postgres em `emptyDir`)**: o Deployment
  `postgres` foi substituído por um StatefulSet com PVC; os dados antigos são
  descartados. Remova `kubectl -n commerce delete deployment postgres` e o Job
  de migração antes de aplicar o overlay, e recrie o admin ao final. Com o PVC,
  restarts do pod preservam os dados.
- Se o Job de migração ou o `pgbackrest-stanza-create` esgotarem as tentativas
  por o Postgres ainda não estar pronto, delete o Job e reaplique o overlay (ou
  rode `make backup-bootstrap`).
- `ENVIRONMENT=staging` é usado para expor Swagger em `/docs`; o overlay de
  produção mantém as validações rígidas (`ENVIRONMENT=production`).
- Os probes enviam `Host: localhost` (o `TrustedHostMiddleware` rejeita o IP do
  pod); no overlay de produção o Host é `api.example.com`.
- E-mail usa `EMAIL_BACKEND=console` + `EMAIL_DELIVERY=outbox`: a API grava no
  outbox e o worker imprime o link
  (`kubectl -n commerce logs deployment/commerce-worker | grep verify-email`).
- Se o worker não estiver rodando, e-mails ficam `pending` em
  `outbox_messages`; nada é perdido. Rode `python -m app.worker --once` para
  drenar um lote manualmente.
- Em Docker Desktop as imagens locais ficam disponíveis ao cluster com
  `imagePullPolicy: IfNotPresent`; não é necessário registry.
- O `port-forward` morre ao fechar o terminal; use `make k8s-forward` para
  reabrir (portas 8000 e 8080).
- Backup/restore local: `make backup-info`, `make backup-full`,
  `make backup-check` e `make restore-drill` ([BACKUP.md](BACKUP.md)).
- Validação offline dos manifests: `make k8s-validate` (kustomize v5.8.3 +
  kubeconform v0.8.0); deploy contínuo com Argo CD em
  [GITOPS.md](GITOPS.md).
- `make k8s-deploy` recompila a imagem, aplica o overlay e reinicia API/worker
  para garantir que a tag local `commerce-api:local` atualizada seja usada.
- Testes de carga locais com k6: seed dedicado, `make load-*` e resultados de
  referência em [LOAD_TESTING.md](LOAD_TESTING.md).

## 9. Capacidade inicial sugerida

| Recurso | Requests | Limits |
|---|---|---|
| API | 250m / 256Mi | 1 CPU / 512Mi |
| Worker | 50m / 128Mi | 500m / 256Mi |
| Postgres | 2 vCPU / 8 GB | conexões via pooler |
| Redis | 1 GB | `allkeys-lru` |

Ajuste com base em carga real; o HPA escala de 4→30 pods em produção e o PDB
mantém no mínimo 2 disponíveis durante manutenção.
