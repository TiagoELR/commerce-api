# Changelog

Formato baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/)
e versionamento semântico para a API (`/api/v1` permanece compatível; quebras
exigem `/api/v2`).

## [Unreleased]

### Observabilidade do worker e propagação de traces

- O worker inicializa OTel/Sentry no próprio processo com `service.name`
  `<OTEL_SERVICE_NAME>-worker` (padrão `commerce-api-worker`) e instrumentação
  de SQLAlchemy/Redis/httpx; o span `outbox.dispatch_batch`
  (`outbox.claimed`/`sent`/`failed`) envolve cada ciclo e `outbox.deliver`
  registra mensagem, tópico, tentativa, resultado, duração e tipo de erro (com
  status de erro em falhas), além de `webhook.event`/`webhook.endpoint_id`.
- Nova coluna `outbox_messages.traceparent` (migração `a9c4e7f2b6d1`) grava o
  `traceparent` W3C do span ativo no enqueue; o worker reconstrói o contexto,
  então a entrega de e-mail/webhook continua o mesmo trace da requisição
  original (correlação também nos logs do worker via `trace_id`/`span_id`) e o
  campo aparece na listagem administrativa de dead-letters.
- O worker faz flush dos spans/Sentry no `SIGTERM` antes de descartar o engine,
  isolando falhas do shutdown; testes cobrem `traceparent`, spans, atributos e
  encerramento observável. OpenAPI e documentação atualizados.

### Hardening de workflows no CI

- O job `sast` passa a rodar também `actionlint 1.7.12.25` (lint de workflows)
  e `zizmor 1.33.1 --offline` (auditoria de segurança do GitHub Actions), ambos
  com versão fixa; achados de `template-injection`, `cache-poisoning` e
  `artipacked` foram corrigidos.
- No `ci.yml`, o cache do `uv` foi desabilitado nos jobs que geram/publicam
  artefatos (`quality`, `quality-313`, `sast`, `dast` e `e2e`) para eliminar
  risco de envenenamento de cache em builds de release; no job `openapi`,
  `github.base_ref` é passado por variável de ambiente em vez de interpolação
  direta no shell.
- No `deploy.yml`, `persist-credentials: true` ficou explícito e comentado no
  checkout, já que o workflow precisa empurrar commits de promoção e rollback
  para `main`; os redirects de `GITHUB_OUTPUT` na resolução do digest foram
  agrupados em um bloco para satisfazer o shellcheck (`SC2129`).

### Hardening de última milha (observabilidade, testes e CI)

- **Probes HTTP/TLS**: novo `blackbox-exporter` (`:9115`) no namespace
  `observability`, com ConfigMaps `blackbox-exporter-config`
  (`http_2xx`/`https_cert`/`https_cert_local`) e `blackbox-targets` via
  `file_sd` no Prometheus. O target local sonda `commerce-api` e o ingress
  HTTPS com SNI/Host `api.localhost`; o overlay
  `observability-production` substitui o alvo por
  `https://api.your-domain.com/health/ready` no módulo `https_cert`. Novos
  alertas `BlackboxExporterDown`, `CommerceApiEndpointProbeFailed`,
  `CommerceApiTlsCertificateExpiring` (< 14 dias) e
  `CommerceApiTlsCertificateCritical` (< 3 dias), com NetworkPolicy dedicada e
  runbooks.
- **Alertas LogQL**: Loki com ruler local (`/etc/loki/rules`, tenant `fake`,
  ring em memória, WAL em `/loki` e envio ao Alertmanager) e ConfigMap
  `loki-rules` com alertas para `worker_batch_failed`,
  `unhandled_exception`, erros de payment provider/cancel/refund,
  `refresh_token_reuse_detected` e excesso de `outbox_delivery_failed`; egress
  de DNS/Alertmanager liberado na NetworkPolicy.
