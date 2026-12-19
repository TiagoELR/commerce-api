# Arquitetura

## Visão geral

```
Cliente → Ingress (ingress-nginx) → FastAPI (N pods)
                                      ├── PostgreSQL (fonte da verdade)
                                      ├── Redis (rate limit + denylist de access tokens)
                                      ├── Provedor de pagamento (webhooks assinados)
                                      └── SMTP (Mailpit no cluster local)
Worker → PostgreSQL (outbox) → SMTP / webhooks HTTPS assinados
Observabilidade: Prometheus (scrape API/worker/KSM)
                 OTel Collector ← OTLP API → Tempo
                 Promtail → Loki
                 Grafana (Prometheus + Tempo + Loki)
                 Alertmanager → SMTP
```

A aplicação é **stateless**: sessões vivem em tokens; o refresh token é
persistido no Postgres. Isso permite escala horizontal e rolling updates sem
sticky sessions. Middlewares ASGI cuidam de request ID/logs, headers de
segurança, CORS e dos headers de depreciação (`Deprecation`/`Sunset`/`Link`)
injetados a partir de metadados da rota.

## Camadas

| Camada | Responsabilidade | Não pode |
|---|---|---|
| `api/` | HTTP, validação de entrada, status codes, auth/RBAC | conter SQL ou regra de negócio |
| `services/` | casos de uso, transações, compensações | conhecer FastAPI |
| `repositories/` | consultas SQLAlchemy | decidir regra de negócio |
| `models/` | mapeamento e constraints | importar serviços |
| `schemas/` | contratos Pydantic | acessar banco |

O `UnitOfWork` agrupa repositórios e expõe `commit/rollback`. Os serviços
commitam explicitamente ao final de cada caso de uso; a dependência de request
faz rollback em exceções e commit de segurança (no-op quando já commitado).

## Fluxo de autenticação

1. `register`: cria usuário com Argon2id, gera token de verificação opaco
   (32 bytes aleatórios), persiste apenas o SHA-256 e envia o link.
2. `login`: valida senha (com hash dummy para equalizar tempo quando o e-mail não
   existe), exige e-mail verificado, emite access JWT (15 min) e refresh opaco
   (30 dias) ligado a uma `family_id`.
3. `refresh`: busca o hash com `FOR UPDATE`; se o token já foi revogado, revoga a
   família inteira (reuse detection) e responde 401. Caso contrário, revoga o
   token atual e emite um novo na mesma família (rotação).
4. `logout`: revoga a família e coloca o `jti` do access token em denylist no
   Redis até o `exp`.
5. `reset/change password`: revoga todos os refresh tokens do usuário.

Claims: `sub`, `role`, `jti`, `type`, `iat`, `exp`, `iss`, `aud`; validação de
algoritmo, emissor, audiência e tipo. Tokens são assinados com `kid` a partir de
`JWT_KEYS`/`JWT_ACTIVE_KID`, permitindo rotação sem downtime. O access token
carrega o papel para autorização, mas o usuário é sempre recarregado do banco
(desativação imediata). MFA TOTP é exigido no login quando habilitado; admins
podem ser obrigados a ter MFA (`ADMIN_MFA_REQUIRED`). Captcha opcional protege
cadastro/login, e a exclusão de conta anonimiza o usuário preservando pedidos.

### API keys B2B

