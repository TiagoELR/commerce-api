# Catálogo de erros

Todas as respostas de erro da API seguem **RFC 9457**
(`Content-Type: application/problem+json`). Exceções não tratadas viram 500 sem
stack trace; logs correlacionam pelo `request_id` e `trace_id`.

## Formato

```json
{
  "type": "https://errors.commerce.local/rate_limited",
  "title": "Rate Limited",
  "status": 429,
  "detail": "Too many requests, try again later",
  "code": "RATE_LIMITED",
  "instance": "/api/v1/auth/login",
  "request_id": "b9f5c7c2-...",
  "errors": [
    {"loc": ["body", "email"], "msg": "value is not a valid email address", "type": "value_error"}
  ]
}
```

- `code`: identificador estável para clientes (não traduza nem compare apenas
  `title`/`detail`).
- `request_id`: eco do header `X-Request-ID`/gerado pelo servidor; use ao abrir
  suporte.
- `errors`: presente apenas em validação (`422 VALIDATION_ERROR`).
- `WWW-Authenticate: Bearer` acompanha erros 401.
- `Retry-After` acompanha 429 e 503 de rate limit indisponível.

## Códigos por categoria

### Autenticação, sessão e autorização

| HTTP | `code` | Quando |
|---|---|---|
| 401 | `UNAUTHORIZED` / `NOT_AUTHENTICATED` | Token ausente ou inválido |
| 401 | `INVALID_TOKEN` | JWT malformado/assinatura inválida/expirado, `kid` ausente ou desconhecido, ou claim `sv` inválida |
| 401 | `TOKEN_REVOKED` | Access token denylistado (logout) ou emitido antes de troca/reset de senha (`sv` divergente) |
| 401 | `INVALID_CREDENTIALS` | Login com e-mail/senha errados ou senha de confirmação inválida |
| 401 | `INVALID_REFRESH_TOKEN` / `REFRESH_TOKEN_EXPIRED` / `REFRESH_TOKEN_REUSED` | Fluxo de refresh; reuso revoga a família |
| 401 | `INVALID_MFA_CODE` | Login com MFA ativo e `otp` ausente/errado/reutilizado (anti-replay) |
| 401 | `INVALID_SIGNATURE` | Assinatura HMAC de webhook inválida |
| 401 | `INVALID_API_KEY` / `API_KEY_REVOKED` / `API_KEY_EXPIRED` | `X-API-Key` inválida, revogada ou expirada em endpoint com escopo |
| 403 | `FORBIDDEN` / `ADMIN_REQUIRED` | RBAC insuficiente |
| 403 | `INSUFFICIENT_SCOPE` | API key válida, mas sem o escopo exigido pelo endpoint |
| 403 | `MFA_REQUIRED` | Admin com `ADMIN_MFA_REQUIRED=true` sem MFA habilitado |
| 403 | `ACCOUNT_DISABLED` | Conta desativada/excluída |
| 403 | `EMAIL_NOT_VERIFIED` | Login antes da verificação de e-mail |
| 409 | `EMAIL_ALREADY_REGISTERED` | Cadastro duplicado |

### API keys B2B

| HTTP | `code` | Quando |
|---|---|---|
| 400 | `INVALID_API_KEY_EXPIRY` | `expires_at` no passado ou acima de `API_KEY_MAX_TTL_DAYS` |
| 404 | `API_KEY_NOT_FOUND` | Chave inexistente ou pertencente a outro usuário |
| 409 | `API_KEY_ALREADY_REVOKED` | Revogação/rotação de chave já revogada |
| 401 | `INVALID_API_KEY` / `API_KEY_REVOKED` / `API_KEY_EXPIRED` | Falha de autenticação via `X-API-Key` |
| 403 | `INSUFFICIENT_SCOPE` | Escopo ausente para o endpoint solicitado |

