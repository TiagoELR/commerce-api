# Segurança

## Senhas

- Argon2id: `time_cost=3`, `memory_cost=64 MiB`, `parallelism=4`.
- Política mínima: 12 caracteres, maiúscula, minúscula e dígito.
- Rehash automático no login quando os parâmetros evoluem.
- Comparação de senha usa hash dummy quando o e-mail não existe, equalizando o
  tempo de resposta e reduzindo enumeração de contas.
- Reset e verificação usam tokens opacos de 32 bytes; apenas o SHA-256 é
  persistido, com uso único atômico (`SELECT ... FOR UPDATE`) e expiração.
- `resend-verification` é público e responde 202 de forma neutra para contas
  inexistentes, já verificadas ou inativas; reenvios invalidam tokens de
  verificação pendentes anteriores.
- `forgot-password` também invalida tokens de reset pendentes anteriores; o
  consumo de token de reset/verificação é serializado e só uma requisição
  concorrente vence.

## Tokens

| Token | Formato | TTL | Revogação |
|---|---|---|---|
| Access | JWT HS256/HS512 com `kid` e `sv` | 15 min | denylist por `jti` no Redis + `session_version` |
| Refresh | opaco (48 bytes) | 30 dias | hash no Postgres, rotação por família |
| Verificação | opaco | 24 h | uso único atômico |
| Reset | opaco | 30 min | uso único atômico + revoga sessões |

- Rotação de refresh com **reuse detection**: reutilização revoga a família.
- Logout revoga a família e denylista o access até expirar.
- Troca/reset de senha revoga todos os refresh tokens, incrementa
  `users.session_version` (invalidando imediatamente todos os access tokens
  via claim `sv`) e invalida reset tokens pendentes. API keys continuam sendo
  consultadas no banco a cada requisição, então revogação é imediata.
- JWT valida algoritmo, `iss`, `aud`, `exp`, `iat`, `sub`, `jti`, `type` e
  `sv`; `kid` é obrigatório.
- **Rotação de chaves**: `JWT_KEYS` (`{"kid":"secret"}`) + `JWT_ACTIVE_KID`
  assinam novos tokens com header `kid`; chaves antigas continuam aceitas para
  verificação. Tokens sem `kid` são rejeitados. Em produção todas as chaves
  exigem ≥ 32 caracteres. Procedimento: adicionar chave nova, trocar
  `JWT_ACTIVE_KID`, aguardar expiração dos tokens, remover chave antiga; em
  vazamento, remova a chave comprometida imediatamente.
- Lockout por conta no login: e-mail normalizado (hash SHA-256 na chave Redis)
  acumula falhas de senha/MFA; ao atingir `LOGIN_MAX_FAILED_ATTEMPTS` (padrão
  5) na janela `LOGIN_LOCKOUT_SECONDS` (padrão 900 s) novas tentativas recebem
  `429 RATE_LIMITED` com `Retry-After`, exista ou não a conta. Login bem-sucedido
  zera o contador; Redis indisponível falha fechado (`503
  RATE_LIMIT_UNAVAILABLE`).

## Guardrails de configuração (staging e produção)

- `ENVIRONMENT=staging|production` aplica as mesmas validações fail-closed no
  startup: `SECRET_KEY` e `PAYMENT_WEBHOOK_SECRET` sem defaults e com ≥32
  caracteres, chaves JWT ≥32, `DEBUG=false`, `ALLOWED_HOSTS` explícito,
  `CORS_ORIGINS` não vazio, sem wildcard e apenas HTTPS, `EMAIL_BACKEND=smtp`
  com `SMTP_HOST`, `EMAIL_DELIVERY=outbox`, `RATE_LIMIT_ENABLED=true` e
  `ADMIN_MFA_REQUIRED=true`.
- Em produção `PAYMENT_PROVIDER=fake` é rejeitado. Com `hyperswitch`, o startup
  exige `api_key` e `api_base` HTTPS em `PAYMENT_PROVIDER_OPTIONS`.
- Webhooks de pagamento só são aceitos no endpoint do provider configurado,
  validam valor/moeda do pedido e não marcam eventos órfãos como processados.
