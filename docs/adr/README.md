# Registros de decisão de arquitetura (ADRs)

Formato: contexto, decisão, consequências. ADRs são imutáveis após aceitos;
mudanças relevantes geram um novo ADR que supersede o anterior.

| ADR | Título | Status |
|---|---|---|
| [0001](0001-payment-provider-agnostic.md) | Provedor de pagamento agnóstico com plugin `fake` de referência | Aceito |
| [0002](0002-transactional-outbox.md) | Outbox transacional para efeitos assíncronos | Aceito |
| [0003](0003-jwt-key-rotation.md) | Rotação de chaves JWT via `kid` e `JWT_KEYS` | Aceito |
| [0004](0004-observability-stack.md) | Stack de observabilidade open source com OTLP/Prometheus | Aceito |
| [0005](0005-gitops-argocd.md) | Entrega GitOps com Argo CD, promoção assinada e rollback | Aceito |
| [0006](0006-mfa-totp-stdlib.md) | MFA TOTP e captcha opcional sem dependência obrigatória | Aceito |
| [0007](0007-stripe-adapter-and-refunds.md) | Adapter Stripe via HTTP e ciclo de vida de reembolsos (supersede o adiamento do P0.1) | Substituído por 0008 |
| [0008](0008-hyperswitch-adapter.md) | Adapter Hyperswitch open source substitui Stripe | Aceito |
