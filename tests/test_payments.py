"""Payment provider contract, fake implementation and plugin registry."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, InvalidSignatureError, UnsupportedPaymentOperation
from app.models.order import Order
from app.payments.base import (
    PaymentCapabilities,
    PaymentEventData,
    PaymentEventType,
    PaymentIntent,
    PaymentProvider,
    ProviderConfig,
)
from app.payments.fake import FakePaymentProvider, sign_payload
from app.payments.registry import (
    ProviderSpec,
    get_payment_provider,
    list_providers,
    register_provider,
    unregister_provider,
)
from app.services.orders import _create_payment
from tests.helpers import (
    API,
    add_to_cart,
    admin_tokens,
    auth_headers,
    checkout,
    create_product,
    register_and_login,
    shipping_address,
)

SECRET = "test-webhook-secret"


def _event(event_type: str = "payment.succeeded", event_id: str = "evt_1") -> bytes:
    return json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "data": {"reference": "fake_ORD-1", "amount": "10.00"},
        }
    ).encode()


def _signed(payload: bytes, secret: str = SECRET) -> dict[str, str]:
    return {"x-webhook-signature": sign_payload(payload, secret)}


@pytest.fixture
def fake_provider() -> FakePaymentProvider:
    return FakePaymentProvider(SECRET)


async def test_fake_creates_intent(fake_provider: FakePaymentProvider) -> None:
    intent = await fake_provider.create_payment(
        order_number="ORD-1",
        amount=Decimal("10.00"),
        currency="BRL",
        customer_email="buyer@example.com",
    )
    assert intent.reference == "fake_ORD-1"
    assert intent.client_secret.startswith("fake_secret_")
    assert intent.status == "requires_confirmation"
    assert intent.redirect_url is None


@pytest.mark.parametrize(
    ("raw_type", "expected"),
    [
        ("payment.succeeded", PaymentEventType.SUCCEEDED),
        ("payment.failed", PaymentEventType.FAILED),
        ("payment.refunded", PaymentEventType.REFUNDED),
        ("payment.pending", PaymentEventType.IGNORED),
    ],
)
def test_fake_webhook_normalizes_events(
    fake_provider: FakePaymentProvider, raw_type: str, expected: PaymentEventType
) -> None:
    payload = _event(raw_type)
    event = fake_provider.parse_webhook(payload, _signed(payload))
    assert event.type is expected
    assert event.raw_type == raw_type
    assert event.reference == "fake_ORD-1"
    assert event.raw["id"] == "evt_1"


def test_fake_webhook_requires_valid_signature(fake_provider: FakePaymentProvider) -> None:
    payload = _event()
    with pytest.raises(InvalidSignatureError):
        fake_provider.parse_webhook(payload, {})
    with pytest.raises(InvalidSignatureError):
        fake_provider.parse_webhook(payload, {"x-webhook-signature": "invalid"})
    with pytest.raises(InvalidSignatureError):
        fake_provider.parse_webhook(payload, _signed(payload, "other-secret"))


def test_fake_webhook_rejects_malformed_payload(
    fake_provider: FakePaymentProvider,
) -> None:
    payload = b'{"id":"evt_1"}'
    with pytest.raises(AppError) as exc:
        fake_provider.parse_webhook(payload, _signed(payload))
    assert exc.value.code == "INVALID_WEBHOOK_PAYLOAD"
    assert exc.value.status_code == 400


async def test_fake_refund(fake_provider: FakePaymentProvider) -> None:
    result = await fake_provider.refund(
        reference="fake_ORD-1", amount=Decimal("5.00"), currency="BRL"
    )
    assert result.reference.startswith("refund_fake_ORD-1_")
    assert result.status == "refunded"
    assert result.amount == Decimal("5.00")
    assert result.currency == "BRL"
    assert await fake_provider.cancel_payment(reference="fake_ORD-1") is True


def test_fake_webhook_parses_optional_currency(fake_provider: FakePaymentProvider) -> None:
    payload = json.dumps(
        {
            "id": "evt_currency",
            "type": "payment.succeeded",
            "data": {
                "reference": "fake_ORD-1",
                "amount": "10.00",
                "currency": "brl",
            },
        }
    ).encode()
    event = fake_provider.parse_webhook(payload, _signed(payload))
    assert event.currency == "BRL"


class _NoRefundProvider(PaymentProvider):
    name = "no-refund"
    capabilities = PaymentCapabilities(webhook_signature_header="X-Signature")

    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent:
        return PaymentIntent(reference=order_number, client_secret="x", status="ok")

    def parse_webhook(self, payload: bytes, headers: Mapping[str, str]) -> PaymentEventData:
        return PaymentEventData(
            id="e",
            type=PaymentEventType.IGNORED,
            reference="r",
            raw={},
        )


async def test_refund_is_optional() -> None:
    provider = _NoRefundProvider()
    with pytest.raises(UnsupportedPaymentOperation) as exc:
        await provider.refund(reference="r", amount=Decimal("1.00"), currency="BRL")
    assert exc.value.status_code == 501


def test_registry_rejects_unknown_provider() -> None:
    with pytest.raises(AppError) as exc:
        get_payment_provider("does-not-exist")
    assert exc.value.code == "UNSUPPORTED_PAYMENT_PROVIDER"
    assert "fake" in exc.value.message


def test_registry_register_and_unregister() -> None:
    spec = ProviderSpec(
        name="temp",
        factory=lambda _config: _NoRefundProvider(),
        capabilities=_NoRefundProvider.capabilities,
    )
    register_provider(spec)
    try:
        assert "temp" in [p.name for p in list_providers()]
        provider = get_payment_provider("temp")
        assert provider.name == "no-refund"
        with pytest.raises(ValueError, match="already registered"):
            register_provider(spec)
        register_provider(spec, override=True)
    finally:
        assert unregister_provider("temp") is True
    with pytest.raises(AppError):
        get_payment_provider("temp")


def test_configured_provider_is_used(monkeypatch) -> None:
    spec = ProviderSpec(
        name="mock",
        factory=lambda _config: _NoRefundProvider(),
        capabilities=_NoRefundProvider.capabilities,
    )
    register_provider(spec)
    settings = get_settings()
    monkeypatch.setattr(settings, "payment_provider", "mock")
    try:
        assert get_payment_provider().name == "no-refund"
    finally:
        unregister_provider("mock")


def test_provider_config_carries_options(monkeypatch) -> None:
    seen: dict[str, str] = {}

    def factory(config: ProviderConfig) -> PaymentProvider:
        seen.update(config.options)
        assert config.webhook_secret == SECRET
        assert config.environment == "test"
        return _NoRefundProvider()

    register_provider(
        ProviderSpec(
            name="inspect",
            factory=factory,
            capabilities=_NoRefundProvider.capabilities,
        )
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "payment_provider", "inspect")
    monkeypatch.setattr(settings, "payment_provider_options", {"api_base": "https://x"})
    try:
        get_payment_provider()
    finally:
        unregister_provider("inspect")
    assert seen == {"api_base": "https://x"}


async def test_providers_endpoint_lists_capabilities(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    tokens = await register_and_login(client, outbox)
    response = await client.get(f"{API}/payments/providers", headers=auth_headers(tokens))
    assert response.status_code == 200, response.text
    fake = next(item for item in response.json() if item["name"] == "fake")
    assert fake["configured"] is True
    assert fake["capabilities"] == {
        "supports_refund": True,
        "supports_partial_refund": True,
        "supports_pix": False,
        "webhook_signature_header": "X-Webhook-Signature",
    }


async def test_providers_endpoint_requires_auth(client: AsyncClient) -> None:
    response = await client.get(f"{API}/payments/providers")
    assert response.status_code == 401


class _SlowProvider(_NoRefundProvider):
    name = "slow"
    calls = 0

    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent:
        type(self).calls += 1
        await asyncio.sleep(30)
        return PaymentIntent(reference=order_number, client_secret="x", status="ok")


class _FailingProvider(_NoRefundProvider):
    name = "failing"
    calls = 0

    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent:
        type(self).calls += 1
        await asyncio.sleep(0)
        raise RuntimeError("gateway exploded")


class _DecliningProvider(_NoRefundProvider):
    name = "declining"

    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent:
        await asyncio.sleep(0)
        raise AppError("PAYMENT_DECLINED", "Payment declined", status_code=402)


class _BrokenParserProvider(_NoRefundProvider):
    name = "broken-webhook"

    def parse_webhook(self, payload: bytes, headers: Mapping[str, str]) -> PaymentEventData:
        raise ValueError("parser exploded")


@contextmanager
def _provider(
    monkeypatch: pytest.MonkeyPatch,
    provider_cls: type[_NoRefundProvider],
    *,
    timeout_seconds: float | None = None,
) -> Iterator[type[_NoRefundProvider]]:
    spec = ProviderSpec(
        name=provider_cls.name,
        factory=lambda _config: provider_cls(),
        capabilities=provider_cls.capabilities,
    )
    register_provider(spec, override=True)
    with monkeypatch.context() as patch:
        settings = get_settings()
        patch.setattr(settings, "payment_provider", provider_cls.name)
        if timeout_seconds is not None:
            patch.setattr(settings, "payment_provider_timeout_seconds", timeout_seconds)
        try:
            yield provider_cls
        finally:
            unregister_provider(provider_cls.name)


async def _prepare_checkout(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, *, email: str
) -> tuple[dict[str, str], dict[str, str]]:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="100.00")
    customer = auth_headers(await register_and_login(client, outbox, email))
    await add_to_cart(client, customer, product["id"], 2)
    return customer, product


async def test_checkout_timeout_returns_502_and_rolls_back(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer, product = await _prepare_checkout(client, outbox, db, email="timeout@example.com")
    _SlowProvider.calls = 0
    headers = {**customer, "Idempotency-Key": "timeout-checkout-1"}
    body = {"shipping_address": shipping_address()}

    with _provider(monkeypatch, _SlowProvider, timeout_seconds=0.01):
        response = await client.post(f"{API}/orders", headers=headers, json=body)

    assert response.status_code == 502
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "PAYMENT_PROVIDER_ERROR"
    assert response.json()["detail"] == "Payment provider timed out"
    assert _SlowProvider.calls == 1

    # The transaction rolled back: stock, cart and idempotency claim are intact.
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 5
    cart = await client.get(f"{API}/cart", headers=customer)
    assert len(cart.json()["items"]) == 1
    assert await db.scalar(select(func.count()).select_from(Order)) == 0

    # Retrying with the same Idempotency-Key after the provider recovers works.
    retry = await client.post(f"{API}/orders", headers=headers, json=body)
    assert retry.status_code == 201, retry.text
    assert retry.json()["payment_reference"].startswith("fake_ORD-")


async def test_checkout_provider_failure_returns_502_and_rolls_back(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer, product = await _prepare_checkout(client, outbox, db, email="crash@example.com")
    _FailingProvider.calls = 0

    with _provider(monkeypatch, _FailingProvider):
        response = await client.post(
            f"{API}/orders",
            headers=customer,
            json={"shipping_address": shipping_address()},
        )

    assert response.status_code == 502
    assert response.json()["code"] == "PAYMENT_PROVIDER_ERROR"
    assert response.json()["detail"] == "Payment provider is unavailable"
    assert _FailingProvider.calls == 1
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 5
    assert len((await client.get(f"{API}/cart", headers=customer)).json()["items"]) == 1
    assert await db.scalar(select(func.count()).select_from(Order)) == 0


async def test_create_payment_preserves_app_error() -> None:
    with pytest.raises(AppError) as exc:
        await _create_payment(
            _DecliningProvider(),
            order_number="ORD-1",
            amount=Decimal("10.00"),
            currency="BRL",
            customer_email="buyer@example.com",
        )

    assert exc.value.code == "PAYMENT_DECLINED"
    assert exc.value.status_code == 402


async def test_webhook_rejects_non_configured_provider(client: AsyncClient) -> None:
    response = await client.post(
        f"{API}/webhooks/payments/hyperswitch",
        content=b"{}",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "PAYMENT_PROVIDER_MISMATCH"


async def test_webhook_validates_amount_and_currency(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="25.00")
    customer = auth_headers(await register_and_login(client, outbox, "mismatch@example.com"))
    await add_to_cart(client, customer, product["id"], 2)
    order = await checkout(client, customer)

    wrong_amount = json.dumps(
        {
            "id": "evt_wrong_amount",
            "type": "payment.succeeded",
            "data": {"reference": order["payment_reference"], "amount": "1.00"},
        }
    ).encode()
    response = await client.post(
        f"{API}/webhooks/payments/fake",
        content=wrong_amount,
        headers={
            "X-Webhook-Signature": sign_payload(wrong_amount, SECRET),
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == "PAYMENT_AMOUNT_MISMATCH"

    wrong_currency = json.dumps(
        {
            "id": "evt_wrong_currency",
            "type": "payment.succeeded",
            "data": {
                "reference": order["payment_reference"],
                "amount": order["total"],
                "currency": "USD",
            },
        }
    ).encode()
    response = await client.post(
        f"{API}/webhooks/payments/fake",
        content=wrong_currency,
        headers={
            "X-Webhook-Signature": sign_payload(wrong_currency, SECRET),
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == "PAYMENT_CURRENCY_MISMATCH"

    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "pending_payment"
    assert await db.scalar(select(func.count()).select_from(Order)) == 1


class _CancelProvider(_NoRefundProvider):
    name = "cancel-provider"
    cancelled: list[str] = []

    async def cancel_payment(self, *, reference: str) -> bool:
        type(self).cancelled.append(reference)
        return True


async def test_order_cancel_propagates_to_provider(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _provider(monkeypatch, _CancelProvider):
        customer, _product = await _prepare_checkout(
            client, outbox, db, email="cancel-provider@example.com"
        )
        order = await client.post(
            f"{API}/orders",
            headers=customer,
            json={"shipping_address": shipping_address()},
        )
        assert order.status_code == 201, order.text
        cancelled = await client.post(f"{API}/orders/{order.json()['id']}/cancel", headers=customer)
        assert cancelled.status_code == 200, cancelled.text
    assert _CancelProvider.cancelled == [order.json()["payment_reference"]]


async def test_webhook_parser_crash_returns_502_and_counts_metric(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _provider(monkeypatch, _BrokenParserProvider):
        response = await client.post(
            f"{API}/webhooks/payments/broken-webhook",
            content=b"{}",
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 502
    assert response.json()["code"] == "PAYMENT_PROVIDER_ERROR"
    metrics = await client.get("/metrics")
    assert (
        'commerce_payment_webhooks_total{provider="broken-webhook",result="payment_provider_error"}'
        in metrics.text
    )