Chaves são criadas/rotacionadas/revogadas em `/api/v1/users/me/api-keys` com
JWT (a própria API key não gerencia chaves). O segredo completo só aparece na
resposta de criação/rotação; a listagem expõe apenas prefixo, escopos, datas e
`last_used_at`. Escopos e endpoints estão em
[`API_GOVERNANCE.md`](API_GOVERNANCE.md#api-keys-b2b).

### Webhooks de saída

| HTTP | `code` | Quando |
|---|---|---|
| 400 | `INVALID_WEBHOOK_URL` | URL fora de `http`/`https`, com credenciais, host não resolvido ou que resolve para IP privado/loopback/link-local/reservado (salvo `WEBHOOK_ALLOW_PRIVATE_NETWORKS`), ou HTTP em produção |
| 404 | `WEBHOOK_ENDPOINT_NOT_FOUND` | Endpoint inexistente ou de outro usuário |
| 422 | `VALIDATION_ERROR` | Eventos vazios/desconhecidos, nome/URL inválidos ou payload inválido |

Gestão em `/api/v1/users/me/webhook-endpoints` é exclusiva de JWT; segredo
aparece só na criação/rotação. Dead-letters de webhooks aparecem em
`/api/v1/admin/outbox/dead-letters` e são reprocessados pelo retry
administrativo (`OUTBOX_MESSAGE_*`/`UNKNOWN_OUTBOX_TOPIC`).

### MFA, captcha e exclusão de conta

| HTTP | `code` | Quando |
|---|---|---|
| 400 | `INVALID_MFA_CODE` | `POST /auth/mfa/enable|disable` ou reenroll em `mfa/setup` com código TOTP inválido/reutilizado |
| 401 | `INVALID_CREDENTIALS` | `POST /auth/mfa/setup` com senha incorreta (também exigida no primeiro setup) |
| 409 | `MFA_NOT_CONFIGURED` | `enable` antes de `mfa/setup` |
| 409 | `MFA_NOT_ENABLED` | `disable` sem MFA ativo |
| 400 | `CAPTCHA_REQUIRED` | `CAPTCHA_PROVIDER` ativo e token ausente |
| 400 | `CAPTCHA_FAILED` | Token rejeitado pelo provedor (Turnstile/hCaptcha) |
| 503 | `CAPTCHA_UNAVAILABLE` | Falha de rede/timeout ao verificar captcha |
| 400/401 | `VALIDATION_ERROR` / `INVALID_CREDENTIALS` | `DELETE /users/me` exige senha; validação de payload vs senha incorreta |

`DELETE /users/me` (204) anonimiza e desativa a conta, revoga sessões/tokens,
limpa endereços/carrinho e registra `account.deleted` na auditoria; o histórico
de pedidos é preservado para obrigações fiscais.

### Rate limit e disponibilidade

| HTTP | `code` | Quando |
|---|---|---|
| 413 | `REQUEST_BODY_TOO_LARGE` | Corpo excede `MAX_REQUEST_BODY_BYTES` (padrão 1 MiB), por `Content-Length` ou streaming |
| 429 | `RATE_LIMITED` | Limite excedido ou conta bloqueada após `LOGIN_MAX_FAILED_ATTEMPTS` falhas de login; `Retry-After` informa os segundos |
| 503 | `RATE_LIMIT_UNAVAILABLE` | Redis indisponível em rota sensível (login/lockout/registro/recuperação/MFA/checkout/API keys); `Retry-After: 1` |
| 503 | `DATABASE_UNAVAILABLE` | Falha de banco não tratada |
| 500 | `INTERNAL_ERROR` | Exceção inesperada (sem detalhes internos) |

Rate limits padrão (configuráveis): geral 300/60s por IP (fail-open); login
10/60s, cadastro 5/300s, recuperação 5/300s, refresh 30/60s, MFA 10/60s (por
usuário), checkout 20/60s por usuário, API keys 120/60s por hash da chave —
todos fail-closed; webhook 120/60s por IP (fail-open, pois o banco deduplica
eventos). O limiter de checkout também identifica requisições por API key
quando não há Bearer. Além do limite por IP, o login aplica lockout por conta
(e-mail normalizado, chave Redis com hash SHA-256): após
`LOGIN_MAX_FAILED_ATTEMPTS` (padrão 5) falhas de senha/MFA em
`LOGIN_LOCKOUT_SECONDS` (padrão 900 s), novas tentativas retornam `429
RATE_LIMITED` mesmo para contas inexistentes; um login bem-sucedido zera o
contador.

### Validação e recursos

| HTTP | `code` | Quando |
|---|---|---|
| 422 | `VALIDATION_ERROR` | Pydantic rejeitou payload/query; lista `errors` |
| 400 | `CART_EMPTY` / `CART_ITEM_NOT_FOUND` | Checkout sem itens ou item inexistente |
| 400 | `COUPON_INVALID` / `COUPON_EXPIRED` / `COUPON_EXHAUSTED` | Cupom inválido/expirado/esgotado |
| 400 | `UNKNOWN_OUTBOX_TOPIC` | Retry administrativo de tópico desconhecido |
| 404 | `PRODUCT_NOT_FOUND` / `CATEGORY_NOT_FOUND` / `ORDER_NOT_FOUND` / `ADDRESS_NOT_FOUND` / `COUPON_NOT_FOUND` | Recurso inexistente (sempre filtrado pelo dono quando aplicável) |
| 404 | `OUTBOX_MESSAGE_NOT_FOUND` | Dead-letter inexistente |
| 409 | `PRODUCT_SKU_TAKEN` / `PRODUCT_SLUG_TAKEN` / `CATEGORY_SLUG_TAKEN` / `COUPON_CODE_TAKEN` | Unicidade violada |
| 409 | `PARENT_CATEGORY_NOT_FOUND` / `INVALID_PARENT` | Hierarquia de categorias inválida |
| 409 | `OUTBOX_MESSAGE_NOT_FAILED` | Retry de mensagem que não está em `failed` |
| 409 | `CONFLICT` | Violação de integridade não mapeada |
| 400/404/409 | transições de pedido | Transição inválida, pedido inexistente ou estado incompatível |

### Pagamentos e webhooks

| HTTP | `code` | Quando |
|---|---|---|
| 400 | `PAYMENT_PROVIDER_ERROR` (payload inválido) | Payload de webhook malformado |
| 400 | `UNSUPPORTED_PAYMENT_PROVIDER` | Webhook para provider não registrado |
| 400 | `PAYMENT_PROVIDER_MISMATCH` | Webhook para provider diferente do configurado ou pedido de outro provider |
| 400 | `PAYMENT_AMOUNT_MISMATCH` / `PAYMENT_CURRENCY_MISMATCH` | Valor/moeda do webhook divergem do pedido |
| 501 | `UNSUPPORTED_PAYMENT_OPERATION` | Operação não suportada pelo provedor (ex.: refund/parcial sem capacidade) |
| 401 | `INVALID_SIGNATURE` | HMAC inválido |
| 409 | `ORDER_NOT_REFUNDABLE` | Pedido ainda não pago, já totalmente reembolsado, saldo reservado por `pending` ou estado inelegível |
| 409 | `REFUND_AMOUNT_EXCEEDS_REMAINING` | Valor solicitado maior que `total - refunded_amount - pending` |
| 409 | `IDEMPOTENCY_KEY_REUSED` | Mesmo `Idempotency-Key` de checkout ou reembolso reutilizado com payload/valor diferente |
| 409 | `IDEMPOTENCY_REQUEST_IN_PROGRESS` | Outra requisição com o mesmo `Idempotency-Key` ainda está em andamento (claim sem resposta fresca; após `IDEMPOTENCY_IN_PROGRESS_TIMEOUT_SECONDS` pode ser recuperada) |
| 409 | `REFUND_ENDPOINT_REQUIRED` | `PATCH /admin/orders/{id}/status` tentou definir `refunded` diretamente |
| 409 | `INVALID_REFUND_AMOUNT` | Valor de reembolso calculado não é positivo (defesa adicional) |
| 503 | `PAYMENT_PROVIDER_NOT_CONFIGURED` | Provider selecionado sem opções obrigatórias (ex.: `api_key` do Stripe) ou tolerância inválida |
| 503 | `WEBHOOK_ORDER_NOT_FOUND` | Webhook de pagamento recebido antes de o pedido existir; não é gravado como processado (gateway reentrega) |
| 502 | `PAYMENT_PROVIDER_ERROR` | Timeout/falha inesperada ao chamar o provedor no checkout/cancelamento/reembolso, rejeição de refund ou `RefundResult` inválido |
| 502 | `LATE_PAYMENT_REQUIRES_REFUND` | Pagamento capturado após cancelamento e provider não suporta estorno |

Webhooks de reembolso (`payment.refunded` no contrato canônico; eventos
nativos do gateway como `refund.created`/`refund.updated`/`charge.refunded` são
normalizados pelo adapter) podem ser ignorados sem erro quando o valor exceder
o saldo ou duplicar um reembolso já aplicado (`200` com `detail: "ignored"`),
mantendo `refunded_amount` consistente. O endpoint de refund envia
`Idempotency-Key` ao gateway e registra `order.refunded` em `audit_logs`.

## Tratamento pelo cliente

- 400/422: corrija o payload; exiba `errors` quando presente.
- 401: tente refresh uma vez; se `REFRESH_TOKEN_REUSED`, force novo login.
- 403 `MFA_REQUIRED`: conclua `/auth/mfa/setup` + `/auth/mfa/enable`.
- 409: recarregue o recurso antes de repetir.
- 429/503: respeite `Retry-After` e aplique backoff exponencial com jitter.
- `X-Request-ID`: envie um ID próprio para correlação ponta a ponta; o servidor
  propaga/loga o mesmo valor.
