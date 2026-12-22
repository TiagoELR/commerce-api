# Commerce API

[![CI](https://github.com/TiagoELR/commerce-api/actions/workflows/ci.yml/badge.svg)](https://github.com/TiagoELR/commerce-api/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)
[![Container](https://img.shields.io/badge/ghcr.io-commerce--api-blue.svg)](https://github.com/TiagoELR/commerce-api/pkgs/container/commerce-api)

API REST de e-commerce em **FastAPI**, assíncrona, preparada para produção em
Kubernetes. Autenticação completa (Argon2id, JWT access com rotação de chaves +
refresh com rotação e detecção de reuso, MFA TOTP, captcha opcional), API keys
B2B com escopos e rotação, catálogo, estoque, carrinho, cupons, pedidos,
pagamentos plugáveis (fake + Hyperswitch HTTP self-hostable), reembolsos totais/parciais e
webhooks idempotentes.

## Stack

| Camada | Tecnologia |
|---|---|
| HTTP | FastAPI + Uvicorn |
| Dados | PostgreSQL 16 + SQLAlchemy 2 (async) + asyncpg (PgBouncer em produção) |
| Migrações | Alembic |
| Cache/rate limit | Redis 7 |
| Auth | Argon2id, JWT HS256/HS512 com `kid` obrigatório/`JWT_KEYS` e revogação por `session_version`, refresh tokens opacos com hash SHA-256, API keys B2B com escopos (`X-API-Key`), MFA TOTP (RFC 6238, anti-replay), captcha opcional (Turnstile/hCaptcha), lockout por conta |
| Observabilidade | structlog (JSON + trace_id), Prometheus (HTTP/negócio/pool/SLO), blackbox exporter (HTTP/TLS), Loki ruler (LogQL), OpenTelemetry (OTLP), Sentry opcional, Grafana/Loki/Tempo/Alertmanager |
| Stack local completa | ingress-nginx, metrics-server, Prometheus, blackbox-exporter, Alertmanager, Grafana, kube-state-metrics, OTel Collector, Tempo, Loki, Promtail, Mailpit |
| Assincronia | Outbox transacional + worker com retry/backoff + DLQ administrativa + CronJob de retenção |
| Testes | pytest + pytest-asyncio + httpx + fakeredis + Hypothesis (property tests) + E2E smoke em container (`scripts/e2e_smoke.py`) |
| Carga | k6 (Apache-2.0) via binário local ou imagem oficial Docker |
| Deploy | Docker multi-stage, Kubernetes (Kustomize staging/produção + cluster local), Argo CD, GitHub Actions com cosign/SBOM/SAST/DAST |

## Estrutura

```
app/
  api/          rotas HTTP (v1), dependências e RBAC
  core/         config, segurança, erros, logging, rate limit
  db/           engine, sessão, Unit of Work
  models/       entidades SQLAlchemy
  repositories/ acesso a dados (Repository pattern)
  services/     regras de negócio e transações
  schemas/      contratos Pydantic
  payments/     contrato agnóstico + fake assinado + adapter Hyperswitch HTTP
  cli.py        bootstrap de administradores e rotina de limpeza
  worker.py     consumidor do outbox (e-mail com retry/backoff)
migrations/     migrações Alembic
tests/          testes de integração e unitários
deploy/k8s/     manifests base + overlays (API, worker, Postgres local)
deploy/k8s/platform/ plataforma local completa (ingress-nginx, metrics-server,
                    observability, Mailpit) em workloads separados
deploy/k8s/backup/ pgBackRest (config, CronJobs, overlay POSIX local e S3)
deploy/gitops/  AppProject + Applications (staging/produção) do Argo CD
deploy/k8s/examples/ exemplos External Secrets, cert-manager, Kyverno, CloudNativePG, Alertmanager e PgBouncer
deploy/observability/ regras Prometheus/SLO + dashboard Grafana (17 painéis)
deploy/postgres/ imagem local postgres:16 + pgBackRest
scripts/        bootstrap do cluster local, seed de carga, dump OpenAPI, regras e drills de restore
load/           cenários k6 e wrapper Docker (lib, login, checkout, webhooks, smoke)
docs/           arquitetura, segurança, SLO/runbooks, API, erros, incidentes, mudanças, backup, GitOps, carga, implantação e ADRs
```

## Repositório público e segredos

Este repositório é público, mas **nenhum segredo real é versionado**:

- `.env` e arquivos `*.kubeconfig`/`kubeconfig*` estão no `.gitignore`;
  `secret.example.yaml` e `.env.example` contêm apenas placeholders.
- Credenciais de deploy (GHCR, Argo CD, SMTP, S3, pagamentos) ficam em GitHub
  Environments/Secrets ou em Secrets do Kubernetes/External Secrets; nunca em
  ConfigMaps, manifests ou código.
- Em produção use `External Secrets`, `Sealed Secrets` ou Vault para
  `commerce-api-secrets` e rotacione qualquer valor que tenha sido exposto.
- O provider de pagamento padrão de produção é o Hyperswitch (Apache-2.0,
  self-hostable); `api_key`/`api_base` vêm do Secret.

## Rodando localmente

Pré-requisitos: Docker + Docker Compose.

```bash
cp .env.example .env
# gere um segredo real para SECRET_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
docker compose up --build
```

- API: http://localhost:8000
- Swagger: http://localhost:8000/docs
- Métricas: http://localhost:8000/metrics

O container aplica `alembic upgrade head` antes de subir a API. Crie o primeiro
administrador:

```bash
docker compose exec api python -m app.cli create-admin --email admin@example.com
```

### Sem Docker

```bash
# com uv (recomendado, usa o lockfile)
uv sync --frozen --extra dev
cp .env.example .env            # ajuste DATABASE_URL e REDIS_URL
uv run alembic upgrade head
uv run uvicorn app.main:app --reload

# ou com venv/pip
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

## Dependências e supply chain

- `uv.lock` é a fonte de verdade: `make lock` regenera, `make audit` roda o
  `pip-audit`. O Docker instala a partir do lock com `--require-hashes`.
- O CI roda `pip-audit`, Trivy (repositório + imagem), gera SBOM CycloneDX,
  aplica gate de cobertura (90%), roda E2E em container e assina a imagem com
  cosign em `main`/tags.
- Dependabot atualiza `uv.lock`, imagens e GitHub Actions semanalmente.

## Testes

Os testes exigem PostgreSQL. O banco padrão é
`commerce_test` em `localhost:5432` (criado pelo `docker/postgres/init.sql`).

```bash
# com o compose no ar:
make test        # ou: uv run pytest -q
make cov         # cobertura com gate de 90%
```

Cobertura atual (324 testes, ~94,6% de cobertura de branches): fluxo de
cadastro/verificação/reenvio/login, rotação e reuso de refresh, rotação de
chaves JWT (`kid` obrigatório, rejeição sem `kid`), revogação de access tokens
por `session_version`, logout com denylist, reset de senha (tokens pendentes
invalidados e consumo atômico/concorrente), perfil, MFA TOTP/setup/login/
disable, anti-replay, reenroll com senha + código e exigência para admin,
captcha, lockout por conta e fail-closed, middlewares ASGI (request ID,
headers de segurança, limite de corpo 413 declarado/chunked), redação de logs e
e-mail console sem corpo, API keys B2B (hash
SHA-256, exibição única, escopos, expiração, rotação, revogação, isolamento por
usuário, auditoria e rate limit por hash), exclusão/anonimização LGPD, RBAC,
auditoria administrativa, CRUD de catálogo/cupons, endereços, carrinho, checkout
com cupom, baixa/restauração de estoque, webhook assinado, idempotência de
checkout, testes de concorrência (overselling, `max_uses`, webhooks duplicados,
corrida cancelamento x pagamento, criação de carrinho e rotação de refresh),
rate limit fail-open/fail-closed e por usuário, health check degradado
(Postgres/Redis), validação de configuração de produção, headers de
segurança/HSTS e docs ocultos em produção, isenção de Host em probes de
health sem afrouxar rotas de API, headers automáticos de depreciação
(`Deprecation`/`Sunset`/`Link`) com contrato OpenAPI/CORS, entrega de e-mail
(console, SMTP com starttls/login e links), circuit breaker/timeout SMTP,
bootstrap de observabilidade (OTLP, Sentry, tracing e shutdown), feature flags,
snapshot OpenAPI, CLI administrativa, worker do outbox, observabilidade do
worker com spans `outbox.dispatch_batch`/`outbox.deliver`, propagação de
`traceparent` da requisição para a entrega e shutdown com flush, dead-letter
retry e payloads inválidos no outbox, reembolsos totais/parciais com auditoria/eventos/
métricas e reconciliação por webhook, e adapter Hyperswitch open source
(contrato HTTP, assinatura `X-Webhook-Signature-512`, normalização de eventos,
opções do registry e fluxo e2e checkout → webhook → reembolso), webhooks com DNS pin/Host/SNI e
proteção contra rebinding, idempotência atômica de checkout (resposta gravada
no mesmo commit, normalização da chave, reclaim de claim stale vs 409 de claim
em andamento), lease/poison-pill do outbox e retry concorrente de dead-letter
com lock + auditoria atômica, purges em lote de retenção (`payment_events`,
`audit_logs`, `api_keys` expiradas/revogadas), validação de settings de banco e
`build_connect_args` para PgBouncer.

## Testes de carga

Os cenários de carga usam **k6** (Apache-2.0) e exercitam login/Argon2,
checkout concorrente com estoque/cupom, corrida por 1 unidade e webhooks
duplicados. Seede os usuários dedicados e rode com Docker (não exige k6 local):

```bash
# banco local do compose; no cluster local use port-forward para o Postgres
.venv/bin/python scripts/seed_load.py --users 30

make load-login
make load-checkout-hot
make load-checkout-race
WEBHOOK_SECRET="<secret>" make load-webhooks
make load-smoke     # smoke com thresholds de SLO (não exige seed)
```

Detalhes de parâmetros, isolamento de rate limit, thresholds, resultados
locais e troubleshooting em [docs/LOAD_TESTING.md](docs/LOAD_TESTING.md).

## Endpoints principais

| Método | Rota | Descrição |
|---|---|---|
| POST | `/api/v1/auth/register` | Cadastro (envia verificação) |
| POST | `/api/v1/auth/login` | Login (exige e-mail verificado; `otp` se MFA ativo) |
| POST | `/api/v1/auth/mfa/setup` · `/mfa/enable` · `/mfa/disable` | Configura MFA TOTP |
| POST | `/api/v1/auth/verify-email` | Verifica e-mail |
| POST | `/api/v1/auth/resend-verification` | Reenvia verificação (resposta neutra) |
| POST | `/api/v1/auth/refresh` | Rotação do refresh token |
| POST | `/api/v1/auth/logout` | Revoga família + access token |
| POST | `/api/v1/auth/forgot-password` | Solicita reset (resposta neutra) |
| POST | `/api/v1/auth/reset-password` | Redefine senha |
| GET | `/api/v1/users/me` | Perfil autenticado |
| DELETE | `/api/v1/users/me` | Anonimiza/exclui conta (senha obrigatória) |
| GET · POST | `/api/v1/users/me/api-keys` | Lista/cria API keys B2B (segredo exibido só na criação) |
| POST | `/api/v1/users/me/api-keys/{id}/rotate` | Rotaciona a chave (revoga a anterior) |
| DELETE | `/api/v1/users/me/api-keys/{id}` | Revoga a chave imediatamente |
| GET · POST | `/api/v1/users/me/webhook-endpoints` | Lista/cria endpoints de webhooks de saída |
| PATCH · DELETE | `/api/v1/users/me/webhook-endpoints/{id}` | Atualiza/remove endpoint |
| POST | `/api/v1/users/me/webhook-endpoints/{id}/rotate-secret` | Rotaciona o segredo HMAC (exibido uma vez) |
| GET | `/api/v1/products` | Catálogo com busca/paginação |
| GET | `/api/v1/cart` | Carrinho atual |
| POST | `/api/v1/cart/items` | Adiciona item |
| POST | `/api/v1/orders` | Checkout (aceita `Idempotency-Key`) |
| GET | `/api/v1/payments/providers` | Provedores e capacidades (Pix/refund) |
| POST | `/api/v1/webhooks/payments/{provider}` | Webhook assinado |
| GET | `/api/v1/admin/orders` | Listagem administrativa |
| POST | `/api/v1/admin/orders/{id}/refund` | Reembolso total/parcial (chama o provedor) |
| GET | `/api/v1/admin/orders/{id}/refunds` | Lista reembolsos do pedido |
| GET | `/api/v1/admin/audit-logs` | Trilha de auditoria administrativa |
| GET | `/api/v1/admin/outbox/dead-letters` | Lista mensagens em dead-letter |
| POST | `/api/v1/admin/outbox/dead-letters/{id}/retry` | Reprocessa dead-letter |
| GET | `/health/live` · `/health/ready` | Probes |

Contrato completo e determinístico em [`docs/openapi.json`](docs/openapi.json)
(`make openapi`). [`docs/API_GOVERNANCE.md`](docs/API_GOVERNANCE.md) define
versionamento, depreciação e o gate de mudanças quebradas (`oasdiff`). Rotas
marcadas com `@deprecated_route` + `deprecated=True` recebem automaticamente
`Deprecation` (RFC 9745), `Sunset` (RFC 8594) e `Link` (RFC 8288) em todas as
respostas, inclusive erros. Catálogo de erros em
[`docs/ERRORS.md`](docs/ERRORS.md).

Erros seguem **RFC 9457** (`application/problem+json`) com `code`, `request_id`
e, em validação, a lista `errors`.

### API keys B2B

Crie a chave com a sessão JWT (a chave crua é retornada **uma única vez**) e
use `X-API-Key` nos endpoints de carrinho, endereços, pedidos e descoberta de
pagamentos:

```bash
curl -X POST http://localhost:8000/api/v1/users/me/api-keys \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"ERP","scopes":["orders:read","cart:write"]}'

curl http://localhost:8000/api/v1/orders -H "X-API-Key: $API_KEY"
```

Escopos: `orders:read|write`, `cart:read|write`, `addresses:read|write` e
`payments:read`. A chave tem expiração padrão de 90 dias (máx. 365), pode ser
rotacionada/revogada, é auditada e limitada a 120 req/60s por hash. Endpoints
de perfil, gestão de chaves, auth e admin continuam exclusivos de JWT. Detalhes
em [`docs/API_GOVERNANCE.md`](docs/API_GOVERNANCE.md#api-keys-b2b).

### Webhooks de saída

Cadastre endpoints (JWT-only) em `/api/v1/users/me/webhook-endpoints` com URL
HTTP/HTTPS, lista de eventos e segredo HMAC exibido apenas na criação/rotação.
Eventos de pedido/pagamento (`order.created|paid|cancelled|shipped|delivered|refunded`,
`payment.succeeded|failed|refunded`) são gravados no outbox na **mesma transação** da
mudança de estado e entregues pelo worker com assinatura:

```text
X-Webhook-Id: <event_id>
X-Webhook-Event: order.paid
X-Webhook-Timestamp: <unix seconds>
X-Webhook-Signature: sha256=HMAC_SHA256(secret, "<timestamp>.<raw body>")
```

Respostas `2xx` confirmam a entrega; erros de rede, timeout (10s) ou não-`2xx`
geram retry com backoff `min(2^attempts, 300)` até `WEBHOOK_MAX_ATTEMPTS` e
depois dead-letter, com replay por
`POST /api/v1/admin/outbox/dead-letters/{id}/retry` (auditado). URLs com
localhost/IPs privados são rejeitadas por padrão (SSRF;
`WEBHOOK_ALLOW_PRIVATE_NETWORKS=true` apenas em teste/local) e HTTPS é
obrigatório em produção. O segredo nunca aparece em listagens, logs ou
auditoria; exclusão de conta remove os endpoints. Detalhes em
[`docs/API_GOVERNANCE.md`](docs/API_GOVERNANCE.md#webhooks-de-saída).

### Pagamentos e reembolsos

Configure o provedor em `PAYMENT_PROVIDER` (`fake` ou `hyperswitch`). Para o
Hyperswitch (Apache-2.0, self-hostable), defina `PAYMENT_WEBHOOK_SECRET` igual
ao `payment_response_hash_key` e `PAYMENT_PROVIDER_OPTIONS` (JSON no Secret)
com `api_key` e `api_base` HTTPS. O backend expõe as capacidades em
`GET /api/v1/payments/providers` e aceita webhooks assinados em
`POST /api/v1/webhooks/payments/{provider}`.

Pedidos pagos/enviados/entregues podem ser reembolsados pelo admin (total ou
parcial):

```bash
curl -X POST http://localhost:8000/api/v1/admin/orders/<order_id>/refund \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"amount":"30.00","reason":"item danificado"}'
```

O corpo é opcional (sem `amount` reembolsa o saldo restante) e aceita o header
`Idempotency-Key` para replay idempotente. Pedido `paid` continua `paid` com
`refunded_amount` acumulado até que o total seja reembolsado, quando vira
`refunded` (terminal); `PATCH .../status` para `refunded` é bloqueado com `409
REFUND_ENDPOINT_REQUIRED` e pedido `paid` não pode ser cancelado sem estorno.
Reembolsos `pending` reservam saldo; falha/timeout do gateway fica registrado
como `failed` sem alterar `refunded_amount`. Eventos `payment.refunded` e
`order.refunded` são entregues no outbox e a métrica
`commerce_payment_refunds_total{provider,result}` acompanha as tentativas.
Webhooks só são aceitos para o provider configurado, validam valor/moeda e
eventos órfãos retornam `503` para reentrega. Em staging/produção o startup
aplica guardrails fail-closed (secrets fortes, CORS HTTPS sem wildcard,
`EMAIL_DELIVERY=outbox`, `RATE_LIMIT_ENABLED=true`, `ADMIN_MFA_REQUIRED=true`
e `PAYMENT_PROVIDER!=fake` em produção). Detalhes do contrato, adapter Hyperswitch
e reconciliação de webhooks em [`docs/PAYMENTS.md`](docs/PAYMENTS.md).

## Decisões relevantes

- **Repository + Unit of Work**: rotas não conhecem SQL; serviços controlam a
  transação; o UoW faz rollback automático em exceções.
- **Estoque sem overselling**: linhas de produto são travadas com
  `SELECT ... FOR UPDATE` em ordem determinística antes do checkout.
- **Refresh rotation com reuse detection**: reutilizar um token revogado revoga
  toda a família. Access tokens revogados vão para denylist no Redis até expirar.
- **Idempotência**: `Idempotency-Key` no checkout (normalizada com `strip()`)
  é reivindicada com `INSERT ... ON CONFLICT DO NOTHING`, grava a resposta
  `201` na mesma transação do pedido e devolve o replay; claims em andamento
  frescas retornam `409 IDEMPOTENCY_REQUEST_IN_PROGRESS` e claims abandonadas
  além de `IDEMPOTENCY_IN_PROGRESS_TIMEOUT_SECONDS` (120 s) são recuperadas por
  `DELETE` condicional. Webhooks têm unicidade por `(provider, event_id)`.
- **Pagamentos plugáveis**: contrato tipado com eventos canônicos, capacidades
  e registro por plugin (`app/payments/registry.py`). O provider `fake` assina
  webhooks com HMAC-SHA256 e serve de referência; o adapter `hyperswitch` usa a
  API HTTP diretamente (`httpx`, sem SDK) para pagamentos, refunds e validação
  `X-Webhook-Signature-512`. Reembolsos totais/parciais passam pelo endpoint admin,
  são idempotentes, auditados e geram eventos/payloads consistentes.
- **Rate limit e falha controlada**: throttle geral/webhooks e denylist falham
  abertos; login/cadastro/recuperação/MFA/checkout/API keys/lockout por conta
  falham fechados (`503 RATE_LIMIT_UNAVAILABLE`) se o Redis cair. Contadores
  são atômicos no Redis, o checkout é limitado por usuário/API key, cada chave
  B2B tem limite próprio pelo hash e o login bloqueia a conta após falhas
  repetidas (`429 RATE_LIMITED`); o Postgres permanece dependência dura.
- **Limites e cabeçalhos de borda**: middlewares ASGI puros aplicam
  `X-Request-ID`, headers de segurança/CSP/HSTS e corpo máximo
  (`MAX_REQUEST_BODY_BYTES`, `413 REQUEST_BODY_TOO_LARGE`, inclusive em
  streaming). Logs e e-mails de console passam por redação de segredos/tokens.
- **API keys B2B**: hash SHA-256 persistido, segredo exibido uma vez, escopos
  por endpoint, expiração obrigatória, rotação/revogação auditadas e aceitação
  de `X-API-Key` apenas em endpoints selecionados; gestão e admin exigem JWT.
- **Webhooks de saída assinados**: eventos de pedido/pagamento enfileirados no
  outbox na transação de origem, entrega HTTP com HMAC-SHA256 sobre
  `timestamp.corpo`, timeout, retry/backoff, dead-letter e replay admin; URLs
  privadas bloqueadas por padrão (SSRF) com resolução DNS + pin de IP
  preservando `Host`/SNI (proteção contra rebinding, revalidada a cada entrega)
  e segredo exibido só na criação/rotação.
- **Rotação de chaves JWT**: `JWT_KEYS`/`JWT_ACTIVE_KID` assinam com `kid` e
  aceitam chaves antigas durante a janela de rotação; tokens sem `kid` são
  rejeitados e `session_version` revoga access tokens em troca/reset de senha.
- **MFA/captcha/auditoria**: TOTP sem dependências extras e de uso único
  (anti-replay), setup/reenroll exigem senha (e código atual no reenroll);
  admins podem exigir MFA (`ADMIN_MFA_REQUIRED`); mutações administrativas, DLQ
  e exclusão de conta vão para `audit_logs`.
- **Efeitos assíncronos confiáveis**: e-mails são gravados no outbox na mesma
  transação do cadastro/reset e entregues por um worker com retry exponencial,
  dead-letter administrável e `FOR UPDATE SKIP LOCKED` (várias réplicas sem
  duplicidade). Falhas de SMTP abrem circuit breaker após N erros.

## Assincronia e retenção

Com `EMAIL_DELIVERY=outbox` (padrão no Kubernetes), a API apenas grava o
payload em `outbox_messages`; o `commerce-worker` entrega com até 5 tentativas
(backoff `2^n`, teto de 5 min) e marca `failed` ao esgotar. Webhooks de saída
usam o mesmo worker/outbox (tópico `webhook.delivery`), com timeout
`WEBHOOK_TIMEOUT_SECONDS` e orçamento `WEBHOOK_MAX_ATTEMPTS`. Mensagens presas
em `processing` (worker morto) voltam para `pending` quando o lease em
`available_at` vence; se já esgotaram `max_attempts`, viram dead-letter
(`failed`, `processed_at`, `last_error`) em vez de reciclar indefinidamente. O
retry administrativo de dead-letter trava a linha (`FOR UPDATE`) e grava a
auditoria no mesmo commit.

```bash
# local: worker e limpeza
make worker
make cleanup
```

A limpeza diária (`python -m app.cli cleanup`) remove em lotes
(`CLEANUP_BATCH_SIZE`, padrão 1000) tokens expirados, idempotency keys antigas,
outbox já entregue/morto, `payment_events` antigos, `audit_logs` vencidos e API
keys expiradas/revogadas, além de abandonar/esvaziar carrinhos parados,
conforme `CLEANUP_*_DAYS` (todos positivos). No overlay de produção a API atrás
do PgBouncer usa `DB_PREPARED_STATEMENT_CACHE_SIZE=0` (caches do SQLAlchemy e
asyncpg desligados para transaction pooling) e aceita timeouts de sessão
opcionais (`DB_STATEMENT_TIMEOUT_MS`, `DB_LOCK_TIMEOUT_MS`,
`DB_IDLE_IN_TRANSACTION_TIMEOUT_MS`).

## Kubernetes, cluster local completo, backup e GitOps

O cluster local em **Docker Desktop Kubernetes** sobe a plataforma completa
com todos os componentes em workloads separados: `ingress-nginx` (NodePort
`30080`/`30443`, TLS self-signed para `api.localhost`), `metrics-server`,
`prometheus`, `blackbox-exporter`, `alertmanager`, `grafana`,
`kube-state-metrics`, `otel-collector`, `tempo`, `loki` (ruler), `promtail` e
`mailpit`, além da aplicação em `commerce` com 2 réplicas de API, worker,
Postgres StatefulSet + PVC + pgBackRest, Redis, HPA `2–4`, PDB, NetworkPolicies
e Ingress. Os manifests da plataforma ficam em `deploy/k8s/platform/` e o
overlay da aplicação em `deploy/k8s/overlays/local/`.

```bash
make cluster-up        # bootstrap idempotente: build + plataforma + app + segredos/TLS
make cluster-status    # nodes, pods, services, HPA, PDB, NetworkPolicies e PVCs
make cluster-forward   # ingress 8080/8443, Grafana 3000, Prometheus 9090,
                       # Alertmanager 9093, Mailpit 8025, Tempo 3200, Loki 3100

make k8s-deploy        # build da API + apply do overlay commerce
make k8s-validate      # kustomize v5.8.3 + kubeconform v0.8.0 (offline, inclui platform)
make k8s-config-check  # ConfigMaps renderizados validados contra os guardrails do Settings
make backup-info       # stanza, backups e WAL arquivado
make backup-full       # backup completo sob demanda
make restore-drill     # restaura em PVC/pod temporário, valida e limpa
```

Fluxos validados no cluster local: HTTPS `api.localhost` via Ingress com
`/metrics` bloqueado (403), Prometheus scrapeando API/worker/KSM com regras
carregadas, traces da API no Tempo via OTel Collector, logs JSON no Loki via
Promtail, e-mails do worker e alertas do Alertmanager capturados no Mailpit,
e Grafana consultando Prometheus/Tempo/Loki. Detalhes e endpoints em
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) e [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md).

Em produção auto-gerenciada, o overlay `deploy/k8s/backup/overlays/production`
troca o repositório POSIX por S3-compatível (AWS S3, Ceph, SeaweedFS) com
cifra `aes-256-cbc`, retenção de 4 full + 14 diff e WAL limitado por geração.
Alertas de backup (`CommerceBackupJobFailed`, `CommerceBackupFullStale`,
`CommerceBackupDiffStale`), de pods/worker (`CommerceApiPodNotReady`,
`CommerceWorkerDown`) e todos os demais têm runbooks em
[docs/RUNBOOKS.md](docs/RUNBOOKS.md); `make k8s-config-check` garante que os
overlays renderizados iniciariam dentro dos guardrails. Para entrega contínua,
`deploy/gitops/` contém `AppProject` e `Application` do **Argo CD**
(Apache-2.0) com hooks de migração (`PreSync`) e do stanza (`PostSync`).

## Documentação

- [Arquitetura](docs/ARCHITECTURE.md) e [ADRs](docs/adr/README.md)
- [Plano de implantação](docs/DEPLOYMENT.md) (inclui deploy local em Kubernetes)
- [Entrega, promoção e rollback](docs/DELIVERY.md)
- [Gestão de mudanças e releases](docs/CHANGE_MANAGEMENT.md)
- [Backup e recuperação](docs/BACKUP.md)
- [GitOps com Argo CD](docs/GITOPS.md)
- [Segurança (design)](docs/SECURITY.md) e [política de divulgação](SECURITY.md)
- [Observabilidade](docs/OBSERVABILITY.md) e [SLOs](docs/SLO.md)
- [Runbooks de alertas](docs/RUNBOOKS.md)
- [Resposta a incidentes](docs/INCIDENT_RESPONSE.md)
- [Governança da API](docs/API_GOVERNANCE.md) e [catálogo de erros](docs/ERRORS.md)
- [Pagamentos](docs/PAYMENTS.md)
- [Testes de carga](docs/LOAD_TESTING.md)
- [Changelog](CHANGELOG.md)

## Contribuindo

Veja [`CONTRIBUTING.md`](CONTRIBUTING.md) para setup local, `make pre-commit`,
`make ci`, padrões de código, migrações e o fluxo de PR. Participantes devem
seguir o [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md); vulnerabilidades são
reportadas de forma privada conforme a [`SECURITY.md`](SECURITY.md).

## Licença

Licenciado sob a [Apache License 2.0](LICENSE).