Usuários autenticados por JWT gerenciam chaves em `/users/me/api-keys`
(criação, listagem, rotação e revogação). A chave crua
(`cmk_<live|test>_<prefixo>_<segredo>`) é exibida uma única vez; o banco guarda
apenas SHA-256, prefixo público, escopos, expiração e datas de uso/revogação.
Endpoints selecionados de carrinho, endereços, pedidos e descoberta de
pagamentos aceitam `X-API-Key` (ou Bearer) via `get_auth_context` +
`require_scope`; cada requisição valida hash, revogação, expiração, usuário
ativo e escopo, atualiza `last_used_at` (no máximo 1/min) e aplica rate limit
por hash da chave. Endpoints de gestão de chaves, perfil, autenticação e admin
permanecem exclusivos de JWT; detalhes em
[`API_GOVERNANCE.md`](API_GOVERNANCE.md#api-keys-b2b).

## Fluxo de checkout

```
carrinho → trava carrinho (FOR UPDATE)
         → trava produtos em ordem de UUID (FOR UPDATE, sem deadlock)
         → valida estoque e cupom (cupom também travado)
         → cria pedido + itens (snapshot de preço/SKU)
         → baixa estoque + stock_movements
         → consome cupom + redemption
         → fecha carrinho
         → cria intenção de pagamento
         → commit
```

O pagamento é confirmado por webhook:

- o provedor valida a assinatura antes de qualquer efeito e normaliza o evento
  para `PaymentEventType` (`SUCCEEDED`, `FAILED`, `REFUNDED`, `IGNORED`);
- provedores são plugins registrados (`ProviderSpec`) e expõem capacidades
  (Pix, refund) via `GET /api/v1/payments/providers`;
- unicidade `(provider, event_id)` garante idempotência mesmo com reentrega;
- evento `SUCCEEDED` → `paid`; `FAILED` → `cancelled` + reposição de estoque;
- `REFUNDED` (webhook do gateway ou confirmação de reembolso `pending`)
  acumula `refunded_amount` de forma idempotente e leva o pedido a `refunded`
  ao atingir o total, sem tocar estoque;
- reembolsos administrativos (`POST /api/v1/admin/orders/{id}/refund`) chamam
  o provider com timeout/idempotência, criam `refunds`, auditam
  `order.refunded` e enfileiram `payment.refunded` e, no total,
  `order.refunded`;
- cancelamento por cliente/admin também repõe estoque com trilha de auditoria.

## Modelo de dados (resumo)

- `users` (com `mfa_enabled`/`mfa_secret`), `addresses`, `api_keys` (hash
  SHA-256, prefixo, escopos, expiração/revogação/último uso),
  `refresh_tokens`, `email_verification_tokens`, `password_reset_tokens`
- `categories`, `products`, `stock_movements`
- `carts`, `cart_items` (um carrinho ativo por usuário via índice parcial)
- `orders` (inclui `refunded_amount`/`refunded_at`), `order_items`,
  `payment_events`, `refunds` (valor, moeda, status, motivo, referência do
  provedor e ator, com unicidade `(provider, reference)`)
- `coupons`, `coupon_redemptions`
- `idempotency_keys`
- `outbox_messages` (fila transacional de efeitos assíncronos)
- `webhook_endpoints` (URL, eventos inscritos, segredo HMAC, ativo por usuário)
- `audit_logs` (trilha administrativa: ator, ação, recurso, IP, detalhes)

Valores monetários usam `NUMERIC(12,2)` e são serializados como string decimal
para evitar erros de ponto flutuante.

## Entrega assíncrona (outbox)

E-mails de verificação/reset e **webhooks de saída assinados** usam o **padrão
outbox**: o registro em `outbox_messages` é gravado na mesma transação que o
token ou a mudança de pedido/pagamento, então um commit bem-sucedido nunca
perde o efeito e um rollback nunca envia e-mail/webhook órfão. Webhooks são
entregues pelo mesmo worker (`webhook.delivery`) com HMAC-SHA256 sobre
`<timestamp>.<corpo>`, headers `X-Webhook-*`, timeout e proteção SSRF (URLs
privadas/localhost bloqueadas por padrão; HTTPS obrigatório em produção).

```
API: token + outbox(pending) → commit
worker: claim (FOR UPDATE SKIP LOCKED) → entrega → sent
                                    └→ falha → retry com backoff → failed
```

- `status`: `pending`, `processing`, `sent`, `failed` (dead-letter).
- `attempts`/`max_attempts` controlam o orçamento de retry; o backoff é
  `min(2^attempts, 300)` segundos.
- `available_at` funciona como visibilidade: mensagens em `processing` cujo
  prazo venceu são devolvidas a `pending` (worker morto no meio da entrega).
- Múltiplos workers podem rodar: o claim usa `SKIP LOCKED` e cada linha é
  entregue por no máximo um worker por vez. A entrega é **at-least-once**;
  consumidores devem ser idempotentes.
- Com `EMAIL_DELIVERY=sync` (local/testes) o envio ocorre na requisição e o
  outbox não é usado.
- Mensagens em `failed` podem ser listadas e reprocessadas via endpoints admin
  (`/admin/outbox/dead-letters`), com auditoria; o SMTP usa circuit breaker e
  timeout configurável.

## Concorrência e consistência

- **Overselling**: impossível dentro de uma única instância do Postgres, pois a
  checagem e a baixa ocorrem sob lock de linha na mesma transação. A consulta
  bloqueada usa `populate_existing=True` para descartar valores obsoletos que já
  estejam no identity map da sessão (ex.: produto carregado via carrinho).
- **Cupom**: lock na linha do cupom serializa o consumo e respeita `max_uses`.
- **Idempotência**: a chave é reivindicada antes do processamento com
  `INSERT ... ON CONFLICT DO NOTHING`; requisições concorrentes recebem 409
  (`IDEMPOTENCY_REQUEST_IN_PROGRESS`) e nunca criam dois pedidos.
- **Webhooks**: `ON CONFLICT DO NOTHING` por `(provider, event_id)` deduplica
  entregas concorrentes sem 500; a linha do pedido é bloqueada antes de mudar o
  status, então cancelamento e pagamento não restauram estoque duas vezes.
- **Carrinho**: índice único parcial `(user_id) WHERE status='active'` impede
  dois carrinhos ativos; a criação concorrente usa savepoint para não abortar a
  transação do chamador.

## Observabilidade

- Logs JSON em `staging`/`production` com `request_id` propagado (header
  `X-Request-ID`), `trace_id` e `span_id`; `local`/`test` usam console.
- `/metrics` Prometheus (latência, throughput, status) — bloqueado no ingress.
- `/health/live` (processo) e `/health/ready` (Postgres obrigatório; Redis
  reportado como degradado sem derrubar o pod).
- Traces OpenTelemetry (FastAPI, SQLAlchemy, Redis, httpx) exportados via OTLP
  para o OTel Collector e Tempo; e-mails do outbox e alertas operacionais
  chegam ao SMTP (Mailpit no ambiente local).
- Erros padronizados com `code` estável para dashboards e alertas.
- No cluster local completo (`deploy/k8s/platform`), cada componente roda em
  workload separado nos namespaces `ingress-nginx`, `kube-system`,
  `observability` e `mail`; a aplicação em `commerce` usa 2 réplicas de API,
  HPA `2–4`, PDB, Ingress TLS self-signed, NetworkPolicies e Postgres com PVC +
  pgBackRest. O overlay local mantém `ENVIRONMENT=staging` (Swagger habilitado
  e logs JSON) e `OTEL_TRACES_SAMPLE_RATIO=1.0`. Detalhes em
  [DEPLOYMENT.md](DEPLOYMENT.md) e [OBSERVABILITY.md](OBSERVABILITY.md).

## Escala e resiliência

- App sem estado; HPA por CPU/memória; PDB garante disponibilidade em drains.
- Pool de conexões dimensionado por pod (`DB_POOL_SIZE` +
  `DB_MAX_OVERFLOW`); use PgBouncer se o número de pods crescer muito.
- Redis é opcional para disponibilidade (fail-open), obrigatório para rate limit
  efetivo.
- Timeouts de conexão Redis (2 s) e `pool_pre_ping` no Postgres evitam nós
  mortos após failover.
- Migrações seguem expand/contract para permitir rollout sem downtime.
