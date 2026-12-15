"""Payment provider contract, fake implementation and plugin registry."""

from __future__ import annotations

import json
from collections.abc import Mapping
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.core.errors import AppError, InvalidSignatureError, UnsupportedPaymentOperation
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
from tests.helpers import API, auth_headers, register_and_login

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
    assert result.reference == "refund_fake_ORD-1"
    assert result.status == "refunded"
    assert result.amount == Decimal("5.00")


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
