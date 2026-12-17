# Segurança

## Senhas

- Argon2id: `time_cost=3`, `memory_cost=64 MiB`, `parallelism=4`.
- Política mínima: 12 caracteres, maiúscula, minúscula e dígito.
- Rehash automático no login quando os parâmetros evoluem.
- Comparação de senha usa hash dummy quando o e-mail não existe, equalizando o
  tempo de resposta e reduzindo enumeração de contas.
- Reset e verificação usam tokens opacos de 32 bytes; apenas o SHA-256 é
  persistido, com uso único e expiração.
- `resend-verification` é público e responde 202 de forma neutra para contas
  inexistentes, já verificadas ou inativas; reenvios invalidam tokens de
  verificação pendentes anteriores.

## Tokens

| Token | Formato | TTL | Revogação |
|---|---|---|---|
| Access | JWT HS256 | 15 min | denylist por `jti` no Redis |
| Refresh | opaco (48 bytes) | 30 dias | hash no Postgres, rotação por família |
| Verificação | opaco | 24 h | uso único |
| Reset | opaco | 30 min | uso único + revoga sessões |

- Rotação de refresh com **reuse detection**: reutilização revoga a família.
- Logout revoga a família e denylista o access até expirar.
- Troca/reset de senha revoga todos os refresh tokens.
- JWT valida algoritmo, `iss`, `aud`, `exp`, `iat`, `sub`, `jti` e `type`.

## Superfície HTTP

- CORS restrito por origem explícita; credenciais permitidas apenas para as
  origens configuradas.
- `TrustedHostMiddleware` com hosts explícitos em produção.
- Headers: `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`,
  `Content-Security-Policy`, `Cache-Control: no-store` e HSTS em produção.
- Rate limit por IP: login 10/min, cadastro 5/5min, recuperação 5/5min, refresh
  30/min. Falha aberta se o Redis cair (logs de warning). Atrás do ingress,
  `FORWARDED_ALLOW_IPS` deve listar apenas os IPs confiáveis do proxy; nunca use
  `*` em produção.
- Testes de carga usam `X-Forwarded-For` com IPs sintéticos da faixa RFC 2544
  apenas em ambientes locais/staging com proxy confiável; isso não desativa o
  rate limit e não deve ser replicado em produção ([LOAD_TESTING.md](LOAD_TESTING.md)).
- Payloads limitados por Pydantic (`max_length`, faixas numéricas) e timeout de
  proxy no ingress.
- Erros não expõem stack trace; respostas seguem RFC 9457 com `request_id`.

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

- `SECRET_KEY` mínimo de 32 caracteres; a aplicação recusa iniciar em produção
  com valor padrão, debug ligado, hosts wildcard, CORS vazio, `EMAIL_BACKEND`
  diferente de `smtp` ou `SMTP_HOST` vazio.
- Segredos vêm de variáveis de ambiente/Secret Manager, nunca do repositório.
- `.env` está no `.gitignore`; `secret.example.yaml` é apenas template.
- Imagem roda como UID 1001, root filesystem read-only, sem capabilities.

## Dependências e supply chain

- `uv.lock` fixa todas as versões com hashes (instalação `--require-hashes`).
- CI roda `pip-audit` (dependências) e Trivy (repositório e imagem), gera SBOM
  CycloneDX e assina a imagem com cosign em `main`/tags.
- Dependabot atualiza `uv.lock`, imagens e GitHub Actions semanalmente.
- Gate de cobertura de 70% no CI.

## Dados pessoais (LGPD)

- Colete o mínimo: e-mail, nome, endereço de entrega.
- Endereços são copiados para o pedido como snapshot imutável.
- Logs não registram senhas, tokens ou corpos de requisição autenticada.
- Defina política de retenção para pedidos e logs; suporte a exclusão/anonimização
  do usuário deve preservar obrigações fiscais.
- Backup criptografado e acesso auditado.

## Checklist antes do go-live

Os itens abaixo exigem validação no ambiente real (staging/produção). O que pode
ser verificado localmente já está coberto pelos testes automatizados: validação
de configuração de produção, docs desabilitados e HSTS em produção, uso de
`EMAIL_BACKEND=smtp` com `SMTP_HOST` obrigatório, bloqueio de `/metrics` no
Ingress, geração de links de e-mail e protocolo SMTP (starttls/login).

- [ ] `SECRET_KEY`, webhook secret e credenciais rotacionados e fora do Git
- [ ] TLS terminando no ingress e HSTS ativo
- [ ] `/docs` e `/metrics` inacessíveis publicamente
- [ ] CORS e `ALLOWED_HOSTS` explícitos
- [ ] Rate limit validado atrás do ingress (`FORWARDED_ALLOW_IPS` correto)
- [ ] E-mail transacional real (SMTP) testado
- [ ] Backup PITR + restore testado
- [ ] Alertas de 5xx, latência, saturação de conexões e falha de migração
- [ ] Scan de imagem e dependências sem críticos
- [ ] Teste de carga no checkout (lock de estoque) e no login (Argon2) em staging
  com réplicas e limites de produção (cenários em [LOAD_TESTING.md](LOAD_TESTING.md))
