# Governança da API

## Versionamento

- A API pública vive sob `/api/v1`; mudanças incompatíveis exigem `/api/v2`
  (novo prefixo roteado em `app/api/v1/router.py` ou router dedicado).
- Mudanças **compatíveis** (aditivas) podem entrar em `v1`:
  - novos endpoints, campos opcionais em respostas, query params opcionais
    com default;
  - novos valores de enum somente quando clientes forem tolerantes (documente
    no guia de integração);
  - relaxamento de validação de entrada.
- Mudanças **incompatíveis** (quebram contrato) exigem nova major version ou
  período de depreciação:
  - remover/renomear endpoint, campo, header ou query param;
  - alterar tipo, formato ou significado de campo existente;
  - tornar campo opcional em request obrigatório, ou restringir validação;
  - alterar status code de sucesso/erro ou semântica de autenticação.

## Depreciação e sunset

Endpoints obsoletos seguem um ciclo mínimo de **2 releases estáveis ou 90 dias**
(o maior prazo), com comunicação antecipada:

1. Documentar a substituição no OpenAPI (`deprecated: true`) e no
   `CHANGELOG.md`.
2. Retornar headers padronizados em todas as respostas do endpoint:
   - `Deprecation`: timestamp RFC 9745 (ex.: `@1767225600`) ou `true`;
   - `Sunset`: data HTTP-date (RFC 8594) do desligamento;
   - `Link: <https://docs.example.com/migrate>; rel="deprecation"`.
3. Monitorar o volume de chamadas ao endpoint legado via métricas HTTP
   (`path`/`route`) antes de removê-lo.
4. Após o `Sunset`, remover rota, schema e testes; registrar no
   `CHANGELOG.md`.

A injeção dos headers é automática via `DeprecationHeadersMiddleware`
(`app/core/deprecation.py`), baseado em metadados da rota anexados pelo
decorador `@deprecated_route`:

```python
from app.core.deprecation import deprecated_route


@router.get("/old", response_model=OldSchema, deprecated=True)
@deprecated_route(
    since="2026-12-18T00:00:00Z",
    sunset="2027-03-18T00:00:00Z",
    link="https://docs.example.com/migrate",
    successor="/api/v2/new",  # opcional: Link rel="successor-version"
)
async def old_endpoint() -> OldSchema: ...
```

- O middleware aplica os três headers em **todas** as respostas do endpoint,
  inclusive erros RFC 9457 (`application/problem+json`), sem alterar o corpo.
- `Deprecation` usa o formato estruturado RFC 9745 (`@<unix-timestamp>`,
  normalizado em UTC; datetimes sem timezone são tratados como UTC), `Sunset`
  usa HTTP-date RFC 8594 e `Link` usa RFC 8288 com `rel="deprecation"` (e
  `rel="successor-version"` quando `successor` é informado).
- Metadados inválidos (sunset anterior/igual a `since`, datas inválidas ou URI
  com whitespace/controles) falham na definição da rota. No startup,
  `validate_deprecated_routes` exige que `@deprecated_route` e
  `deprecated=True` estejam sempre juntos, garantindo o `deprecated: true` no
  OpenAPI; os headers também são expostos via CORS
  (`Access-Control-Expose-Headers`) para clientes browser.
- Não há endpoints marcados como depreciados nesta versão. Testes de contrato
  em `tests/test_deprecation.py` cobrem respostas de sucesso/erro, formato dos
  headers, OpenAPI, CORS e validações de configuração.

## Contrato OpenAPI

- O snapshot determinístico fica em `docs/openapi.json` (gerado por
  `scripts/dump_openapi.py`, ordenado por chave, com `ensure_ascii=False`).
- `make openapi` regenera; `make openapi-check` falha se estiver desatualizado.
- O CI (`quality`) verifica o snapshot em todo push/PR.
- Em pull requests, o job `openapi` compara o snapshot da branch base com o
  atual usando `oasdiff breaking --fail-on ERR` (v1.46.0); quebras de contrato
  bloqueiam o merge e exigem `/api/v2` ou depreciação formal.
