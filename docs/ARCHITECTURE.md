# Arquitetura

## Visão geral

```
Cliente → Ingress → FastAPI (N pods)
                      ├── PostgreSQL (fonte da verdade)
                      ├── Redis (rate limit + denylist de access tokens)
                      └── Provedor de pagamento (webhooks assinados)
```

A aplicação é **stateless**: sessões vivem em tokens; o refresh token é
persistido no Postgres. Isso permite escala horizontal e rolling updates sem
sticky sessions.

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
algoritmo, emissor, audiência e tipo. O access token carrega o papel para
autorização, mas o usuário é sempre recarregado do banco (desativação imediata).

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

- assinatura HMAC validada antes de qualquer efeito;
- unicidade `(provider, event_id)` garante idempotência mesmo com reentrega;
- `payment.succeeded` → `paid`; `payment.failed` → `cancelled` + reposição de
  estoque;
- cancelamento por cliente/admin também repõe estoque com trilha de auditoria.

## Modelo de dados (resumo)

- `users`, `addresses`, `refresh_tokens`, `email_verification_tokens`,
  `password_reset_tokens`
- `categories`, `products`, `stock_movements`
- `carts`, `cart_items` (um carrinho ativo por usuário via índice parcial)
- `orders`, `order_items`, `payment_events`
- `coupons`, `coupon_redemptions`
- `idempotency_keys`

Valores monetários usam `NUMERIC(12,2)` e são serializados como string decimal
para evitar erros de ponto flutuante.

## Concorrência e consistência

- **Overselling**: impossível dentro de uma única instância do Postgres, pois a
  checagem e a baixa ocorrem sob lock de linha na mesma transação.
- **Cupom**: lock na linha do cupom serializa o consumo e respeita `max_uses`.
- **Idempotência**: a chave é inserida antes do processamento; a constraint
  única serializa requisições concorrentes.
- **Webhooks**: a constraint única funciona como deduplicação atômica.
- **Carrinho**: índice único parcial `(user_id) WHERE status='active'` impede
  dois carrinhos ativos, mesmo sob corrida.

## Observabilidade

- Logs JSON com `request_id` propagado (header `X-Request-ID`).
- `/metrics` Prometheus (latência, throughput, status) — bloqueado no ingress.
- `/health/live` (processo) e `/health/ready` (Postgres obrigatório; Redis
  reportado como degradado sem derrubar o pod).
- Erros padronizados com `code` estável para dashboards e alertas.

## Escala e resiliência

- App sem estado; HPA por CPU/memória; PDB garante disponibilidade em drains.
- Pool de conexões dimensionado por pod (`DB_POOL_SIZE` +
  `DB_MAX_OVERFLOW`); use PgBouncer se o número de pods crescer muito.
- Redis é opcional para disponibilidade (fail-open), obrigatório para rate limit
  efetivo.
- Timeouts de conexão Redis (2 s) e `pool_pre_ping` no Postgres evitam nós
  mortos após failover.
- Migrações seguem expand/contract para permitir rollout sem downtime.
