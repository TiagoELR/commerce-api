# ADR 0007 — Adapter Stripe via HTTP e ciclo de vida de reembolsos

> Status: substituído pelo [ADR 0008](0008-hyperswitch-adapter.md).

## Contexto

O ADR 0001 adiou explicitamente o P0.1: adapter de gateway real e fluxo de
reembolso/`REFUNDED`. O contrato agnóstico (`PaymentProvider`, `ProviderSpec` e
provider `fake`) já existia, mas não havia integração real nem transição de
pedido para `refunded`. Era necessário fechar o fluxo de dinheiro de ponta a
ponta sem acoplar o domínio a um SDK proprietário e mantendo auditoria,
idempotência, eventos de saída e métricas.

## Decisão

- Implementar `StripePaymentProvider` em `app/payments/stripe.py` usando apenas
  `httpx` contra a API HTTP (`/v1/payment_intents` e `/v1/refunds`), registrado
  como plugin `stripe`. Credenciais e `api_base` vêm de
  `PAYMENT_PROVIDER_OPTIONS` (JSON em Secret); ausência/invalidez retorna
  `503 PAYMENT_PROVIDER_NOT_CONFIGURED`.
- Validar webhooks com `Stripe-Signature` (`t=...,v1=...`), HMAC-SHA256 sobre
  `<timestamp>.<payload bruto>`, múltiplas assinaturas, comparação em tempo
  constante e janela configurável (`webhook_tolerance_seconds`, padrão 300 s).
- Normalizar `payment_intent.*`, `refund.created`/`refund.updated` e
  `charge.refunded` (somente total) para os eventos canônicos; carregar
  `amount` e `refund_reference` em eventos de estorno.
- Modelar `refunds` (`pending|succeeded|failed`, valor, moeda, motivo,
  `created_by_id`, unicidade `(provider, reference)`) e acumular reembolsos em
  `orders.refunded_amount`/`refunded_at`. Pedido só muda para `refunded`
  (terminal) quando o total é atingido.
- Expor `POST /api/v1/admin/orders/{id}/refund` (corpo opcional
  `{amount, reason}`) e `GET .../refunds`; bloquear transição direta via PATCH
  (`409 REFUND_ENDPOINT_REQUIRED`). Exigir capacidades `supports_refund` e
  `supports_partial_refund`; chamar o gateway com timeout e `Idempotency-Key`.
- Reconciliar webhooks `REFUNDED` de forma idempotente: casar
  `refund_reference`, ignorar duplicados e valores acima do saldo restante.
- Auditar `order.refunded`, emitir `payment.refunded` e `order.refunded` pelo
  outbox e medir `commerce_payment_refunds_total{provider,result}`.

## Revisão (correções de prontidão — Fase 1)

- `PaymentProvider` ganhou `cancel_payment` (fake e Stripe implementam; cancelar
  pedido pendente propaga o cancelamento e pagamento tardio capturado é
  estornado automaticamente).
- `refunds` ganhou `idempotency_key` (migração `7c4f1e2a9b3d`), header
  `Idempotency-Key` no endpoint admin, reserva `pending` commitada antes do
  gateway (saldo pendente bloqueia novo estorno), validação de
  `RefundResult.amount/currency` e persistência `failed` em
  falha/timeout/rejeição em vez de rollback do registro.
- `PaymentEventType.REFUND_FAILED` (`payment.refund_failed`, e
  `refund.updated` falho no Stripe) reconcilia `pending -> failed`; webhooks
  validam provider configurado, moeda e valor, e órfãos retornam `503` sem
  commit; `PAID -> CANCELLED` foi removido.
- Staging/produção passaram a compartilhar validações fail-closed de secrets,
  CORS HTTPS, MFA admin, outbox de e-mail, rate limit e provider de pagamento.

## Consequências

- O P0.1 deixa de estar adiado: há gateway real via HTTP sem SDK proprietário,
  reembolsos totais/parciais e webhooks de estorno reconciliados.
- O serviço de pedidos continua agnóstico; novos gateways seguem o mesmo
  contrato e expõem capacidades em `GET /api/v1/payments/providers`.
- Testes de sandbox/credenciais reais continuam externos ao repositório; o
  contrato HTTP e a assinatura são cobertos por testes com transporte mock.
- A migração adiciona `refunds` e colunas em `orders` de forma aditiva
  (expand), compatível com rolling updates.
