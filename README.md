# Commerce API

API REST de e-commerce em **FastAPI**, assíncrona, preparada para produção em
Kubernetes. Autenticação completa (Argon2id, JWT access + refresh com rotação e
detecção de reuso), catálogo, estoque, carrinho, cupons, pedidos, pagamentos
plugáveis e webhooks idempotentes.

## Stack

| Camada | Tecnologia |
|---|---|
| HTTP | FastAPI + Uvicorn |
| Dados | PostgreSQL 16 + SQLAlchemy 2 (async) + asyncpg |
| Migrações | Alembic |
| Cache/rate limit | Redis 7 |
| Auth | Argon2id, JWT HS256, refresh tokens opacos com hash SHA-256 |
| Observabilidade | structlog (JSON + trace_id), Prometheus (HTTP/negócio/pool), OpenTelemetry (OTLP), Sentry |
| Stack local completa | ingress-nginx, metrics-server, Prometheus, Alertmanager, Grafana, kube-state-metrics, OTel Collector, Tempo, Loki, Promtail, Mailpit |
| Assincronia | Outbox transacional + worker com retry/backoff + CronJob de retenção |
| Testes | pytest + pytest-asyncio + httpx + fakeredis |
| Carga | k6 (Apache-2.0) via binário local ou imagem oficial Docker |
| Deploy | Docker multi-stage, Kubernetes (Kustomize + plataforma local), GitHub Actions |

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
  payments/     interface de provedor + implementação fake assinada
  cli.py        bootstrap de administradores e rotina de limpeza
  worker.py     consumidor do outbox (e-mail com retry/backoff)
migrations/     migrações Alembic
tests/          testes de integração e unitários
deploy/k8s/     manifests base + overlays (API, worker, Postgres local)
deploy/k8s/platform/ plataforma local completa (ingress-nginx, metrics-server,
                    observability, Mailpit) em workloads separados
deploy/k8s/backup/ pgBackRest (config, CronJobs, overlay POSIX local e S3)
deploy/gitops/  AppProject + Application do Argo CD
deploy/observability/ regras de alerta Prometheus + dashboard Grafana
deploy/postgres/ imagem local postgres:16 + pgBackRest
scripts/        bootstrap do cluster local, seed de carga e drill de restore
load/           cenários k6 e wrapper Docker (lib, login, checkout, webhooks)
docs/           arquitetura, segurança, observabilidade, backup, GitOps, carga e implantação
```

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
  aplica gate de cobertura (70%) e assina a imagem com cosign em `main`/tags.
- Dependabot atualiza `uv.lock`, imagens e GitHub Actions semanalmente.

## Testes

Os testes exigem PostgreSQL. O banco padrão é
`commerce_test` em `localhost:5432` (criado pelo `docker/postgres/init.sql`).

```bash
# com o compose no ar:
make test        # ou: uv run pytest -q
make cov         # cobertura com gate de 70%
```

Cobertura atual (139 testes, ~97% de cobertura de branches): fluxo de
cadastro/verificação/reenvio/login, rotação e reuso de refresh, logout com
denylist, reset de senha, perfil, RBAC, CRUD de catálogo/cupons, endereços,
carrinho, checkout com cupom, baixa/restauração de estoque, webhook assinado,
idempotência de checkout, testes de concorrência (overselling, `max_uses`,
webhooks duplicados, corrida cancelamento x pagamento, criação de carrinho e
rotação de refresh), health check degradado (Postgres/Redis), validação de
configuração de produção, headers de segurança/HSTS e docs ocultos em produção,
entrega de e-mail (console, SMTP com starttls/login e links), bootstrap de
observabilidade (OTLP, Sentry, tracing e shutdown), CLI administrativa, worker
do outbox e payloads inválidos no outbox.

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
```

Detalhes de parâmetros, isolamento de rate limit, thresholds, resultados
locais e troubleshooting em [docs/LOAD_TESTING.md](docs/LOAD_TESTING.md).

## Endpoints principais

| Método | Rota | Descrição |
|---|---|---|
| POST | `/api/v1/auth/register` | Cadastro (envia verificação) |
| POST | `/api/v1/auth/login` | Login (exige e-mail verificado) |
| POST | `/api/v1/auth/verify-email` | Verifica e-mail |
| POST | `/api/v1/auth/resend-verification` | Reenvia verificação (resposta neutra) |
| POST | `/api/v1/auth/refresh` | Rotação do refresh token |
| POST | `/api/v1/auth/logout` | Revoga família + access token |
| POST | `/api/v1/auth/forgot-password` | Solicita reset (resposta neutra) |
| POST | `/api/v1/auth/reset-password` | Redefine senha |
| GET | `/api/v1/users/me` | Perfil autenticado |
| GET | `/api/v1/products` | Catálogo com busca/paginação |
| GET | `/api/v1/cart` | Carrinho atual |
| POST | `/api/v1/cart/items` | Adiciona item |
| POST | `/api/v1/orders` | Checkout (aceita `Idempotency-Key`) |
| GET | `/api/v1/payments/providers` | Provedores e capacidades (Pix/refund) |
| POST | `/api/v1/webhooks/payments/{provider}` | Webhook assinado |
| GET | `/api/v1/admin/orders` | Listagem administrativa |
| GET | `/health/live` · `/health/ready` | Probes |