- **E2E em container**: job `e2e` no CI constrói a imagem, sobe a API com
  Postgres/Redis, semeia usuários e executa `scripts/e2e_smoke.py` cobrindo
  health/catálogo, admin/product, carrinho, checkout idempotente, webhook
  fake assinado/duplicado, refund total, rotação/reuso de refresh, `/metrics`
  e logout; logs do container são anexados em falha.
- **Tipagem e matriz Python**: `mypy` passa a cobrir `app scripts tests` (sete
  erros corrigidos) no Makefile, pre-commit e CI; novo job `quality-313` roda
  lint/tipos/migrações/testes completos em Python 3.13 mantendo o check
  obrigatório `quality` em 3.12.
- **Testes e cobertura**: testes de propriedade com Hypothesis
  (`tests/test_properties.py`) para quantização de estoque, descontos,
  reembolsos e bounds de schemas; gate de cobertura elevado para 90% (medição
  local ~94,5%).
- **DAST**: ZAP baseline sem `-I` (warnings falham), configuração revisada em
  `.zap/rules.tsv` (apenas `10049 Non-Storable Content` ignorado porque a API
  usa `Cache-Control: no-store` intencionalmente) e novo header
  `Cross-Origin-Resource-Policy: same-origin`.
- **Restore drill físico no CI**: workflow semanal usa imagem
  `commerce-postgres:16-local` e `scripts/ci_pgbackrest_drill.sh` para
  executar `stanza-create`, `check`, `backup --type=full`, derrubar a origem e
  restaurar em volume/container novos, validando `alembic_version` e contagem
  de todas as tabelas; o antigo drill lógico `ci_restore_drill.sh` foi removido.

### Governança open source

- Projeto licenciado sob **Apache-2.0** (`LICENSE`), com metadados SPDX,
  classificadores e URLs no `pyproject.toml` e rodapé do README atualizado
  (inclui badges de CI, licença, Python e imagem no GHCR).
- Documentos de comunidade na raiz: política de divulgação responsável
  (`SECURITY.md`), guia de contribuição (`CONTRIBUTING.md`) e código de conduta
  (`CODE_OF_CONDUCT.md`), além de templates de issue/PR em `.github/`.
- Paridade local/CI: `.pre-commit-config.yaml` (hooks de higiene, `ruff`,
  `ruff format` e `mypy`), `make pre-commit`, `make rules-check` e `make ci`;
  job `quality` executa `pre-commit run --all-files`.

### Supply chain e releases

- GitHub Actions fixadas por commit SHA (com comentário da tag); Dependabot
  agrupa atualizações de `github-actions` e também atualiza hooks de
  `pre-commit`.
- Imagem publicada com `provenance: true` e `sbom: true` do BuildKit, SBOM
  CycloneDX gerado pelo Trivy, assinatura cosign keyless do **digest** e
  atestação cosign do SBOM (`cosign attest --type cyclonedx`).
- Novo job `release`: em tags `v*`, `scripts/release_notes.py` valida que a tag
  corresponde a `project.version` e que há seção no `CHANGELOG.md`, cria o
  GitHub Release e anexa o `sbom.cdx.json`.
- Promoção por digest: `deploy.yml` resolve `image_tag` para o digest no
  registry, verifica assinatura e atestação SBOM antes de fixar
  `newName` + `digest` no overlay Kustomize (não apenas a tag).

### Kubernetes: HA, isolamento e governança de recursos

- Worker promovido a 2 réplicas com rolling update sem indisponibilidade,
  probes em `:9100/metrics`, `topologySpreadConstraints`, PDB
  (`minAvailable: 1`), HPA (2–10) e `PriorityClass commerce-api-critical`
  aplicada também à API, migração, cleanup, PgBouncer e Postgres/Redis locais.
- Pod Security Admission: namespaces `commerce` e `mail` em `restricted`
  (Postgres/Redis locais e Mailpit endurecidos com seccomp `RuntimeDefault`,
  non-root, `drop: ["ALL"]` e rootfs read-only onde aplicável);
  `observability` usa `enforce: privileged` + `audit/warn: restricted`,
  documentando a exceção do Promtail (`hostPath` `/var/log/pods` como root)
  enquanto os demais workloads permanecem conformes com `restricted`.
