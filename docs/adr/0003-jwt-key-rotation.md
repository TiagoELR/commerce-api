# ADR 0003 — Rotação de chaves JWT via `kid`

## Contexto

Rotacionar `SECRET_KEY` sem downtime exigia forçar todos os usuários a relogar
ou aceitar tokens inválidos. Um único segredo estático também dificulta
resposta a incidentes de vazamento.

## Decisão

- `Settings.jwt_keys` (`JWT_KEYS`) é um mapa JSON `{"kid": "secret"}` e
  `JWT_ACTIVE_KID` seleciona a chave de assinatura; sem `JWT_KEYS`, usa-se
  `SECRET_KEY` com `kid` `v1`.
- Tokens novos carregam o header `kid` (PyJWT `headers={"kid": ...}`).
- `decode_token` exige o header `kid` (presente e conhecido no keyring) e
  valida assinatura/claims; tokens sem `kid` são rejeitados com
  `401 INVALID_TOKEN` (não há fallback para `SECRET_KEY`).
- Em produção, todas as chaves precisam ter ≥ 32 caracteres e o `kid` ativo
  precisa existir no keyring.
- Segredos são entregues via Secret/External Secrets; exemplos em
  `deploy/k8s/examples/external-secret.yaml`.

## Consequências

- Rotação sem downtime: adicione a nova chave, mude `JWT_ACTIVE_KID`, aguarde
  o TTL máximo (access + refresh) e remova a chave antiga.
- Em incidente de vazamento, remova a chave comprometida imediatamente (invalida
  tokens assinados por ela) e revogue refresh tokens conforme necessário.
- `kid` ausente ou desconhecido resulta em 401 `INVALID_TOKEN`.
- Tokens de acesso também carregam `sv` (`users.session_version`); troca/reset
  de senha incrementa a versão e revoga access tokens imediatamente
  (`401 TOKEN_REVOKED`), sem depender do TTL curto ou do Redis.
