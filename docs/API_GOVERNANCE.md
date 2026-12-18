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
- Autenticação: `Authorization: Bearer <access>`; refresh tokens opacos;
  endpoints admin exigem papel `admin` e, com `ADMIN_MFA_REQUIRED=true`, MFA
  TOTP ativo.

## Evolução planejada

Itens de roadmap para a superfície B2B/plataforma, ainda não implementados:

- **API keys B2B**: chaves com prefixo identificável, hash persistido,
  escopos, expiração/revogação, rotação e rate limit por chave; autenticação
  alternativa via header dedicado em endpoints selecionados.
- **Webhooks de saída assinados**: assinaturas de eventos de pedido/pagamento
  com HMAC, retry/backoff via outbox transacional, dead-letter e replay
  administrativo.
- **`Deprecation`/`Sunset` automáticos**: middleware baseado em metadados da
  rota, com testes de contrato.

Elas seguem a política de versionamento acima e entram em `v1` de forma aditiva
quando implementadas.