- Os ConfigMaps renderizados dos overlays `local`, `staging` e `production` são
  validados no CI e localmente (`scripts/validate_manifest_config.py` /
  `make k8s-config-check`): o comando falha se alguma configuração pudesse
  iniciar fora dos guardrails ou se `ALLOWED_HOSTS`/CORS/`FRONTEND_URL` de
  produção divergirem do domínio esperado.

## API keys B2B

- Formato `cmk_<live|test>_<10 hex>_<secret>`; `live` apenas em produção. A
  chave completa tem ~240 bits de entropia e é armazenada **somente** como
  SHA-256 (`api_keys.key_hash`), com prefixo público para identificação em
  listagens/auditoria. A chave crua aparece só uma vez na criação/rotação.
- Escopos explícitos por menor privilégio (`orders:read|write`,
  `cart:read|write`, `addresses:read|write`, `payments:read`), validados a cada
  requisição; `X-API-Key` só é aceito em endpoints selecionados. Gestão de
  chaves, perfil, senha/MFA, logout e endpoints admin exigem JWT (admins também
  sujeitos a `ADMIN_MFA_REQUIRED`).
- Expiração obrigatória (padrão 90 dias, máximo 365 via
  `API_KEY_DEFAULT_TTL_DAYS`/`API_KEY_MAX_TTL_DAYS`), revogação imediata,
  rotação atômica (`revoked_reason=rotated`), `last_used_at` (escrita limitada a
  1/min) e revogação em massa na exclusão de conta (`account_deleted`).
- Rate limit por chave `120/60s`, indexado pelo hash SHA-256 (nunca pela chave
  crua), fail-closed se o Redis cair; checkout também usa a identidade da chave.
- Eventos `api_key.created`, `api_key.rotated` e `api_key.revoked` são
  auditados sem expor segredo/hash. CORS permite explicitamente `X-API-Key`.

## Webhooks de saída

- Endpoints por usuário (`webhook_endpoints`) gerenciados apenas por JWT; o
  segredo de assinatura (`whsec_...`) é exibido uma única vez na criação ou
  rotação e nunca em listagens, logs ou auditoria (`webhook_endpoint.*`).
- Validação de URL bloqueia esquemas fora de `http`/`https`, credenciais na
  URL, `localhost` e IPs privados/loopback/link-local/reservados/multicast por
  padrão (mitigação de SSRF); `WEBHOOK_ALLOW_PRIVATE_NETWORKS=true` é apenas
  para local/teste e HTTPS é obrigatório em produção. O hostname é resolvido no
  cadastro/edição e **novamente a cada entrega**, bloqueando se qualquer
  resposta DNS cair em faixa privada (DNS rebinding), e a conexão é fixada no
  IP validado preservando `Host` e SNI/certificado originais. O worker não
  segue redirects; restrinja também os CIDRs de egress no cluster.
- Entrega assinada com HMAC-SHA256 em tempo constante no consumidor:
  `sha256=HMAC(secret, "<timestamp>.<raw body>")` nos headers
  `X-Webhook-Id/Event/Timestamp/Signature`; timeout configurável, retry com
  backoff, dead-letter e replay administrativo auditado. Segredo nunca é
  enviado no corpo; exclusão de conta remove os endpoints.
- Cadastro de webhook por API key B2B não é permitido (JWT-only).

## MFA, captcha e auditoria

- MFA TOTP (RFC 6238, 6 dígitos, 30 s, janela ±1) por usuário:
  `POST /auth/mfa/setup` exige `{password}` e, com MFA já ativo, `{code}` atual
  (impede desativar/trocar MFA apenas com access token); `/auth/mfa/enable`
  confirma o novo código e `/auth/mfa/disable` exige senha + código. Login exige
  `otp` com MFA ativo (`401 INVALID_MFA_CODE`). Todo código válido é consumido
  uma única vez: `users.mfa_last_used_step` é atualizado atomicamente e códigos
  do mesmo time-step (ou anteriores) são rejeitados (anti-replay).
- `ADMIN_MFA_REQUIRED=true` (staging/produção) bloqueia endpoints admin de
  usuários sem MFA (`403 MFA_REQUIRED`).
