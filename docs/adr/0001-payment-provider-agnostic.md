# ADR 0001 — Provedor de pagamento agnóstico

## Contexto

O domínio de pedidos não deve depender de um gateway específico. A integração
real (adapter de gateway) e o fluxo de reembolso/`REFUNDED` foram
explicitamente adiados (P0.1); ainda assim o contrato precisa permitir trocar
de provedor sem alterar checkout ou webhooks.

## Decisão

- Interface tipada (`PaymentProvider`) em `app/payments/base.py` com
  `create_intent`, `parse_webhook` e `capabilities`, eventos canônicos
  (`SUCCEEDED`, `FAILED`, `REFUNDED`, `IGNORED`) e `ProviderSpec` registrado em
  `app/payments/registry.py`.
- O provedor `fake` assina webhooks com HMAC-SHA256 e é a referência de testes.
- `create_intent` recebe timeout configurável; falhas viram
  `PAYMENT_PROVIDER_ERROR` (502) com rollback de estoque/cupom/idempotência.
- Capacidades (Pix, refund) são expostas via `GET /api/v1/payments/providers`.
- Webhooks são idempotentes por `(provider, event_id)` e validam assinatura
  antes de qualquer efeito.

## Consequências

- Um gateway real entra implementando o contrato e registrando um `ProviderSpec`,
  sem tocar no serviço de pedidos.
- Operações não suportadas retornam 501 `UNSUPPORTED_PAYMENT_OPERATION`;
  reembolso depende de um adapter que implemente a capacidade e do fluxo de
  estorno (fora de escopo desta entrega).
- Testes de contrato usam o provider `fake`; integração real exige testes de
  sandbox e segredo de webhook próprio.