- Alterações de schema, rotas, exemplos ou descrições devem atualizar o
  snapshot no mesmo PR.

## Qualidade de contrato

- Todos os endpoints têm `response_model`, tags e códigos de erro coerentes com
  [`ERRORS.md`](ERRORS.md) (RFC 9457 `application/problem+json`).
- IDs são UUID; dinheiro é string decimal (`NUMERIC(12,2)`); timestamps são
  ISO-8601 UTC.
- Paginação usa o envelope `{items,total,limit,offset}` (`app/schemas/common.py`).
- Idempotência: `Idempotency-Key` no checkout (normalizada com trim; replay
  devolve o `201` armazenado na mesma transação do pedido; claim em andamento
  fresca retorna `409 IDEMPOTENCY_REQUEST_IN_PROGRESS` e claims abandonadas
  após `IDEMPOTENCY_IN_PROGRESS_TIMEOUT_SECONDS`, padrão 120 s, podem ser
  recuperadas por nova tentativa; payload divergente retorna `409
  IDEMPOTENCY_KEY_REUSED`); webhooks deduplicados por `(provider, event_id)`.
- Autenticação de usuário/sessão: `Authorization: Bearer <access>`; access
  tokens são JWT com `kid` obrigatório (rotação de chaves) e claim `sv` ligada
  a `users.session_version` (troca/reset de senha revoga access tokens na hora,
  `401 TOKEN_REVOKED`); refresh tokens opacos; endpoints admin exigem papel
  `admin` e, com `ADMIN_MFA_REQUIRED=true`, MFA TOTP ativo. MFA: `mfa/setup`
  exige `{password}` e, em reenroll com MFA ativo, `{code}` atual; códigos TOTP
  são de uso único (anti-replay por time-step).
- Limites transversais: corpo HTTP máximo `MAX_REQUEST_BODY_BYTES` (padrão 1
  MiB, `413 REQUEST_BODY_TOO_LARGE`), rate limits por IP/usuário/API key com
  contador atômico no Redis e lockout por conta no login; todos os erros
  seguem RFC 9457 com `request_id` e headers de segurança ASGI.
- Tokens de verificação/reset são de uso único atômico (`FOR UPDATE`); novo
  pedido de reset invalida tokens pendentes anteriores.
- Autenticação programática B2B: header `X-API-Key` aceito apenas nos endpoints
  selecionados de carrinho, endereços, pedidos e descoberta de pagamentos
  (detalhes abaixo). Endpoints admin, de perfil/senha/MFA, de gestão de chaves e
  webhooks continuam exclusivos de JWT/assinatura HMAC.

## API keys B2B

- **Formato e armazenamento**: `cmk_<live|test>_<10 hex>_<secret>` (`live`
  somente em `ENVIRONMENT=production`; demais ambientes usam `test`). O prefixo
  `cmk_<env>_<hex>` é público e exibido em listagens/logs de auditoria; apenas o
  SHA-256 da chave completa é persistido (`key_hash`). A chave completa é
  retornada **uma única vez** na criação/rotação e nunca aparece em respostas de
  listagem, logs ou auditoria.
