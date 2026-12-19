# Pagamentos

A camada de pagamentos é **agnóstica de provedor**: o fluxo de pedidos conhece
apenas o contrato em `app/payments/base.py`. Nenhum SDK externo é obrigatório —
provedores reais entram como plugins. O projeto inclui o provider `fake` de
referência e um adapter Stripe via HTTP (`httpx`).

## Contrato

```python
class PaymentProvider(ABC):
    name: ClassVar[str]
    capabilities: ClassVar[PaymentCapabilities]

    async def create_payment(
        *, order_number, amount, currency, customer_email
    ) -> PaymentIntent: ...
    def parse_webhook(payload: bytes, headers: Mapping[str, str]) -> PaymentEventData: ...
    async def refund(
        *, reference, amount, currency, reason=None, idempotency_key=None
    ) -> RefundResult: ...  # opcional
```

- `PaymentIntent`: `reference` (usada para casar webhooks), `client_secret`,
  `status` e `redirect_url` opcional (checkout hospedado/Pix).
- `PaymentEventData`: `id` (deduplicação), `type` **canônico**, `reference`,
  `raw` (payload original persistido em `payment_events`), `raw_type` e, para
  eventos de estorno, `amount` e `refund_reference` opcionais.
- `PaymentCapabilities`: `supports_refund`, `supports_partial_refund`,
  `supports_pix` e `webhook_signature_header`.
- `refund` tem implementação padrão que lança `UnsupportedPaymentOperation`
  (HTTP 501). Provedores que suportam sobrescrevem e podem usar `reason` e
  `idempotency_key` (repassada ao gateway para evitar estornos duplicados).

### Eventos canônicos

| `PaymentEventType` | Efeito no pedido |
|---|---|
| `SUCCEEDED` | `pending_payment` → `paid` |
| `FAILED` | `pending_payment` → `cancelled` + reposição de estoque |
| `REFUNDED` | acumula `refunded_amount`; vira `refunded` ao atingir o total |
| `IGNORED` | registrado e logado |

O provedor mapeia seus eventos nativos (`payment_intent.succeeded`,
`payment.approved`, `refund.created`, ...) para esses valores. O serviço de
pedidos nunca compara strings específicas de gateway.

## Reembolsos (total ou parcial)

Pedidos `paid`, `shipped` ou `delivered` com `payment_reference` podem ser
reembolsados pelo administrador:

- `POST /api/v1/admin/orders/{order_id}/refund` (JWT admin, 201) cria um
  `Refund`. Corpo opcional:
  - `amount`: valor em unidades maiores (`"30.00"`); ausente significa o saldo
    restante (`total - refunded_amount`);
  - `reason`: texto livre opcional (máx. 255 caracteres).
- `GET /api/v1/admin/orders/{order_id}/refunds` lista os reembolsos do pedido
  em ordem de criação.

Regras e efeitos:

- Só há reembolso se o provedor declarar `supports_refund`; parcial exige
  `supports_partial_refund` (caso contrário `501
  UNSUPPORTED_PAYMENT_OPERATION`).
- Valor zero/negativo é rejeitado na validação (`422`); valor acima do saldo
  retorna `409 REFUND_AMOUNT_EXCEEDS_REMAINING`; pedido inelegível ou já
  reembolsado retorna `409 ORDER_NOT_REFUNDABLE`.
- A linha do pedido é travada (`FOR UPDATE`), e a chamada ao gateway ocorre com
  `PAYMENT_PROVIDER_TIMEOUT_SECONDS` via `asyncio.wait_for`.
- `RefundStatus`: `pending` (gateway aceitou e ainda não liquidou),
  `succeeded` (aplicado ao pedido) ou `failed`. Reembolsos `succeeded`
  acumulam em `orders.refunded_amount`; ao atingir `orders.total`, o pedido
  muda para `refunded`, recebe `refunded_at` e não aceita novas transições.