- Captcha opcional em cadastro/login (`CAPTCHA_PROVIDER=turnstile|hcaptcha`,
  `CAPTCHA_SECRET`); token ausente/inválido retorna 400, falha do verificador
  retorna 503 (fail-closed).
- Auditoria administrativa em `audit_logs` (ator, ação, recurso, IP, detalhes,
  data) para mutações de catálogo/cupom/pedido, retry de dead-letter e
  exclusão de conta; consulta paginada em `GET /api/v1/admin/audit-logs`.

## Superfície HTTP

- CORS restrito por origem explícita; credenciais permitidas apenas para as
  origens configuradas.
- `HealthExemptTrustedHostMiddleware` (subclasse de `TrustedHostMiddleware`)
  com hosts explícitos em produção; apenas `GET /health/live` e
  `/health/ready` ficam isentos da validação de `Host` para que probes do
  kubelet usem o IP do pod sem depender de `ALLOWED_HOSTS`. As rotas de API
  continuam rejeitando hosts não listados.
- Headers: `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`,
  `Cross-Origin-Resource-Policy: same-origin`, `Content-Security-Policy`,
  `Cache-Control: no-store` e HSTS em produção. O `Cache-Control: no-store` é
  intencional (respostas de API/erro não podem ser cacheadas) e está
  documentado como `IGNORE` revisado em `.zap/rules.tsv`; warnings novos do
  ZAP baseline falham o CI. Request ID, headers de segurança e limite de corpo
  são middlewares ASGI puros (sem `BaseHTTPMiddleware`), preservando
  contextvars e streaming.
- Corpo de requisição limitado a `MAX_REQUEST_BODY_BYTES` (padrão 1 MiB),
  validado por `Content-Length` e durante corpos chunked/streamed; excessos
  retornam `413 REQUEST_BODY_TOO_LARGE` em `application/problem+json`.
- Rate limit Redis atômico (script Lua `INCR`+`EXPIRE`+`TTL`; fallback
  `MULTI/EXEC` em emuladores): geral 300/60s por IP (fail-open), login 10/60s,
  cadastro 5/300s, recuperação 5/300s, refresh 30/60s, MFA 10/60s por usuário,
  checkout 20/60s por usuário/API key, API keys 120/60s por hash de chave,
  webhooks 120/60s por IP, além do lockout por conta descrito em Tokens. Rotas
  sensíveis (auth/MFA/checkout/API key/lockout) **falham fechadas** quando o
  Redis está indisponível (`503 RATE_LIMIT_UNAVAILABLE` + `Retry-After: 1`);
  webhooks e throttle geral falham abertos (o banco deduplica eventos de
  pagamento). Atrás do ingress,
  `FORWARDED_ALLOW_IPS` lista apenas faixas privadas/confiáveis do proxy
  (padrão do base: `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`; overlay local
  usa `"*"`); nunca use `*` em produção.
- Testes de carga usam `X-Forwarded-For` com IPs sintéticos da faixa RFC 2544
  apenas em ambientes locais/staging com proxy confiável; isso não desativa o
  rate limit e não deve ser replicado em produção ([LOAD_TESTING.md](LOAD_TESTING.md)).
- Payloads limitados por Pydantic (`max_length`, faixas numéricas), limite
  global de corpo HTTP e timeout de proxy no ingress.
- Erros não expõem stack trace; respostas seguem RFC 9457 com `request_id`.
- Logs estruturados passam por processor de redação (senhas, tokens, headers de
  autorização, segredos `whsec_`/`cmk_`, links com `token=`) e o backend de
  e-mail em console registra apenas metadados/tamanho do corpo; violações de
  integridade logam apenas tipo/constraint/sqlstate, sem valores da linha.

## Autorização

- RBAC simples (`customer`, `admin`) aplicado por dependência.
- Toda consulta de pedido/endereço é filtrada por `user_id` (sem IDOR).
- Preços, descontos e totais são sempre calculados no servidor.
- Estoque e cupom são validados sob lock transacional; o lock de produto
  recarrega a linha (`populate_existing`) para nunca decidir com estoque obsoleto.
- Transições de pedido (cliente, admin e webhook) adquirem lock da linha do
  pedido, serializando cancelamento e confirmação de pagamento.

## Webhooks