- `ResourceQuota` e `LimitRange` em `commerce`, `observability` e `mail`;
  o AppProject do Argo CD deixa de bloquear `ResourceQuota` e passa a permitir
  `PriorityClass` (cluster-scoped).
- NetworkPolicies: default-deny com regras explícitas por componente em
  `observability` (Prometheus, Alertmanager, Grafana, kube-state-metrics,
  OTel Collector, Tempo, Loki e Promtail), `mail` aceitando apenas SMTP
  (`1025`) do commerce/Alertmanager e Postgres/Redis locais aceitando apenas
  os pods da aplicação.
- Grafana passa a usar o PVC `grafana-data` (5 Gi) já no platform base; o
  overlay `observability-production` mantém PVCs para Prometheus, Tempo, Loki
  e Alertmanager, mantendo a retenção estendida.
- Ingress da API e do Grafana com HSTS (`preload`), rate limit/burst/conexões
  e headers de segurança (`X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy`), além do bloqueio de `/metrics` na API.
- `scripts/local-cluster.sh` preserva labels de namespace ao criar/atualizar
  secrets e mostra PVCs/NetworkPolicies no status.

### Observabilidade

- Ingress `grafana.localhost` adicionado ao platform local, com TLS
  self-signed `observability/grafana-tls` criado de forma idempotente por
  `scripts/local-cluster.sh`; overlay de produção troca o host para o
  placeholder `grafana.your-domain.com`. Endpoints documentados em
  `docs/OBSERVABILITY.md` e `docs/DEPLOYMENT.md`. O dashboard provisionado
  `Commerce API` vira a home do Grafana via
  `GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH`, evitando a tela inicial vazia.

### Repositório público e governança

- Repositório `TiagoELR/commerce-api` tornado público sem segredos reais no
  conteúdo ou histórico (`.env`/kubeconfigs ignorados, apenas placeholders nos
  exemplos; credenciais via GitHub Environments/Secrets ou Kubernetes Secret).
- Branch protection ativa em `main` com checks obrigatórios (`quality`,
  `supply-chain`, `manifests`, `container`, `sast`, `openapi`, `dast`),
  histórico linear, bloqueio de force-push/deleção e Environments
  `staging`/`production` restritos à `main` com aprovação manual.

### Pagamentos 100% open source

- Adapter Stripe removido e substituído pelo adapter HTTP **Hyperswitch**
  (Apache-2.0, self-hostable) em `app/payments/hyperswitch.py`, registrado
  como plugin `hyperswitch`: criação/cancelamento de pagamentos, refunds com
  `refund_id` idempotente, assinatura `X-Webhook-Signature-512` (HMAC-SHA512),
  normalização de eventos e `IGNORED` confirmado com 2xx sem exigir pedido.
- Produção passa a usar `PAYMENT_PROVIDER=hyperswitch` com `api_key` e
  `api_base` HTTPS em `PAYMENT_PROVIDER_OPTIONS`; guardrails, exemplos de
  Secret, validação de manifests, OpenAPI/docs e ADR 0008 atualizados.
- Testes de contrato HTTP, erros, assinatura, eventos e fluxo e2e
  checkout → webhook → reembolso migrados para `tests/test_hyperswitch_provider.py`.

### Correções de prontidão (Fase 4)

- Probes desacoplados do `Host`/`ALLOWED_HOSTS`: `HealthExemptTrustedHostMiddleware`
  isenta apenas `/health/live` e `/health/ready` da validação de host, e os
  probes do Deployment base deixam de enviar `Host: api.example.com` fixo
  (removido o patch local `patch-deployment.yaml`). Rotas de API continuam
  rejeitando hosts não permitidos.
- Validação de ConfigMaps renderizados: `scripts/validate_manifest_config.py`
  e `make k8s-config-check` renderizam os overlays `local`, `staging` e
  `production` com kustomize e alimentam `Settings` com segredos sintéticos,
  falhando se o startup da API fosse recusado. O job `quality` do CI instala
  kustomize e executa essa validação.
