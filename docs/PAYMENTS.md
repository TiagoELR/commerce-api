# Pagamentos

A camada de pagamentos é **agnóstica de provedor**: o fluxo de pedidos conhece
apenas o contrato em `app/payments/base.py`. Nenhum SDK externo é obrigatório —
provedores reais entram como plugins.

## Contrato

```python
class PaymentProvider(ABC):
    name: ClassVar[str]
    capabilities: ClassVar[PaymentCapabilities]

    async def create_payment(
        *, order_number, amount, currency, customer_email
    ) -> PaymentIntent: ...
    def parse_webhook(payload: bytes, headers: Mapping[str, str]) -> PaymentEventData: ...
    async def refund(*, reference, amount, currency) -> RefundResult: ...  # opcional
```

- `PaymentIntent`: `reference` (usada para casar webhooks), `client_secret`,
  `status` e `redirect_url` opcional (checkout hospedado/Pix).
- `PaymentEventData`: `id` (deduplicação), `type` **canônico**, `reference`,
  `raw` (payload original persistido em `payment_events`) e `raw_type`.
- `PaymentCapabilities`: `supports_refund`, `supports_partial_refund`,
  `supports_pix` e `webhook_signature_header`.
- `refund` tem implementação padrão que lança `UnsupportedPaymentOperation`
  (HTTP 501). Provedores que suportam sobrescrevem.

### Eventos canônicos

| `PaymentEventType` | Efeito no pedido |
|---|---|
| `SUCCEEDED` | `pending_payment` → `paid` |
| `FAILED` | `pending_payment` → `cancelled` + reposição de estoque |
| `REFUNDED` | registrado e logado (sem transição automática ainda) |
| `IGNORED` | registrado e logrado |

O provedor mapeia seus eventos nativos (`payment_intent.succeeded`,
`payment.approved`, ...) para esses valores. O serviço de pedidos nunca compara
strings específicas de gateway.

## Registro de provedores

```python
from app.payments.base import PaymentCapabilities, ProviderConfig
from app.payments.registry import ProviderSpec, register_provider


def factory(config: ProviderConfig) -> MyProvider:
    return MyProvider(
        api_key=config.options["api_key"],
        webhook_secret=config.webhook_secret,
    )


register_provider(
    ProviderSpec(
        name="my-gateway",
        factory=factory,
        capabilities=MyProvider.capabilities,
    )
)
```

- O `fake` é registrado no import do pacote.
- Nomes duplicados falham com `ValueError`; `override=True` existe para testes.
- `get_payment_provider()` resolve `PAYMENT_PROVIDER`; nomes desconhecidos
  retornam `UNSUPPORTED_PAYMENT_PROVIDER` (400) com a lista de disponíveis.
- `config.options` vem de `PAYMENT_PROVIDER_OPTIONS` (JSON), permitindo chaves
  específicas sem criar settings novas. **Segredos vão no Secret**, nunca no
  ConfigMap.

### Endpoint de descoberta

`GET /api/v1/payments/providers` (autenticado) retorna nome, se é o provedor
configurado e as capacidades. O frontend usa isso para decidir entre cartão,
Pix ou redirect. Nenhuma credencial é exposta.

## Adicionando um provedor real

1. Crie `app/payments/<provider>.py` implementando o contrato.
2. Verifique a assinatura **antes** de qualquer efeito: compare em tempo
   constante (`hmac.compare_digest`), valide timestamp/janela anti-replay e
   rejeite corpo malformado com `INVALID_WEBHOOK_PAYLOAD`.
3. Mapeie os eventos nativos para `PaymentEventType`.
4. Use `config.options` para base URL/conta e `config.webhook_secret` para a
   assinatura.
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

- **Timeout rígido no checkout:** `create_payment` é envolvido por
  `asyncio.wait_for` com `PAYMENT_PROVIDER_TIMEOUT_SECONDS` (padrão 10 s). O
  timeout cancela a chamada e responde `502 PAYMENT_PROVIDER_ERROR`
  (`Payment provider timed out`). Ainda assim, configure timeouts no cliente
  HTTP do provedor real.
- **Falhas inesperadas do provedor:** qualquer exceção não tratada em
  `create_payment` é logada (`payment_provider_create_failed`) e convertida em
  `PaymentProviderError` (502). `AppError` lançado pelo provedor é preservado
  (ex.: regra de negócio/recusa com status próprio).
- **Rollback do checkout:** se o provedor falhar, a transação faz rollback de
  pedido, reserva de estoque, cupom, carrinho e chave de idempotência. O
  cliente pode repetir a requisição com a mesma `Idempotency-Key`.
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
  revisão manual.

## Testes

`tests/test_payments.py` cobre: criação de intenção, normalização de eventos,
assinatura inválida/ausente, payload malformado, refund, provedor sem refund,
registro/duplicidade/override, injeção de opções, seleção por configuração,
timeout/falha do provedor com rollback do checkout, preservação de `AppError`,
falha inesperada do parser de webhook e o endpoint de capacidades. O fluxo
completo de checkout/webhook continua em `tests/test_orders.py` usando o
provider `fake`.
