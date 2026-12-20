"""Hyperswitch adapter: HTTP contract, webhook signatures, events and registry."""

from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, InvalidSignatureError, PaymentProviderError
from app.payments.base import PaymentEventType
from app.payments.hyperswitch import HyperswitchPaymentProvider
from app.payments.registry import get_payment_provider, list_providers
from tests.helpers import (
    API,
    add_to_cart,
    admin_tokens,
    auth_headers,
    checkout,
    create_product,
    register_and_login,
)

WEBHOOK_SECRET = "test-webhook-secret"
API_KEY = "snd_test_secret_key"


def _event(
    event_type: str,
    obj: dict[str, Any],
    *,
    event_id: str = "evt_1",
    content_type: str = "payment_details",
) -> bytes:
    return json.dumps(
        {
            "merchant_id": "merchant_1",
            "event_id": event_id,
            "event_type": event_type,
            "content": {"type": content_type, "object": obj},
        }
    ).encode()


def _signature_header(
    payload: bytes,
    *,
    secret: str = WEBHOOK_SECRET,
) -> dict[str, str]:
    digest = hmac.new(secret.encode(), payload, hashlib.sha512).hexdigest()
    return {"X-Webhook-Signature-512": digest}


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    def factory(api_base: str, api_key: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url=api_base,
            timeout=timeout,
            headers={"api-key": api_key},
        )

    monkeypatch.setattr("app.payments.hyperswitch._build_http_client", factory)


@pytest.fixture
def provider() -> HyperswitchPaymentProvider:
    return HyperswitchPaymentProvider(
        api_key=API_KEY,
        webhook_secret=WEBHOOK_SECRET,
        api_base="https://hyperswitch.test",
    )


async def test_hyperswitch_create_payment_contract(
    provider: HyperswitchPaymentProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert request.url.path == "/payments"
        assert request.headers["api-key"] == API_KEY
        body = json.loads(request.content)
        assert body["amount"] == 1999
        assert body["currency"] == "BRL"
        assert body["capture_method"] == "automatic"
        assert body["confirm"] is False
        assert body["metadata"] == {"order_number": "ORD-123"}
        assert body["customer"] == {"email": "buyer@example.com"}
        return httpx.Response(
            200,
            json={
                "payment_id": "pay_123",
                "client_secret": "pay_123_secret_abc",
                "status": "requires_customer_action",
                "next_action": {
                    "type": "redirect_to_url",
                    "redirect_to_url": "https://pay.hyperswitch.test/next",
                },
            },
            request=request,
        )

    _install_transport(monkeypatch, handler)
    intent = await provider.create_payment(
        order_number="ORD-123",
        amount=Decimal("19.99"),
        currency="BRL",
        customer_email="buyer@example.com",
    )
    assert len(seen) == 1
    assert intent.reference == "pay_123"
    assert intent.client_secret == "pay_123_secret_abc"
    assert intent.status == "requires_customer_action"
    assert intent.redirect_url == "https://pay.hyperswitch.test/next"


async def test_hyperswitch_refund_contract(
    provider: HyperswitchPaymentProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_refund_id = "rf_" + hashlib.sha256(b"pay_123:refund-key-1").hexdigest()[:24]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/refunds"
        assert request.headers["api-key"] == API_KEY
        body = json.loads(request.content)
        assert body["payment_id"] == "pay_123"
        assert body["amount"] == 500
        assert body["reason"] == "requested by customer"
        assert body["refund_type"] == "instant"
        assert body["refund_id"] == expected_refund_id
        return httpx.Response(
            200,
            json={
                "refund_id": "hyp_rf_123",
                "payment_id": "pay_123",
                "status": "succeeded",
                "amount": 500,
                "currency": "brl",
            },
            request=request,
        )

    _install_transport(monkeypatch, handler)
    result = await provider.refund(
        reference="pay_123",
        amount=Decimal("5.00"),
        currency="BRL",
        reason="requested by customer",
        idempotency_key="refund-key-1",
    )
    assert result.reference == "hyp_rf_123"
    assert result.status == "succeeded"
    assert result.amount == Decimal("5.00")
    assert result.currency == "BRL"


async def test_hyperswitch_cancel_payment_contract(
    provider: HyperswitchPaymentProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/payments/pay_123/cancel"
        assert request.headers["api-key"] == API_KEY
        assert json.loads(request.content)["cancellation_reason"] == "requested_by_customer"
        return httpx.Response(
            200,
            json={"payment_id": "pay_123", "status": "cancelled"},
            request=request,
        )

    _install_transport(monkeypatch, handler)
    assert await provider.cancel_payment(reference="pay_123") is True


async def test_hyperswitch_cancel_returns_false_when_not_cancelled(
    provider: HyperswitchPaymentProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"payment_id": "pay_123", "status": "succeeded"},
            request=request,
        )

    _install_transport(monkeypatch, handler)
    assert await provider.cancel_payment(reference="pay_123") is False


@pytest.mark.parametrize(
    "handler_result",
    [
        "http_400",
        "not_json",
        "not_object",
        "incomplete",
        "network",
    ],
)
async def test_hyperswitch_provider_errors_are_mapped(
    provider: HyperswitchPaymentProvider,
    monkeypatch: pytest.MonkeyPatch,
    handler_result: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if handler_result == "http_400":
            return httpx.Response(400, json={"error": {"code": "invalid_request"}}, request=request)
        if handler_result == "not_json":
            return httpx.Response(200, content=b"not-json", request=request)
        if handler_result == "not_object":
            return httpx.Response(200, json=["nope"], request=request)
        if handler_result == "incomplete":
            return httpx.Response(200, json={"payment_id": "pay_only"}, request=request)
        raise httpx.ConnectError("connection refused", request=request)

    _install_transport(monkeypatch, handler)
    with pytest.raises(PaymentProviderError):
        await provider.create_payment(
            order_number="ORD-1",
            amount=Decimal("10.00"),
            currency="BRL",
            customer_email="buyer@example.com",
        )


def test_hyperswitch_webhook_signature_validation(provider: HyperswitchPaymentProvider) -> None:
    payload = _event(
        "payment_succeeded",
        {"payment_id": "pay_1", "amount_received": 1000, "currency": "BRL"},
    )
    headers = _signature_header(payload)
    event = provider.parse_webhook(payload, headers)
    assert event.id == "evt_1"
    assert event.type is PaymentEventType.SUCCEEDED
    assert event.reference == "pay_1"
    assert event.amount == Decimal("10.00")

    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, {})
    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, {"X-Webhook-Signature-512": "garbage"})
    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, _signature_header(payload, secret="wrong-secret"))
    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, {"X-Webhook-Signature-512": ""})

    uppercase = hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha512).hexdigest().upper()
    assert (
        provider.parse_webhook(payload, {"X-Webhook-Signature-512": uppercase}).type
        is PaymentEventType.SUCCEEDED
    )