- Overlays corrigidos: local passa a `ENVIRONMENT=local` (sem acionar
  guardrails de staging com console/CORS HTTP/`ALLOWED_HOSTS=*`); produção
  define `ALLOWED_HOSTS`/`CORS_ORIGINS`/`FRONTEND_URL` alinhados ao ingress e
  `PAYMENT_PROVIDER=hyperswitch` (com `PAYMENT_PROVIDER_OPTIONS` ativo no
  `secret.example.yaml`); staging ganha PDB `minAvailable: 1`.
- Backup: pgBackRest com retenção de WAL limitada
  (`repo1-retention-archive=2|4`, tipo `full`) e opções S3 de produção
  corrigidas (`repo1-cipher-type=aes-256-cbc`, `repo1-s3-uri-style=host`).
  O drill físico do CI (`pgBackRest`) executa backup/restore completo e valida
  `alembic_version` e as contagens de todas as tabelas.
- Observabilidade: Loki com `retention_enabled: true`; Alertmanager local com
  `inhibit_rules` (`CommerceApiDown` suprime `CommerceApiPodNotReady`);
  exemplo de produção do PagerDuty usa `routing_key_file`; novos alertas
  `CommerceApiPodNotReady`, `CommerceWorkerDown` e o grupo
  `commerce-api.backup` (`CommerceBackupJobFailed`, `CommerceBackupFullStale`,
  `CommerceBackupDiffStale`) com runbooks em `docs/RUNBOOKS.md`.
- Workflows endurecidos: `deploy.yml` expõe segredos do Argo CD via `env`
  (sem `secrets` em `if`), usa `--server/--auth-token/--grpc-web`, avisa
  quando o Argo não está configurado e usa a branch default do repositório;
  `ci.yml`/`load-smoke.yml`/`restore-drill.yml` usam
  `persist-credentials: false`, o job `dast` e o `load-smoke` rodam com
  `ENVIRONMENT=local`, e load-smoke/restore-drill ganharam `concurrency`.
  Actions referenciadas em refs válidas e atualizadas (`checkout@v7`,
  `upload-artifact@v7`, `setup-uv@v10.4.2`, `trivy-action@v0.36.0`,
  `dependency-review-action@v5.0.1`, `cosign-installer@v4.1.4` e actions
  Docker nas majors atuais); Dependabot atualizado para `uv` `0.14.0`
  (alinhado à imagem do `Dockerfile`) e para o grupo de dependências Python.
- SAST: Semgrep atualizado para `1.190.0` e executado em Python 3.12 no CI
  (o runner passou a usar Python 3.14, incompatível com a versão anterior);
  falso positivo do identificador de cache de API key suprimido com
  justificativa no código.
- Supply chain: manifests de observabilidade (Grafana, Loki, Tempo) passam a
  usar `readOnlyRootFilesystem: true` com volume `/tmp` dedicado; Promtail,
  metrics-server e ingress-nginx recebem `securityContext` em nível de pod.
  Exceções aceitas do scan Trivy ficam documentadas por arquivo/check em
  `.trivyignore.yaml` e o bootstrap local recria os Jobs imutáveis do
  ingress-nginx antes do apply.
- Dependency Review só roda em repositórios públicos (a API exige GitHub
  Advanced Security em repositórios privados); em repositórios privados o job
  registra o aviso e mantém `pip-audit` e Trivy como cobertura de dependências.
- Documentação (`DEPLOYMENT`, `BACKUP`, `OBSERVABILITY`, `RUNBOOKS`,
  `DELIVERY`, `GITOPS`, `SECURITY`, `SLO`, `CHANGE_MANAGEMENT`) e README
  atualizados.
- Repositório publicado em `TiagoELR/commerce-api`: `CODEOWNERS`, GitOps
  (`repoURL`), overlays, Kyverno, runbooks do Prometheus e docs apontam para o
  owner/repositório reais; imagens GHCR usam `ghcr.io/tiagoelr/commerce-api` e
  o CI/promoção normalizam `github.repository` para minúsculas antes de
  publicar, verificar e fixar a tag.