- Um reembolso `pending` ainda não altera `refunded_amount`; quando o webhook
  `REFUNDED` chega com o `refund_reference`, o registro `pending` é
  reconciliado para `succeeded` e aplicado uma única vez.
- `PATCH /api/v1/admin/orders/{id}/status` com `{"status":"refunded"}` retorna
  `409 REFUND_ENDPOINT_REQUIRED`: a única porta de entrada é o endpoint de
  reembolso, que também chama o gateway.
- Falha/timeout do gateway retorna `502 PAYMENT_PROVIDER_ERROR` e faz rollback
  de qualquer registro de reembolso/pedido.
- A ação é auditada (`order.refunded`) com id/valor/status/referência do
  reembolso (nunca credenciais).
- Eventos de saída enfileirados no outbox:
  - `payment.refunded` em todo reembolso aplicado (parcial ou total);
  - `order.refunded` quando o valor reembolsado atinge o total.
  O payload é o snapshot do pedido com `refunded_amount`/`refunded_at` e um
  objeto `refund` (`id`, `provider`, `reference`, `amount`, `currency`,
  `status`, `reason`).

### Webhook `REFUNDED`

O webhook é idempotente e funciona para estornos iniciados no gateway (ex.:
painel do Stripe) ou como confirmação de um reembolso `pending` criado pela
API:

- eventos duplicados por `(provider, event_id)` são descartados;
- se `refund_reference` casar com um `Refund` já `succeeded`, nada é aplicado
  novamente;
- sem `refund_reference` ou sem `amount`, aplica-se o saldo restante do pedido;
- valores zerados/negativos ou superiores ao saldo restante são ignorados e
  logados (`payment_refund_amount_invalid`), sem corromper o acumulado;
- o pedido precisa estar em `paid|shipped|delivered`; após `refunded` o estado
  é terminal.

## Stripe (adapter HTTP)

`StripePaymentProvider` (`app/payments/stripe.py`) usa a API HTTP do Stripe
diretamente com `httpx` (sem SDK proprietário) e é registrado como `stripe`.

Configuração:

```dotenv
PAYMENT_PROVIDER=stripe
PAYMENT_WEBHOOK_SECRET=whsec_...                # signing secret do webhook Stripe
PAYMENT_PROVIDER_TIMEOUT_SECONDS=10
# api_key e api_base (opcional) em JSON; mantenha api_key no Secret:
PAYMENT_PROVIDER_OPTIONS={"api_key":"sk_test_...","api_base":"https://api.stripe.com","webhook_tolerance_seconds":"300"}
```

- `api_key` é obrigatória; ausência ou `webhook_tolerance_seconds` inválido
  retorna `503 PAYMENT_PROVIDER_NOT_CONFIGURED`.
- `api_base` permite sandbox/proxy (padrão `https://api.stripe.com`);
  `webhook_tolerance_seconds` controla a janela anti-replay da assinatura
  (padrão 300 s).
- Pagamentos: `POST /v1/payment_intents` com valor em unidades menores,
  moeda minúscula, `metadata[order_number]`, `receipt_email` e
  `automatic_payment_methods[enabled]=true`; `client_secret` e
  `redirect_url` (`next_action.redirect_to_url`) são mapeados para
  `PaymentIntent`.
- Estornos: `POST /v1/refunds` com `payment_intent` e `amount` em unidades
  menores, enviando `Idempotency-Key`; o `id`/`status`/`amount` retornados
  viram `RefundResult` (status desconhecido/pending permanece `pending` e é
  reconciliado por webhook).
- Assinatura: `Stripe-Signature: t=<unix>,v1=<hex>` (múltiplos `v1` aceitos)
  verificada com HMAC-SHA256 sobre `<t>.<corpo bruto>`, comparação em tempo
  constante e rejeição fora da tolerância (`401 INVALID_SIGNATURE`).
