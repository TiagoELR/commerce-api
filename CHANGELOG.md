# Changelog

Formato baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/)
e versionamento semântico para a API (`/api/v1` permanece compatível; quebras
exigem `/api/v2`).

## [Unreleased]

### Correções de prontidão (Fase 2)

- JWT: header `kid` passou a ser obrigatório e conhecido no keyring (sem
  fallback para `SECRET_KEY`); access tokens incluem claim `sv` comparada a
  `users.session_version` (migração `d4a7c2e9b6f1`), então troca/reset/exclusão
  de conta revogam access tokens imediatamente (`401 TOKEN_REVOKED`). Tokens
  de reset/verificação usam `SELECT ... FOR UPDATE` e novo pedido de reset
  invalida tokens pendentes anteriores.
- Rate limit atômico (`INCR`+`EXPIRE`+`TTL` via Lua; fallback `MULTI/EXEC` em
  emuladores) e lockout por conta no login (`LOGIN_MAX_FAILED_ATTEMPTS`/
  `LOGIN_LOCKOUT_SECONDS`, chave Redis com hash SHA-256 do e-mail normalizado,
  fail-closed, neutral em contas inexistentes, reset no login bem-sucedido).
- MFA: `POST /auth/mfa/setup` exige senha e, em reenroll com MFA ativo, código
  TOTP atual; códigos TOTP são de uso único (`users.mfa_last_used_step`
  atualizado atomicamente, anti-replay).
- SSRF de webhooks: hostname resolvido via DNS no cadastro/edição e revalidado
  a cada entrega (bloqueia rebinding com qualquer resposta privada), conexão
  fixada no IP validado preservando `Host` e SNI/certificado; erro DNS retorna
  `400 INVALID_WEBHOOK_URL` (ou falha de entrega `webhook target rejected`).
- Middlewares ASGI puros: `X-Request-ID` correlacionado/logado e devolvido em
  todas as respostas (inclusive 413/429/5xx), headers de segurança e limite de
  corpo `MAX_REQUEST_BODY_BYTES` (padrão 1 MiB, `413
  REQUEST_BODY_TOO_LARGE` em `application/problem+json`, cobre `Content-Length`
  e streaming/chunked).
- Redação de dados sensíveis em logs structlog (senhas, tokens, Bearer,
  segredos `whsec_`/`cmk_`, links com `token=`), backend de e-mail console sem
  corpo/link e `integrity_error` logando apenas tipo/constraint/sqlstate.
- ConfigMap com novas variáveis, snapshot OpenAPI e documentação (`SECURITY`,
  `ERRORS`, `API_GOVERNANCE`, ADR 0003) atualizados.

### Correções de prontidão (Fase 1)

- Configuração fail-closed em `production` **e** `staging`: `SECRET_KEY` e
  `PAYMENT_WEBHOOK_SECRET` fortes (sem defaults), `DEBUG=false`,
  `ALLOWED_HOSTS` explícito, `CORS_ORIGINS` sem wildcard e somente HTTPS,
  `EMAIL_BACKEND=smtp` + `SMTP_HOST` + `EMAIL_DELIVERY=outbox`,
  `RATE_LIMIT_ENABLED=true`, `ADMIN_MFA_REQUIRED=true`; em produção o provider
  `fake` é recusado e opções do Stripe (`api_key`, `api_base` HTTPS e
  `webhook_tolerance_seconds`) são validadas no startup.
- Webhooks de pagamento só são aceitos para o `PAYMENT_PROVIDER` configurado
  (`400 PAYMENT_PROVIDER_MISMATCH`), validam o provider do pedido, moeda
  (`PAYMENT_CURRENCY_MISMATCH`) e valor (`PAYMENT_AMOUNT_MISMATCH`). Eventos
  órfãos não são mais commitados como processados: retornam `503
  WEBHOOK_ORDER_NOT_FOUND` para o gateway reentregar.
- Máquina de estados de pagamento: admin não cancela pedido `PAID` sem estorno
  (`PAID -> CANCELLED` removido); cancelar pedido pendente chama
  `cancel_payment` no provider (novo método do contrato, implementado em
  `fake` e Stripe via `POST /v1/payment_intents/{id}/cancel`); pagamento
  tardio capturado após cancelamento é estornado automaticamente com chave de
  idempotência determinística e o pedido vira `refunded`.
