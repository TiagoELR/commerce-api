# ADR 0008 — Adapter Hyperswitch open source substitui Stripe

## Contexto

O ADR 0007 introduziu um adapter HTTP para o Stripe. Embora o Stripe permita
uso comercial, sua API é proprietária e operada como SaaS; o projeto adota
somente ferramentas open source e precisa permanecer livre de dependências
comerciais, além de poder ser executado integralmente em infraestrutura
própria.

## Decisão

- Remover o adapter `stripe` (`app/payments/stripe.py` e
  `tests/test_stripe_provider.py`) e substituí-lo por um adapter HTTP para o
  [Hyperswitch](https://github.com/juspay/hyperswitch) (licença Apache-2.0,
  self-hostable), registrado como plugin `hyperswitch`.
- Manter o contrato agnóstico de pagamentos e o provider `fake` de referência;
  o novo adapter usa apenas `httpx` e implementa `create_payment`,
  `cancel_payment`, `refund` e `parse_webhook`.
- Usar `PAYMENT_PROVIDER=hyperswitch`, `PAYMENT_PROVIDER_OPTIONS` com
  `api_key` e `api_base` (HTTPS obrigatório em staging/produção) e validação do
  webhook por HMAC-SHA512 no header `X-Webhook-Signature-512`.
- Tratar eventos informacionais/desconhecidos como `IGNORED` e confirmá-los
  com 2xx sem exigir referência de pedido, evitando reentregas por eventos que
  não afetam o ciclo do pedido.
- Atualizar overlays, exemplos de secret, validação de manifests, docs e testes
  para o provider open source; produção continua recusando `fake`.

## Consequências

- O ADR 0007 permanece como registro histórico da implementação original de
  reembolsos e do contrato HTTP, mas o adapter Stripe deixa de existir no
  código.
- A arquitetura passa a ser 100% open source também na camada de pagamentos e
  pode operar com Hyperswitch self-hosted ou uma instância compatível.
- Credenciais e endpoints reais continuam fora do repositório (Secret ou
  gerenciador externo de segredos); o contrato HTTP é coberto por testes com
  transporte mock.