- Assinatura HMAC-SHA256 obrigatória, comparada em tempo constante.
- Deduplicação atômica por `(provider, event_id)` com `ON CONFLICT DO NOTHING`;
  entregas concorrentes são registradas uma única vez sem erro 500.
- Efeitos colaterais só ocorrem após validação da assinatura.
- Em produção, restrinja a rota de webhook por IP do provedor no ingress/WAF.

## Segredos e configuração

- `SECRET_KEY` mínimo de 32 caracteres e todas as chaves de `JWT_KEYS` também;
  a aplicação recusa iniciar em produção com valor padrão, debug ligado, hosts
  wildcard, CORS vazio, `EMAIL_BACKEND` diferente de `smtp`, `SMTP_HOST` vazio,
  `JWT_ACTIVE_KID` ausente do keyring ou `CAPTCHA_PROVIDER` sem segredo.
- Segredos vêm de variáveis de ambiente/Secret Manager, nunca do repositório.
  Exemplos de integração em `deploy/k8s/examples/external-secret.yaml`
  (External Secrets Operator) e Sealed Secrets; `.env` está no `.gitignore` e
  `secret.example.yaml` é apenas template.
- Imagem roda como UID 1001, root filesystem read-only, sem capabilities.
- Admissão recomendada em produção: Kyverno verificando assinatura cosign
  keyless e restringindo registries (`deploy/k8s/examples/kyverno-verify-images.yaml`),
  cert-manager para TLS e CloudNativePG para PostgreSQL HA.

## Dependências e supply chain

- `uv.lock` fixa todas as versões com hashes (instalação `--require-hashes`).
- CI roda em matriz Python 3.12 e 3.13: `mypy app scripts tests`, testes com
  gate de cobertura de 90% e testes de propriedade com Hypothesis; também roda
  `pip-audit` (dependências), Trivy (repositório e imagem), Bandit (1.8.3),
  Semgrep (1.190.0), actionlint (1.7.12.25) e zizmor (1.33.1, offline) sobre
  os workflows, OWASP ZAP baseline (DAST, com warnings revisados em
  `.zap/rules.tsv`), gera SBOM CycloneDX, valida OpenAPI/breaking changes
  (`oasdiff`), E2E em container (`scripts/e2e_smoke.py`) e assina a imagem com
  cosign keyless em `main`/tags.
- Dependabot atualiza `uv.lock`, imagens e GitHub Actions semanalmente.
- O cache do `uv` fica desabilitado nos jobs do `ci.yml` que geram/publicam
  artefatos (`enable-cache: false`), evitando envenenamento de cache em builds
  de release; o checkout do `deploy.yml` declara `persist-credentials: true`
  explicitamente por precisar empurrar commits de promoção/rollback.
- Gate de cobertura de 90% no CI; `CODEOWNERS` protege workflows, deploy e
  código de auth/config.
- Deploy de produção promove apenas imagem com assinatura cosign e atestação
  SBOM verificadas, fixando o digest no overlay (`.github/workflows/deploy.yml`).

## Kubernetes e cluster

- Pod Security Admission: namespaces `commerce` e `mail` em `restricted`;
  `observability` usa `enforce: privileged` com `audit/warn: restricted` porque
  o DaemonSet `promtail` lê `/var/log/pods` via `hostPath` como root (os demais
  workloads da stack passam em `restricted`, incluindo `blackbox-exporter`,
  `loki` e o ruler). Workloads da aplicação e dependências locais usam
  non-root/seccomp `RuntimeDefault`, capabilities drop ALL,
  `allowPrivilegeEscalation: false` e rootfs read-only quando aplicável.
- `ResourceQuota` + `LimitRange` em `commerce`, `observability` e `mail`
  limitam CPU/memória/pods/PVCs e aplicam defaults/máximos por container;
  `PriorityClass commerce-api-critical` prioriza API/worker/migração/cleanup/
  PgBouncer e dependências locais.
- NetworkPolicies: API/worker aceitam ingress apenas do `ingress-nginx`/
  `observability` nas portas necessárias; `observability` tem default-deny com
  liberações explícitas por componente; `mail` aceita SMTP `1025` somente de
  commerce/Alertmanager; Postgres e Redis locais aceitam apenas pods da
  aplicação.