- Eventos mapeados:
  - `payment_intent.succeeded` → `SUCCEEDED`;
  - `payment_intent.payment_failed` / `payment_intent.canceled` → `FAILED`;
  - `refund.created` / `refund.updated` (status não falho) → `REFUNDED` com
    `amount` e `refund_reference = refund.id`;
  - `charge.refunded` somente quando `amount_refunded >= amount` (estorno
    total) → `REFUNDED`;
  - demais eventos → `IGNORED`.
- Assine no painel Stripe (ou via API) os eventos `payment_intent.*`,
  `refund.*` e `charge.refunded` apontando para
  `POST /api/v1/webhooks/payments/stripe`. Falhas HTTP/rede/resposta inválida
  viram `PaymentProviderError` (502) e incrementam
  `commerce_payment_webhooks_total{provider="stripe",result="payment_provider_error"}`
  quando inesperadas no parser.
- Capacidades expostas: `supports_refund=true`,
  `supports_partial_refund=true`, `supports_pix=true`,
  `webhook_signature_header="Stripe-Signature"`.

> Pix no Stripe depende de habilitar o método na conta; o adapter anuncia a
> capacidade e devolve `redirect_url`/`next_action` quando o Stripe exigir
> ação do cliente. Valide os métodos habilitados no sandbox antes de produção.

## Registro de provedores

```python
from app.payments.base import PaymentCapabilities, ProviderConfig
from app.payments.registry import ProviderSpec, register_provider


def factory(config: ProviderConfig) -> MyProvider:
    return MyProvider(
        api_key=config.options["api_key"],
        webhook_secret=config.webhook_secret,
        timeout_seconds=config.timeout_seconds,
    )


register_provider(
    ProviderSpec(
        name="my-gateway",
        factory=factory,
        capabilities=MyProvider.capabilities,
    )
)
```

- O `fake` e o `stripe` são registrados no import do pacote.
- Nomes duplicados falham com `ValueError`; `override=True` existe para testes.
- `get_payment_provider()` resolve `PAYMENT_PROVIDER`; nomes desconhecidos
  retornam `UNSUPPORTED_PAYMENT_PROVIDER` (400) com a lista de disponíveis.
- `config.options` vem de `PAYMENT_PROVIDER_OPTIONS` (JSON), permitindo chaves
  específicas sem criar settings novas. **Segredos vão no Secret**, nunca no
  ConfigMap. `config.timeout_seconds` vem de
  `PAYMENT_PROVIDER_TIMEOUT_SECONDS`.

### Endpoint de descoberta

`GET /api/v1/payments/providers` (autenticado) retorna nome, se é o provedor
configurado e as capacidades. O frontend usa isso para decidir entre cartão,
Pix ou redirect. Nenhuma credencial é exposta.

## Adicionando um provedor real

1. Crie `app/payments/<provider>.py` implementando o contrato.
2. Verifique a assinatura **antes** de qualquer efeito: compare em tempo
   constante (`hmac.compare_digest`), valide timestamp/janela anti-replay e
   rejeite corpo malformado com `INVALID_WEBHOOK_PAYLOAD`.
3. Mapeie os eventos nativos para `PaymentEventType`, incluindo `amount` e
   `refund_reference` em eventos de reembolso quando disponíveis.
4. Use `config.options` para base URL/conta e `config.webhook_secret` para a
   assinatura; use `config.timeout_seconds` no cliente HTTP.
5. Registre via `register_provider` (import no `app/payments/__init__.py` ou
   entry point do seu pacote de plugin).
6. Configure `PAYMENT_PROVIDER`, `PAYMENT_WEBHOOK_SECRET`,
   `PAYMENT_PROVIDER_OPTIONS` e `PAYMENT_PROVIDER_TIMEOUT_SECONDS`.
7. Cadastre o endpoint público `POST /api/v1/webhooks/payments/<provider>` no
   gateway, com TLS e a mesma URL em todos os ambientes.

Chamadas HTTP ao gateway devem usar `httpx.AsyncClient` com timeout curto e
traduzir falhas de rede/5xx para `PaymentProviderError` (502). O checkout
deve permanecer transacional: crie o pedido e grave o `reference` retornado;
se o gateway falhar, o rollback libera estoque e cupom.

