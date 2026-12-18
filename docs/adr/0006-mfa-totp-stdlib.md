# ADR 0006 — MFA TOTP e captcha opcional com stdlib

## Contexto

A auditoria pedia MFA para administradores, proteção contra bots e
rastreabilidade de ações administrativas. Adicionar dependências obrigatórias
(por exemplo, `pyotp` e SDKs de captcha) aumentaria a superfície de supply
chain para funcionalidades pequenas e bem definidas.

## Decisão

- **TOTP (RFC 6238)** implementado com `hmac`/`hashlib`/`base64` da stdlib em
  `app/core/mfa.py`, janela de tolerância ±1 período (30 s, 6 dígitos SHA-1),
  segredo Base32 de 20 bytes e validação em tempo constante. Testado contra os
  vetores RFC 6238.
- Fluxo: `POST /auth/mfa/setup` gera segredo/URI `otpauth://`; `POST
  /auth/mfa/enable` confirma código; login exige `otp` quando MFA está ativo
  (401 `INVALID_MFA_CODE`); `POST /auth/mfa/disable` exige senha + código.
- `ADMIN_MFA_REQUIRED=true` (produção/staging) bloqueia endpoints admin sem MFA
  com 403 `MFA_REQUIRED`.
- **Captcha opcional** (`CAPTCHA_PROVIDER=none|turnstile|hcaptcha`,
  `CAPTCHA_SECRET`) validado em `register`/`login` via HTTP form
  (`app/core/captcha.py`); falha de rede retorna 503 `CAPTCHA_UNAVAILABLE`
  (fail-closed) e token inválido 400 `CAPTCHA_FAILED`.
- **Auditoria** (`audit_logs`) registra mutações administrativas, retry de
  dead-letter e exclusão de conta, com `actor_id`, ação, recurso, IP e detalhes;
  consulta em `GET /admin/audit-logs` (filtros por ação/recurso).

## Consequências

- Sem novas dependências obrigatórias para MFA; backup/recuperação do
  autenticador é responsabilidade do usuário (disable exige senha + código, ou
  suporte administrativo).
- Captcha permanece desligado por padrão (local/testes) e exige segredo quando
  habilitado; o endpoint de verificação precisa de egress para o provedor.
- MFA protege login e endpoints admin, mas não substitui rate limit/segredo
  forte; códigos TOTP não são de uso único (janela de 30 s), aceitável dentro
  do modelo de risco atual.