- Reembolsos idempotentes e reconciliáveis: coluna/constraint
  `refunds.idempotency_key` (migração `7c4f1e2a9b3d`), header
  `Idempotency-Key` no endpoint admin (replay retorna o mesmo `Refund`),
  reserva de `Refund` `pending` commitada antes da chamada ao gateway (fora do
  lock), saldo pendente bloqueia novos estornos, validação de
  `RefundResult.amount/currency`, falha/timeout/rejeição é persistida como
  `failed` liberando a reserva, webhook `REFUND_FAILED`
  (`payment.refund_failed`) reconcilia `pending -> failed`, e o Stripe mapeia
  `refund.updated` falho para `REFUND_FAILED`.
- Testes, snapshot OpenAPI e documentação (`PAYMENTS`, `ERRORS`, `SECURITY`,
  `DEPLOYMENT`, ADR 0007) atualizados.

### Pagamentos e reembolsos

- Adapter **Stripe** via HTTP (`app/payments/stripe.py`, somente `httpx`, sem
  SDK proprietário), registrado como plugin `stripe`: PaymentIntents,
  Refunds com `Idempotency-Key`, validação `Stripe-Signature` (HMAC-SHA256,
  múltiplos `v1`, janela anti-replay configurável), mapeamento de
  `payment_intent.*`, `refund.created`/`refund.updated` e `charge.refunded`, e
  capacidades `supports_refund`/`supports_partial_refund`/`supports_pix`.
  Configuração por `PAYMENT_PROVIDER_OPTIONS` (JSON em Secret) com
  `api_key`, `api_base` e `webhook_tolerance_seconds`; ausência/invalidez
  retorna `503 PAYMENT_PROVIDER_NOT_CONFIGURED`.
- Fluxo completo de **reembolsos totais e parciais**: endpoints admin
  `POST /api/v1/admin/orders/{id}/refund` (corpo opcional `{amount, reason}`) e
  `GET /api/v1/admin/orders/{id}/refunds`, modelo `refunds` (`pending`,
  `succeeded`, `failed`), campos `orders.refunded_amount`/`refunded_at` e
  status terminal `refunded`; `PATCH .../status` para `refunded` retorna
  `409 REFUND_ENDPOINT_REQUIRED`. Inclui auditoria `order.refunded`, eventos
  de saída `payment.refunded`/`order.refunded`, métrica
  `commerce_payment_refunds_total{provider,result}`, timeout/rollback em falha
  do gateway e reconciliação idempotente de webhook `REFUNDED` (inclusive
  reembolso `pending` por `refund_reference`, duplicados e valores excedentes).
  O provider `fake` gera referências únicas de reembolso.
- Migração `ba305ec18fd8` (`refunds` + colunas de reembolso em `orders`),
  testes `tests/test_refunds.py` e `tests/test_stripe_provider.py`, docs
  (`PAYMENTS`, `API_GOVERNANCE`, `ERRORS`, `ARCHITECTURE`, `OBSERVABILITY`,
  ADR 0007) e snapshot OpenAPI atualizados.

### Segurança

- Rate limit abrangente: geral 300/60s por IP (fail-open), checkout 20/60s por
  usuário, webhooks 120/60s por IP, MFA 10/60s por usuário; rotas sensíveis
  (auth/MFA/checkout) falham fechado com 503 `RATE_LIMIT_UNAVAILABLE` e
  `Retry-After: 1` quando o Redis está indisponível.
- Rotação de chaves JWT com `JWT_KEYS`/`JWT_ACTIVE_KID` e header `kid`;
  tokens sem `kid` são rejeitados (`401 INVALID_TOKEN`).
- MFA TOTP (RFC 6238) com setup/habilitação/desabilitação; login com `otp` e
  `ADMIN_MFA_REQUIRED` bloqueando admins sem MFA (`403 MFA_REQUIRED`).
- Captcha opcional (Cloudflare Turnstile/hCaptcha) em cadastro e login.
- Exclusão/anonimização de conta (`DELETE /api/v1/users/me`) com confirmação
  de senha, revogação de sessões e preservação de pedidos para obrigações
  fiscais.
- Auditoria administrativa (`audit_logs`) e endpoints
  `GET /api/v1/admin/audit-logs`; mutações de catálogo/cupom/pedido, retry de
  dead-letter e exclusão de conta são registradas.
- `FORWARDED_ALLOW_IPS` base restrito a faixas privadas (overlay local mantém
  `"*"`).
- API keys B2B (`/api/v1/users/me/api-keys`): chaves com prefixo identificável
  (`cmk_<live|test>_...`), hash SHA-256 persistido, exibição única, escopos
  (`orders:*`, `cart:*`, `addresses:*`, `payments:read`), expiração padrão de
  90 dias (máx. 365), rotação atômica, revogação, `last_used_at`, auditoria
  (`api_key.created|rotated|revoked`) e autenticação alternativa `X-API-Key`
  em endpoints selecionados; rate limit de 120/60s por hash de chave
  (fail-closed) e revogação em massa na exclusão de conta. Inclui migração
  `api_keys`, testes e atualização do snapshot OpenAPI.