@pytest.mark.parametrize(
    (
        "raw_type",
        "content_type",
        "obj",
        "expected_type",
        "reference",
        "amount",
        "refund_reference",
    ),
    [
        (
            "payment_succeeded",
            "payment_details",
            {"payment_id": "pay_1", "amount_received": 1999, "currency": "brl"},
            PaymentEventType.SUCCEEDED,
            "pay_1",
            Decimal("19.99"),
            None,
        ),
        (
            "payment_succeeded",
            "payment_details",
            {"payment_id": "pay_1", "amount": 1500},
            PaymentEventType.SUCCEEDED,
            "pay_1",
            Decimal("15.00"),
            None,
        ),
        (
            "payment_failed",
            "payment_details",
            {"payment_id": "pay_2", "amount": 500},
            PaymentEventType.FAILED,
            "pay_2",
            None,
            None,
        ),
        (
            "payment_cancelled",
            "payment_details",
            {"payment_id": "pay_3"},
            PaymentEventType.FAILED,
            "pay_3",
            None,
            None,
        ),
        (
            "payment_expired",
            "payment_details",
            {"payment_id": "pay_4"},
            PaymentEventType.FAILED,
            "pay_4",
            None,
            None,
        ),
        (
            "refund_succeeded",
            "refund_details",
            {
                "refund_id": "rf_1",
                "payment_id": "pay_1",
                "amount": 500,
                "currency": "brl",
            },
            PaymentEventType.REFUNDED,
            "pay_1",
            Decimal("5.00"),
            "rf_1",
        ),
        (
            "refund_failed",
            "refund_details",
            {
                "refund_id": "rf_2",
                "payment_id": "pay_1",
                "amount": 300,
                "currency": "BRL",
            },
            PaymentEventType.REFUND_FAILED,
            "pay_1",
            Decimal("3.00"),
            "rf_2",
        ),
        (
            "refund_review",
            "refund_details",
            {"refund_id": "rf_3", "payment_id": "pay_1", "amount": 300},
            PaymentEventType.IGNORED,
            "pay_1",
            None,
            None,
        ),
        (
            "payment_processing",
            "payment_details",
            {"payment_id": "pay_5"},
            PaymentEventType.IGNORED,
            "pay_5",
            None,
            None,
        ),
        (
            "dispute_opened",
            "dispute_details",
            {"id": "disp_1"},
            PaymentEventType.IGNORED,
            "",
            None,
            None,
        ),
    ],
)
def test_hyperswitch_webhook_event_normalization(
    provider: HyperswitchPaymentProvider,
    raw_type: str,
    content_type: str,
    obj: dict[str, Any],
    expected_type: PaymentEventType,
    reference: str,
    amount: Decimal | None,
    refund_reference: str | None,
) -> None:
    payload = _event(raw_type, obj, content_type=content_type)
    event = provider.parse_webhook(payload, _signature_header(payload))
    assert event.type is expected_type
    assert event.reference == reference
    assert event.amount == amount
    assert event.refund_reference == refund_reference
    assert event.raw_type == raw_type


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b"[]",
        json.dumps({"event_id": "evt"}).encode(),
        json.dumps(
            {
                "event_id": "evt",
                "event_type": "payment_succeeded",
                "content": "nope",
            }
        ).encode(),
        json.dumps(
            {
                "event_id": "evt",
                "event_type": "payment_succeeded",
                "content": {"type": "payment_details", "object": []},
            }
        ).encode(),
        _event("payment_succeeded", {}),
        _event("payment_succeeded", {"payment_id": "pay_1", "amount_received": "bad"}),
        _event("payment_succeeded", {"payment_id": "pay_1", "amount_received": -1}),
        _event(
            "payment_succeeded",
            {"payment_id": "pay_1", "amount_received": 100},
            content_type="refund_details",
        ),
        _event(
            "refund_succeeded",
            {"payment_id": "pay_1", "amount": 100},
            content_type="refund_details",
        ),
        _event(
            "refund_succeeded",
            {"payment_id": "pay_1", "refund_id": "rf_1", "amount": 100},
            content_type="payment_details",
        ),
    ],
)
def test_hyperswitch_webhook_rejects_malformed_payloads(
    provider: HyperswitchPaymentProvider, payload: bytes
) -> None:
    with pytest.raises(AppError) as exc:
        provider.parse_webhook(payload, _signature_header(payload))
    assert exc.value.code == "INVALID_WEBHOOK_PAYLOAD"
    assert exc.value.status_code == 400