- **Ciclo de vida**:
  - `GET /api/v1/users/me/api-keys` lista as chaves do usuário (metadados e
    `last_used_at`, sem segredo nem hash).
  - `POST /api/v1/users/me/api-keys` cria uma chave com `name`, `scopes`
    (mínimo 1, sem duplicatas) e `expires_at` opcional. O TTL padrão é 90 dias
    (`API_KEY_DEFAULT_TTL_DAYS`) e o máximo 365 dias
    (`API_KEY_MAX_TTL_DAYS`); datas passadas/acima do máximo retornam
    `400 INVALID_API_KEY_EXPIRY`.
  - `POST /api/v1/users/me/api-keys/{id}/rotate` revoga a chave anterior
    (`revoked_reason=rotated`) e emite uma nova com o mesmo nome/escopos e novo
    prazo (corpo opcional `{expires_at}`), em transação única.
  - `DELETE /api/v1/users/me/api-keys/{id}` revoga imediatamente a chave
    (`revoked_reason=revoked`); repetir retorna `409 API_KEY_ALREADY_REVOKED`.
    Exclusão de conta revoga todas as chaves (`account_deleted`).
  - Criação, rotação e revocação registram `api_key.created`,
    `api_key.rotated` e `api_key.revoked` em `audit_logs` (com prefixo, nome,
    escopos e expiração, nunca a chave/hash).
- **Escopos e endpoints** (a JWT do dono continua com acesso total; a API key só
  acessa o que tiver escopo):

  | Escopo | Endpoints |
  |---|---|
  | `orders:read` | `GET /orders`, `GET /orders/{id}` |
  | `orders:write` | `POST /orders`, `POST /orders/{id}/cancel` |
  | `cart:read` | `GET /cart` |
  | `cart:write` | `POST /cart/items`, `PATCH/DELETE /cart/items/{id}`, `DELETE /cart` |
  | `addresses:read` | `GET /addresses` |
  | `addresses:write` | `POST /addresses`, `PATCH/DELETE /addresses/{id}` |
  | `payments:read` | `GET /payments/providers` |

  Escopo ausente retorna `403 INSUFFICIENT_SCOPE`. Quando `Authorization` e
  `X-API-Key` são enviados juntos, o Bearer prevalece.
- **Validação e limite**: cada requisição verifica hash, revogação, expiração e
  usuário ativo (`401 INVALID_API_KEY` / `API_KEY_REVOKED` / `API_KEY_EXPIRED`);
  `last_used_at` é atualizado no máximo uma vez por minuto. O rate limit por
  chave é `120/60s` (`RATE_LIMIT_API_KEY_LIMIT`/`_WINDOW_SECONDS`), indexado pelo
  hash SHA-256 da chave (nunca o valor cru) e falha fechado (`503
  RATE_LIMIT_UNAVAILABLE`) se o Redis estiver indisponível; o limiter de
  checkout também usa a identidade da chave. Essas mudanças são aditivas e
  compatíveis com `v1`.

## Webhooks de saída

- **Gestão (JWT-only)** em `/api/v1/users/me/webhook-endpoints`:
  - `GET` lista os endpoints do usuário (sem segredo);
  - `POST` cria com `name`, `url`, `events` (mínimo 1, sem duplicatas) e
    `active` (padrão `true`), retornando `secret` **uma única vez**;
  - `PATCH /{id}` atualiza `name`/`url`/`events`/`active`;
  - `DELETE /{id}` remove o endpoint (entregas pendentes são ignoradas);
  - `POST /{id}/rotate-secret` gera novo segredo HMAC, exibido uma única vez.
  - Criação, atualização, remoção e rotação registram
    `webhook_endpoint.created|updated|deleted|secret_rotated` em `audit_logs`
    sem nunca persistir o segredo; outro usuário recebe
    `404 WEBHOOK_ENDPOINT_NOT_FOUND`. Exclusão de conta remove os endpoints.
- **Validação de URL**: somente `http`/`https`, sem credenciais/whitespace,
  host obrigatório e porta válida; em produção exige HTTPS. Por padrão rejeita
  `localhost`, loopback, IPs privados/link-local/reservados/multicast
  (`400 INVALID_WEBHOOK_URL`) para mitigar SSRF; o hostname é resolvido via DNS
  no cadastro/edição e **revalidado a cada entrega** (bloqueia DNS rebinding se
  qualquer resposta for privada), com fallback de erro DNS → `INVALID_WEBHOOK_URL`
  e a entrega falha/reagenda como `webhook target rejected`; a conexão é
  fixada no IP validado preservando `Host` e SNI/certificado. `WEBHOOK_ALLOW_PRIVATE_NETWORKS=true`
  existe apenas para testes/locais. O worker não segue redirects.