## Resiliência e proteção contra exceções

- **Timeout rígido no checkout e no reembolso:** `create_payment` e `refund`
  são envolvidos por `asyncio.wait_for` com `PAYMENT_PROVIDER_TIMEOUT_SECONDS`
  (padrão 10 s). O timeout cancela a chamada e responde `502
  PAYMENT_PROVIDER_ERROR` (`Payment provider timed out`). Ainda assim, configure
  timeouts no cliente HTTP do provedor real.
- **Falhas inesperadas do provedor:** qualquer exceção não tratada em
  `create_payment`/`refund` é logada (`payment_provider_create_failed` /
  `payment_refund_failed`) e convertida em `PaymentProviderError` (502).
  `AppError` lançado pelo provedor é preservado (ex.: regra de
  negócio/recusa com status próprio).
- **Rollback do checkout:** se o provedor falhar, a transação faz rollback de
  pedido, reserva de estoque, cupom, carrinho e chave de idempotência. O
  cliente pode repetir a requisição com a mesma `Idempotency-Key`.
- **Rollback do reembolso:** falha/timeout antes da confirmação do gateway não
  persiste `Refund` nem altera `refunded_amount`; o chamador pode repetir com
  segurança.
- **Métricas:** `commerce_payment_refunds_total{provider,result}` registra
  `succeeded`, `pending`, `failed`, `timeout`, `error` ou o `code` minúsculo de
  um `AppError`. `commerce_payment_webhooks_total{provider,result}` cobre
  webhooks de pagamento/reembolso.
- **Webhooks:** `InvalidSignatureError` e demais `AppError` do parser são
  preservados (401/400); exceções inesperadas no `parse_webhook` viram
  `PaymentProviderError` (502), incrementam
  `commerce_payment_webhooks_total{result="payment_provider_error"}` e disparam
  o alerta `CommerceApiWebhookFailures`.
- **Worker do outbox:** falhas ao processar um lote (ex.: banco indisponível)
  são logadas (`worker_batch_failed`) e o loop contínuo aguarda o próximo poll
  em vez de encerrar. Em `--once`, a exceção é propagada para o comando falhar.

## Segurança de webhooks

- Assinatura obrigatória, comparação em tempo constante.
- Janela de timestamp (recomendado 5 min) contra replay; a idempotência por
  `(provider, event_id)` já protege reentregas legítimas.
- Corpo bruto é o que se assina — não reserialize o JSON antes de verificar.
- Responda 2xx rápido; processamento pesado deve ir para o outbox/worker.
- Restrinja egress/ingress na NetworkPolicy e não exponha o endpoint sem TLS.
- Eventos de valor divergente do pedido devem ser rejeitados ou marcados para
  revisão manual; em reembolsos, valores acima do saldo são ignorados e
  logados sem aplicar duplicidade.

## Testes

`tests/test_payments.py` cobre: criação de intenção, normalização de eventos,
assinatura inválida/ausente, payload malformado, refund, provedor sem refund,
registro/duplicidade/override, injeção de opções, seleção por configuração,
timeout/falha do provedor com rollback do checkout, preservação de `AppError`,
falha inesperada do parser de webhook e o endpoint de capacidades.
`tests/test_refunds.py` cobre reembolso total/parcial, auditoria, eventos de
saída, validações, capacidades do provedor, métricas, timeout/falha com
rollback, reconciliação de reembolso `pending` e webhooks `REFUNDED`
duplicados/excedentes. `tests/test_stripe_provider.py` cobre o contrato HTTP
de PaymentIntents/Refunds, mapeamento de erros, assinatura `Stripe-Signature`,
normalização de eventos, opções do registry e um fluxo ponta a ponta
checkout → webhook → reembolso. O fluxo completo de checkout/webhook continua
em `tests/test_orders.py` usando o provider `fake`.
