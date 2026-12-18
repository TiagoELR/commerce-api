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
- `decode_token` lê o `kid` não verificado, busca a chave no keyring e valida
  assinatura/claims; tokens legados sem `kid` continuam aceitos com
  `SECRET_KEY` até expirarem.
- Em produção, todas as chaves precisam ter ≥ 32 caracteres e o `kid` ativo
  precisa existir no keyring.
- Segredos são entregues via Secret/External Secrets; exemplos em
  `deploy/k8s/examples/external-secret.yaml`.

## Consequências

- Rotação sem downtime: adicione a nova chave, mude `JWT_ACTIVE_KID`, aguarde
  o TTL máximo (access + refresh) e remova a chave antiga.
- Em incidente de vazamento, remova a chave comprometida imediatamente (invalida
  tokens assinados por ela) e revogue refresh tokens conforme necessário.
- `kid` desconhecido resulta em 401 `INVALID_TOKEN`.