def test_hyperswitch_registry_options_and_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "hyperswitch" in [spec.name for spec in list_providers()]
    settings = get_settings()

    for bad_options in (
        {},
        {"api_key": API_KEY},
        {"api_base": "https://hyperswitch.test"},
    ):
        monkeypatch.setattr(settings, "payment_provider_options", bad_options)
        with pytest.raises(AppError) as exc:
            get_payment_provider("hyperswitch")
        assert exc.value.code == "PAYMENT_PROVIDER_NOT_CONFIGURED"
        assert exc.value.status_code == 503

    monkeypatch.setattr(
        settings,
        "payment_provider_options",
        {"api_key": API_KEY, "api_base": "https://hyperswitch.test"},
    )
    configured = get_payment_provider("hyperswitch")
    assert isinstance(configured, HyperswitchPaymentProvider)
    assert configured.capabilities.supports_refund is True
    assert configured.capabilities.supports_partial_refund is True
    assert configured.capabilities.supports_pix is True
    assert configured.capabilities.webhook_signature_header == "X-Webhook-Signature-512"


async def test_hyperswitch_checkout_webhook_and_refund_end_to_end(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "payment_provider", "hyperswitch")
    monkeypatch.setattr(
        settings,
        "payment_provider_options",
        {"api_key": API_KEY, "api_base": "https://hyperswitch.test"},
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["api-key"] == API_KEY
        if request.url.path == "/payments":
            return httpx.Response(
                200,
                json={
                    "payment_id": "pay_e2e",
                    "client_secret": "pay_e2e_secret",
                    "status": "requires_customer_action",
                },
                request=request,
            )
        if request.url.path == "/refunds":
            body = json.loads(request.content)
            assert body["payment_id"] == "pay_e2e"
            assert body["amount"] == 10000
            return httpx.Response(
                200,
                json={
                    "refund_id": "rf_e2e",
                    "payment_id": "pay_e2e",
                    "status": "succeeded",
                    "amount": 10000,
                    "currency": "BRL",
                },
                request=request,
            )
        return httpx.Response(404, request=request)

    _install_transport(monkeypatch, handler)
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="100.00")
    customer = auth_headers(await register_and_login(client, outbox, "hyperswitch@example.com"))
    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)
    assert order["payment_provider"] == "hyperswitch"
    assert order["payment_reference"] == "pay_e2e"
    assert order["payment_client_secret"] == "pay_e2e_secret"

    payload = _event(
        "payment_succeeded",
        {"payment_id": "pay_e2e", "amount_received": 10000, "currency": "BRL"},
        event_id="evt_hyperswitch_paid",
    )
    webhook = await client.post(
        f"{API}/webhooks/payments/hyperswitch",
        content=payload,
        headers={**_signature_header(payload), "Content-Type": "application/json"},
    )
    assert webhook.status_code == 200, webhook.text
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "paid"

    refund = await client.post(
        f"{API}/admin/orders/{order['id']}/refund",
        headers=admin,
        json={"reason": "customer request"},
    )
    assert refund.status_code == 201, refund.text
    assert refund.json()["provider"] == "hyperswitch"
    assert refund.json()["reference"] == "rf_e2e"
    assert refund.json()["status"] == "succeeded"
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "refunded"
    assert detail["refunded_amount"] == "100.00"
    assert [request.url.path for request in requests] == ["/payments", "/refunds"]