- Worker com 2+ réplicas, HPA 2–10, PDB `minAvailable: 1`, rolling update sem
  indisponibilidade, probes em `/metrics` e spread por hostname; API com PDB,
  HPA 3–20 (4–30 em produção) e `PriorityClass`.
- Ingress da API e Grafana com TLS/HSTS (`preload`), rate limit/burst/conexões,
  headers de segurança e bloqueio de `/metrics` na API.
- Grafana persiste dados no PVC `grafana-data` (5 Gi) mesmo no platform base.

## Dados pessoais (LGPD)

- Colete o mínimo: e-mail, nome, endereço de entrega.
- Endereços são copiados para o pedido como snapshot imutável.
- Logs não registram senhas, tokens, corpos de e-mail com links ou valores de
  linhas em erros de integridade; há redação defensiva no pipeline structlog.
- **Exclusão/anonimização** via `DELETE /api/v1/users/me` (senha obrigatória):
  e-mail vira `deleted+<id>@deleted.invalid`, nome é anonimizado, senha e MFA
  são invalidados, endereços/carrinho/tokens/webhook endpoints são removidos e
  sessões revogadas;
  pedidos permanecem para obrigações fiscais e a ação é auditada
  (`account.deleted`).
- Retenção administrativa via CronJob `cleanup` em lotes
  (`CLEANUP_BATCH_SIZE`, padrão 1000): tokens expirados e idempotency keys
  (`CLEANUP_*_DAYS`), outbox entregue/morto, `payment_events`
  (`CLEANUP_PAYMENT_EVENTS_DAYS`, 90 dias), `audit_logs`
  (`CLEANUP_AUDIT_LOGS_DAYS`, 365 dias) e API keys expiradas/revogadas
  (`CLEANUP_API_KEYS_DAYS`, 180 dias); defina política para logs/traces e
  backups.
- Backup criptografado e acesso auditado.

## Checklist antes do go-live

Os itens abaixo exigem validação no ambiente real (staging/produção). O que pode
ser verificado localmente já está coberto pelos testes automatizados: validação
de configuração de produção, docs desabilitados e HSTS em produção, uso de
`EMAIL_BACKEND=smtp` com `SMTP_HOST` obrigatório, bloqueio de `/metrics` no
Ingress, geração de links de e-mail e protocolo SMTP (starttls/login).

- [ ] `SECRET_KEY`/`JWT_KEYS`, webhook secret e credenciais rotacionados e fora do Git
- [ ] TLS terminando no ingress (cert-manager) e HSTS ativo
- [ ] `/docs` e `/metrics` inacessíveis publicamente
- [ ] CORS e `ALLOWED_HOSTS` explícitos
- [ ] Rate limit validado atrás do ingress (`FORWARDED_ALLOW_IPS` restrito)
- [ ] `ADMIN_MFA_REQUIRED=true` e MFA configurado para todos os admins
- [ ] Namespaces com PSA (`restricted`; exceção documentada do Promtail),
      `ResourceQuota`/`LimitRange`, NetworkPolicies e HPA/PDB ativos
- [ ] API keys B2B com escopos mínimos, TTL curto e rotação periódica
- [ ] Captcha habilitado se houver exposição pública de cadastro/login
- [ ] External Secrets/Kyverno/cosign ativos e imagens assinadas admitidas
- [ ] E-mail transacional real (SMTP) testado e dead-letter monitorado
- [ ] Webhooks de saída com HTTPS, URLs fora de faixas privadas e replay/dead-letter monitorados
- [ ] Backup PITR + restore testado (drill físico pgBackRest semanal ativo)
- [ ] Alertas de SLO/5xx, latência, pool, webhooks, outbox, migração, probes
      HTTP/TLS e LogQL com runbooks
- [ ] Scan de imagem, dependências, SAST e DAST sem críticos (warnings do ZAP
      revisados em `.zap/rules.tsv`)
- [ ] E2E em container (`scripts/e2e_smoke.py`) verde no CI
- [ ] Teste de carga no checkout (lock de estoque) e no login (Argon2) em staging
  com réplicas e limites de produção (cenários em [LOAD_TESTING.md](LOAD_TESTING.md))
