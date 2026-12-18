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

> Não há endpoints marcados como depreciados nesta versão. A política acima é
> obrigatória para qualquer depreciação futura; a implementação deve usar
> middleware/dependency que injete `Deprecation`, `Sunset` e `Link` sem alterar
> o corpo de erro RFC 9457.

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
- Idempotência: `Idempotency-Key` no checkout; webhooks deduplicados por
  `(provider, event_id)`.
- Autenticação de usuário/sessão: `Authorization: Bearer <access>`; refresh
  tokens opacos; endpoints admin exigem papel `admin` e, com
  `ADMIN_MFA_REQUIRED=true`, MFA TOTP ativo.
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

## Evolução planejada

Itens de roadmap restantes para a superfície B2B/plataforma:

- **Webhooks de saída assinados**: assinaturas de eventos de pedido/pagamento
  com HMAC, retry/backoff via outbox transacional, dead-letter e replay
  administrativo.
- **`Deprecation`/`Sunset` automáticos**: middleware baseado em metadados da
  rota, com testes de contrato.

Eles seguem a política de versionamento acima e entram em `v1` de forma aditiva
quando implementados.