- Webhooks de saída assinados (`/api/v1/users/me/webhook-endpoints`): CRUD
  JWT-only, segredo HMAC exibido só na criação/rotação, validação de URL com
  bloqueio de localhost/IPs privados por padrão (SSRF, `400
  INVALID_WEBHOOK_URL`), HTTPS obrigatório em produção, eventos
  `order.created|paid|cancelled|shipped|delivered|refunded` e
  `payment.succeeded|failed|refunded` enfileirados no outbox na transação de origem,
  entrega pelo worker com `X-Webhook-Id/Event/Timestamp/Signature`
  (HMAC-SHA256 sobre `<timestamp>.<corpo>`), timeout, retry/backoff,
  dead-letter e replay administrativo auditado. Inclui migração
  `webhook_endpoints`, auditoria `webhook_endpoint.*`, remoção na exclusão de
  conta, settings `WEBHOOK_*` e atualização do snapshot OpenAPI.

### Operação e resiliência

- Observabilidade de webhooks de saída: métricas
  `commerce_webhook_deliveries_total{event,result}` (`sent`, `skipped`,
  `retry`, `failed`), histograma
  `commerce_webhook_delivery_duration_seconds{event}` e gauge
  `commerce_outbox_backlog{status}` atualizado ao fim de cada ciclo do worker.
  Novos alertas `CommerceApiWebhookDeliveryFailures`,
  `CommerceApiWebhookDeliveryLatency` e `CommerceApiOutboxBacklog`, com
  runbooks dedicados, e dashboard com 17 painéis (entregas por evento, latência,
  backlog e taxa de falha).
- Headers automáticos de depreciação (`Deprecation`, `Sunset` e `Link`) via
  middleware baseado em metadados de rota (`@deprecated_route`,
  `app/core/deprecation.py`), aplicados também em respostas de erro RFC 9457,
  expostos via CORS, validados no startup contra `deprecated: true` do OpenAPI
  e cobertos por testes de contrato. Formato RFC 9745/8594/8288; nenhum
  endpoint está depreciado nesta versão.
- DLQ administrativa: `GET /api/v1/admin/outbox/dead-letters` e
  `POST /api/v1/admin/outbox/dead-letters/{id}/retry` (com auditoria).
- Circuit breaker e timeout configurável para SMTP
  (`SMTP_TIMEOUT_SECONDS`, `CIRCUIT_BREAKER_FAILURE_THRESHOLD`,
  `CIRCUIT_BREAKER_RECOVERY_SECONDS`).
- Spans OTel anotados com `enduser.id`, `enduser.role`, `order.id`,
  `order.number`, `payment.provider` e `payment.event_type`.
- Feature flags por ambiente via `FEATURE_FLAGS` (`app/core/features.py`).
- Snapshot OpenAPI versionado (`docs/openapi.json`, `make openapi`) e gate de
  quebra de contrato com `oasdiff` em PRs.
- Regras Prometheus com SLO multi-janela (burn rate), `runbook_url` em todos os
  alertas e renderização local verificada no CI; dashboard Grafana com 17
  painéis; overlay de observabilidade de produção com PVCs/retenção.
- PgBouncer no overlay de produção; NetworkPolicies liberam 6432.
- Workflows `restore-drill` (dump/restore semanal) e `load-smoke` (k6 com
  thresholds SLO), além de SAST (Bandit/Semgrep) e DAST (ZAP baseline) no CI.

### Infraestrutura e entrega

- Overlay `staging`; exemplos de External Secrets, cert-manager, Kyverno
  (verificação cosign/registries), CloudNativePG e Alertmanager de produção.
- `deploy/gitops/application-staging.yaml`; workflow de promoção
  (`.github/workflows/deploy.yml`) com verificação cosign, pin de imagem,
  espera do Argo CD e revert automático em falha; `CODEOWNERS`.
- Documentação: SLO, runbooks, governança de API, catálogo de erros, resposta a
  incidentes, gestão de mudanças, ADRs e entrega/rollback.

## [0.1.0]

- API FastAPI de e-commerce com autenticação JWT/refresh rotativo, catálogo,
  carrinho, cupons, pedidos, pagamento `fake` com webhooks HMAC idempotentes,
  outbox transacional, stack local completa em Kubernetes (observabilidade,
  ingress, backup pgBackRest, GitOps) e testes de carga k6.