Erros seguem **RFC 9457** (`application/problem+json`) com `code`, `request_id`
e, em validação, a lista `errors`.

## Decisões relevantes

- **Repository + Unit of Work**: rotas não conhecem SQL; serviços controlam a
  transação; o UoW faz rollback automático em exceções.
- **Estoque sem overselling**: linhas de produto são travadas com
  `SELECT ... FOR UPDATE` em ordem determinística antes do checkout.
- **Refresh rotation com reuse detection**: reutilizar um token revogado revoga
  toda a família. Access tokens revogados vão para denylist no Redis até expirar.
- **Idempotência**: `Idempotency-Key` no checkout grava a resposta e impede
  pedidos duplicados; webhooks têm unicidade por `(provider, event_id)`.
- **Pagamentos plugáveis**: contrato tipado com eventos canônicos, capacidades
  e registro por plugin (`app/payments/registry.py`). O provider `fake` assina
  webhooks com HMAC-SHA256 e serve de referência; um gateway real entra sem
  alterar o serviço de pedidos.
- **Falha aberta controlada**: indisponibilidade do Redis degrada rate limit e
  denylist, mas não derruba a API; o Postgres é dependência dura.
- **Efeitos assíncronos confiáveis**: e-mails são gravados no outbox na mesma
  transação do cadastro/reset e entregues por um worker com retry exponencial,
  dead-letter e `FOR UPDATE SKIP LOCKED` (várias réplicas sem duplicidade).

## Assincronia e retenção

Com `EMAIL_DELIVERY=outbox` (padrão no Kubernetes), a API apenas grava o
payload em `outbox_messages`; o `commerce-worker` entrega com até 5 tentativas
(backoff `2^n`, teto de 5 min) e marca `failed` ao esgotar. Mensagens presas em
`processing` (worker morto) voltam para `pending` após o visibility timeout.

```bash
# local: worker e limpeza
make worker
make cleanup
```

A limpeza diária (`python -m app.cli cleanup`) remove tokens expirados,
idempotency keys antigas, outbox já entregue/morto e abandona/esvazia carrinhos
parados, conforme `CLEANUP_*_DAYS`.

## Kubernetes, cluster local completo, backup e GitOps

O cluster local em **Docker Desktop Kubernetes** sobe a plataforma completa
com todos os componentes em workloads separados: `ingress-nginx` (NodePort
`30080`/`30443`, TLS self-signed para `api.localhost`), `metrics-server`,
`prometheus`, `alertmanager`, `grafana`, `kube-state-metrics`,
`otel-collector`, `tempo`, `loki`, `promtail` e `mailpit`, além da aplicação
em `commerce` com 2 réplicas de API, worker, Postgres StatefulSet + PVC +
pgBackRest, Redis, HPA `2–4`, PDB, NetworkPolicies e Ingress. Os manifests da
plataforma ficam em `deploy/k8s/platform/` e o overlay da aplicação em
`deploy/k8s/overlays/local/`.

```bash
make cluster-up        # bootstrap idempotente: build + plataforma + app + segredos/TLS
make cluster-status    # nodes, pods, services, HPA, PDB, NetworkPolicies e PVCs
make cluster-forward   # ingress 8080/8443, Grafana 3000, Prometheus 9090,
                       # Alertmanager 9093, Mailpit 8025, Tempo 3200, Loki 3100

make k8s-deploy        # build da API + apply do overlay commerce
make k8s-validate      # kustomize v5.8.3 + kubeconform v0.8.0 (offline, inclui platform)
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
cifra AES-256. Para entrega contínua, `deploy/gitops/` contém `AppProject` e
`Application` do **Argo CD** (Apache-2.0) com hooks de migração (`PreSync`) e
do stanza (`PostSync`).

## Documentação

- [Arquitetura](docs/ARCHITECTURE.md)
- [Plano de implantação](docs/DEPLOYMENT.md) (inclui deploy local em Kubernetes)
- [Backup e recuperação](docs/BACKUP.md)
- [GitOps com Argo CD](docs/GITOPS.md)
- [Segurança](docs/SECURITY.md)
- [Observabilidade](docs/OBSERVABILITY.md)
- [Pagamentos](docs/PAYMENTS.md)
- [Testes de carga](docs/LOAD_TESTING.md)

## Licença

Proprietário — ajuste conforme o uso do projeto.