- **Eventos**: `order.created`, `order.paid`, `order.cancelled`,
  `order.shipped`, `order.delivered`, `order.refunded`, `payment.succeeded`,
  `payment.failed` e `payment.refunded`. Cada evento é enfileirado no outbox
  (`webhook.delivery`) na mesma transação da mudança de pedido/pagamento, apenas
  para endpoints ativos inscritos no evento; rollback do domínio não deixa
  evento órfão. Eventos de reembolso carregam `refunded_amount`/`refunded_at`
  no snapshot do pedido e um objeto `refund` com id, provedor, referência,
  valor, moeda, status e motivo.
- **Envelope e assinatura**: `POST` JSON `{id, event, created_at, api_version,
  data}` com headers `X-Webhook-Id`, `X-Webhook-Event`,
  `X-Webhook-Timestamp` (unix) e `X-Webhook-Signature:
  sha256=HMAC_SHA256(secret, "<timestamp>.<raw body>")`. O consumidor deve
  validar a assinatura em tempo constante e rejeitar timestamps antigos;
  entregas são **at-least-once** e `id` é estável entre retries (idempotência).
- **Entrega e replay**: timeout `WEBHOOK_TIMEOUT_SECONDS` (padrão 10s); `2xx`
  confirma; erro de rede/timeout/não-`2xx` agenda retry com backoff
  `min(2^attempts, 300)` até `WEBHOOK_MAX_ATTEMPTS` (padrão 5) e depois move
  para dead-letter. Administradores listam em
  `GET /api/v1/admin/outbox/dead-letters` (inclui `traceparent` para abrir o
  trace no Tempo) e reprocessam via
  `POST /api/v1/admin/outbox/dead-letters/{id}/retry` (trava a linha com
  `FOR UPDATE`, zera tentativas e grava a auditoria `outbox.requeued` no mesmo
  commit; repetição concorrente retorna `409 OUTBOX_MESSAGE_NOT_FAILED`).
  Endpoint desativado/removido após o enqueue
  faz a entrega ser ignorada sem erro. Recursos de gestão continuam exclusivos
  de JWT; `X-API-Key` não acessa webhooks.

## Reembolsos administrativos

- `POST /api/v1/admin/orders/{order_id}/refund` (admin, JWT-only, `201`) aceita
  corpo opcional `{amount, reason}` (`amount` em string decimal; ausente
  reembolsa o saldo restante) e chama o provedor do pedido. Retorna `RefundRead`
  com `id`, `order_id`, `provider`, `reference`, `amount`, `currency`, `status`
  (`pending|succeeded|failed`), `reason`, `created_by_id` e `created_at`.
- `GET /api/v1/admin/orders/{order_id}/refunds` lista os reembolsos do pedido.
- `orders` expõem `refunded_amount` e `refunded_at`; o status `refunded` é
  terminal. `PATCH /api/v1/admin/orders/{id}/status` com `status=refunded`
  retorna `409 REFUND_ENDPOINT_REQUIRED` para forçar o uso do endpoint de
  reembolso (que valida capacidades e chama o gateway).
- Erros: `404 ORDER_NOT_FOUND`, `409 ORDER_NOT_REFUNDABLE`,
  `409 REFUND_AMOUNT_EXCEEDS_REMAINING`, `501 UNSUPPORTED_PAYMENT_OPERATION`,
  `502 PAYMENT_PROVIDER_ERROR` e `503 PAYMENT_PROVIDER_NOT_CONFIGURED`.
- Mudanças aditivas em `v1`: novos campos em `OrderRead`, novo status de enum
  `refunded`, novos eventos de webhook e novos endpoints admin.

## Evolução planejada

Não há itens de governança pendentes nesta superfície; novas depreciações e
evoluções seguem a política de versionamento e o fluxo acima.