### Correções de prontidão (Fase 3)

- Checkout idempotente atômico: a resposta de replay (`201` + corpo, incluindo
  `payment_client_secret`) é gravada no `idempotency_keys` na **mesma
  transação** do pedido/estoque/cupom (um único commit), eliminando o risco de
  claim commitado sem pedido ou de replay vazio; `Idempotency-Key` é
  normalizada com `strip()`. Claims em andamento sem resposta mais antigas que
  `IDEMPOTENCY_IN_PROGRESS_TIMEOUT_SECONDS` (padrão 120 s) são recuperadas por
  `DELETE` condicional (`response_body IS NULL AND created_at < cutoff`) e
  reivindicadas novamente; claims frescas em andamento retornam `409
  IDEMPOTENCY_REQUEST_IN_PROGRESS`.
- Outbox: correção do lease de mensagens em `processing` — o cutoff passa a ser
  o instante atual (o prazo já fica em `available_at`), sem esperar 2x o
  visibility timeout. Mensagens presas cujo `attempts >= max_attempts` viram
  dead-letter (`failed`, `processed_at`, `last_error`) em vez de reciclar
  indefinidamente (poison pill). O retry administrativo de dead-letter usa
  `SELECT ... FOR UPDATE`, e `requeue` não commita internamente: a mudança de
  estado e a auditoria `outbox.requeued` são atômicas no mesmo commit.
- PostgreSQL/PgBouncer: novos settings `DB_PREPARED_STATEMENT_CACHE_SIZE`
  (padrão 100; `0` no overlay de produção atrás de PgBouncer transaction
  pooling, desativando os caches do SQLAlchemy e do asyncpg) e timeouts
  opcionais de sessão `DB_STATEMENT_TIMEOUT_MS`, `DB_LOCK_TIMEOUT_MS` e
  `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` (`0` desabilita). O manifest do PgBouncer
  define `MAX_PREPARED_STATEMENTS=0`, `IGNORE_STARTUP_PARAMETERS=extra_float_digits`
  e volumes `emptyDir` graváveis para `/etc/pgbouncer` e `/tmp`, mantendo o
  root filesystem read-only.
- Índices e migração `e5b8c3f1a7d2`: índices para retenção/lookups
  (`idempotency_keys.created_at`, `expires_at` em tokens, `outbox_messages
  (status, created_at)`, `payment_events.processed_at`, `carts (status,
  updated_at|created_at)`, `orders (created_at|status, created_at)`,
  `refunds (order_id, status)`), GIN em `webhook_endpoints.events` e unicidade
  parcial `uq_orders_payment_reference` (`WHERE payment_reference IS NOT NULL`)
  substituindo o índice não único.
- Retenção em lotes: `cleanup` apaga em batches configuráveis
  (`CLEANUP_BATCH_SIZE`, padrão 1000, commit por lote) e ganhou novas purges
  para `payment_events` (`CLEANUP_PAYMENT_EVENTS_DAYS`, 90 dias),
  `audit_logs` (`CLEANUP_AUDIT_LOGS_DAYS`, 365 dias) e `api_keys` expiradas ou
  revogadas (`CLEANUP_API_KEYS_DAYS`, 180 dias), além das existentes; todos os
  `CLEANUP_*_DAYS`/`CLEANUP_BATCH_SIZE` são validados positivos no startup.
  ConfigMaps, `.env.example` e o CronJob de limpeza foram atualizados.
- Testes, `.env.example`, ConfigMaps e documentação (`ARCHITECTURE`,
  `DEPLOYMENT`, `SECURITY`, `RUNBOOKS`, `API_GOVERNANCE`, `ERRORS`) atualizados.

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
- Workflows `restore-drill` (backup/restore físico pgBackRest semanal) e
  `load-smoke` (k6 com thresholds SLO), além de SAST (Bandit/Semgrep) e DAST
  (ZAP baseline) no CI.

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
