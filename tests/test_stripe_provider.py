"""Stripe adapter: HTTP contract, webhook signatures, events and registry."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, InvalidSignatureError, PaymentProviderError
from app.payments.base import PaymentEventType
from app.payments.registry import get_payment_provider, list_providers
from app.payments.stripe import StripePaymentProvider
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
API_KEY = "sk_test_secret_key"


def _event(raw_type: str, obj: dict[str, Any], event_id: str = "evt_1") -> bytes:
    return json.dumps({"id": event_id, "type": raw_type, "data": {"object": obj}}).encode()


def _signature_header(
    payload: bytes,
    *,
    secret: str = WEBHOOK_SECRET,
    timestamp: int | None = None,
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return {"Stripe-Signature": f"t={ts},v1={digest}"}


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    def factory(api_base: str, api_key: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url=api_base,
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    monkeypatch.setattr("app.payments.stripe._build_http_client", factory)


@pytest.fixture
def provider() -> StripePaymentProvider:
    return StripePaymentProvider(api_key=API_KEY, webhook_secret=WEBHOOK_SECRET)


async def test_stripe_create_payment_contract(
    provider: StripePaymentProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1/payment_intents"
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        form = parse_qs(request.content.decode())
        assert form["amount"] == ["1999"]
        assert form["currency"] == ["brl"]
        assert form["metadata[order_number]"] == ["ORD-123"]
        assert form["receipt_email"] == ["buyer@example.com"]
        assert form["automatic_payment_methods[enabled]"] == ["true"]
        return httpx.Response(
            200,
            json={
                "id": "pi_123",
                "client_secret": "pi_123_secret_abc",
                "status": "requires_action",
                "next_action": {"redirect_to_url": {"url": "https://pay.stripe.test/next"}},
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
    assert intent.reference == "pi_123"
    assert intent.client_secret == "pi_123_secret_abc"
    assert intent.status == "requires_action"
    assert intent.redirect_url == "https://pay.stripe.test/next"


async def test_stripe_refund_contract(
    provider: StripePaymentProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/refunds"
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        assert request.headers["idempotency-key"] == "refund-key-1"
        form = parse_qs(request.content.decode())
        assert form["payment_intent"] == ["pi_123"]
        assert form["amount"] == ["500"]
        return httpx.Response(
            200,
            json={"id": "re_123", "status": "succeeded", "amount": 500, "currency": "brl"},
            request=request,
        )

    _install_transport(monkeypatch, handler)
    result = await provider.refund(
        reference="pi_123",
        amount=Decimal("5.00"),
        currency="BRL",
        reason="requested by customer",
        idempotency_key="refund-key-1",
    )
    assert result.reference == "re_123"
    assert result.status == "succeeded"
    assert result.amount == Decimal("5.00")
    assert result.currency == "BRL"


async def test_stripe_cancel_payment_contract(
    provider: StripePaymentProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/payment_intents/pi_123/cancel"
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        return httpx.Response(
            200,
            json={"id": "pi_123", "status": "canceled"},
            request=request,
        )

    _install_transport(monkeypatch, handler)
    assert await provider.cancel_payment(reference="pi_123") is True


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
async def test_stripe_provider_errors_are_mapped(
    provider: StripePaymentProvider,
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
            return httpx.Response(200, json={"id": "pi_only"}, request=request)
        raise httpx.ConnectError("connection refused", request=request)

    _install_transport(monkeypatch, handler)
    with pytest.raises(PaymentProviderError):
        await provider.create_payment(
            order_number="ORD-1",
            amount=Decimal("10.00"),
            currency="BRL",
            customer_email="buyer@example.com",
        )


def test_stripe_webhook_signature_validation(provider: StripePaymentProvider) -> None:
    payload = _event("payment_intent.succeeded", {"id": "pi_1", "amount_received": 1000})
    headers = _signature_header(payload)
    event = provider.parse_webhook(payload, headers)
    assert event.id == "evt_1"
    assert event.type is PaymentEventType.SUCCEEDED
    assert event.reference == "pi_1"
    assert event.amount == Decimal("10.00")

    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, {})
    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, {"Stripe-Signature": "t=123"})
    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, _signature_header(payload, secret="wrong-secret"))
    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(payload, {"Stripe-Signature": "garbage"})
    with pytest.raises(InvalidSignatureError):
        provider.parse_webhook(
            payload, _signature_header(payload, timestamp=int(time.time()) - 900)
        )

    # Multiple v1 signatures: any matching one is accepted.
    ts = int(time.time())
    good = hmac.new(
        WEBHOOK_SECRET.encode(), f"{ts}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    header = {"Stripe-Signature": f"t={ts},v1=deadbeef,v1={good}"}
    assert provider.parse_webhook(payload, header).type is PaymentEventType.SUCCEEDED

    # A timestamp near the tolerance edge is still accepted.
    edge = int(time.time()) - 295
    assert provider.parse_webhook(payload, _signature_header(payload, timestamp=edge)).reference


@pytest.mark.parametrize(
    ("raw_type", "obj", "expected_type", "reference", "amount", "refund_reference"),
    [
        (
            "payment_intent.succeeded",
            {"id": "pi_1", "amount_received": 1999},
            PaymentEventType.SUCCEEDED,
            "pi_1",
            Decimal("19.99"),
            None,
        ),
        (
            "payment_intent.payment_failed",
            {"id": "pi_2", "amount": 500},
            PaymentEventType.FAILED,
            "pi_2",
            None,
            None,
        ),
        (
            "payment_intent.canceled",
            {"id": "pi_3"},
            PaymentEventType.FAILED,
            "pi_3",
            None,
            None,
        ),
        (
            "refund.created",
            {"id": "re_1", "payment_intent": "pi_1", "amount": 500, "status": "succeeded"},
            PaymentEventType.REFUNDED,
            "pi_1",
            Decimal("5.00"),
            "re_1",
        ),
        (
            "refund.updated",
            {"id": "re_2", "payment_intent": "pi_1", "amount": 300, "status": "pending"},
            PaymentEventType.REFUNDED,
            "pi_1",
            Decimal("3.00"),
            "re_2",
        ),
        (
            "refund.updated",
            {"id": "re_3", "payment_intent": "pi_1", "amount": 300, "status": "failed"},
            PaymentEventType.REFUND_FAILED,
            "pi_1",
            Decimal("3.00"),
            "re_3",
        ),
        (
            "charge.refunded",
            {
                "id": "ch_1",
                "payment_intent": "pi_1",
                "amount": 1000,
                "amount_refunded": 1000,
            },
            PaymentEventType.REFUNDED,
            "pi_1",
            Decimal("10.00"),
            "charge_ch_1",
        ),
        (
            "charge.refunded",
            {
                "id": "ch_2",
                "payment_intent": "pi_1",
                "amount": 1000,
                "amount_refunded": 400,
            },
            PaymentEventType.IGNORED,
            "pi_1",
            None,
            None,
        ),
        (
            "payment_intent.created",
            {"id": "pi_4"},
            PaymentEventType.IGNORED,
            "pi_4",
            None,
            None,
        ),
    ],
)
def test_stripe_webhook_event_normalization(
    provider: StripePaymentProvider,
    raw_type: str,
    obj: dict[str, Any],
    expected_type: PaymentEventType,
    reference: str,
    amount: Decimal | None,
    refund_reference: str | None,
) -> None:
    payload = _event(raw_type, obj)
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
        json.dumps({"id": "evt"}).encode(),
        json.dumps({"id": "evt", "type": "payment_intent.succeeded", "data": {}}).encode(),
        _event("payment_intent.succeeded", {}),
        _event("refund.created", {"payment_intent": "pi_1", "amount": 100}),
        _event("payment_intent.succeeded", {"id": "pi_1", "amount_received": "bad"}),
        _event("payment_intent.succeeded", {"id": "pi_1", "amount_received": -1}),
    ],
)
def test_stripe_webhook_rejects_malformed_payloads(
    provider: StripePaymentProvider, payload: bytes
) -> None:
    with pytest.raises(AppError) as exc:
        provider.parse_webhook(payload, _signature_header(payload))
    assert exc.value.code == "INVALID_WEBHOOK_PAYLOAD"
    assert exc.value.status_code == 400


def test_stripe_registry_options_and_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "stripe" in [spec.name for spec in list_providers()]
    settings = get_settings()

    monkeypatch.setattr(settings, "payment_provider_options", {})
    with pytest.raises(AppError) as exc:
        get_payment_provider("stripe")
    assert exc.value.code == "PAYMENT_PROVIDER_NOT_CONFIGURED"
    assert exc.value.status_code == 503

    for bad_options in (
        {"api_key": API_KEY, "webhook_tolerance_seconds": "abc"},
        {"api_key": API_KEY, "webhook_tolerance_seconds": "0"},
    ):
        monkeypatch.setattr(settings, "payment_provider_options", bad_options)
        with pytest.raises(AppError) as exc:
            get_payment_provider("stripe")
        assert exc.value.code == "PAYMENT_PROVIDER_NOT_CONFIGURED"

    monkeypatch.setattr(
        settings,
        "payment_provider_options",
        {"api_key": API_KEY, "api_base": "https://stripe.test", "webhook_tolerance_seconds": "60"},
    )
    configured = get_payment_provider("stripe")
    assert isinstance(configured, StripePaymentProvider)
    assert configured.capabilities.supports_refund is True
    assert configured.capabilities.supports_partial_refund is True
    assert configured.capabilities.supports_pix is True
    assert configured.capabilities.webhook_signature_header == "Stripe-Signature"


async def test_stripe_checkout_webhook_and_refund_end_to_end(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "payment_provider", "stripe")
    monkeypatch.setattr(settings, "payment_provider_options", {"api_key": API_KEY})
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        if request.url.path == "/v1/payment_intents":
            return httpx.Response(
                200,
                json={
                    "id": "pi_e2e",
                    "client_secret": "pi_e2e_secret",
                    "status": "requires_confirmation",
                },
                request=request,
            )
        if request.url.path == "/v1/refunds":
            form = parse_qs(request.content.decode())
            assert form["payment_intent"] == ["pi_e2e"]
            assert form["amount"] == ["10000"]
            return httpx.Response(
                200,
                json={"id": "re_e2e", "status": "succeeded", "amount": 10000},
                request=request,
            )
        return httpx.Response(404, request=request)

    _install_transport(monkeypatch, handler)
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="100.00")
    customer = auth_headers(await register_and_login(client, outbox, "stripe@example.com"))
    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)
    assert order["payment_provider"] == "stripe"
    assert order["payment_reference"] == "pi_e2e"
    assert order["payment_client_secret"] == "pi_e2e_secret"

    payload = _event(
        "payment_intent.succeeded",
        {"id": "pi_e2e", "amount_received": 10000},
        event_id="evt_stripe_paid",
    )
    webhook = await client.post(
        f"{API}/webhooks/payments/stripe",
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
    assert refund.json()["provider"] == "stripe"
    assert refund.json()["reference"] == "re_e2e"
    assert refund.json()["status"] == "succeeded"
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "refunded"
    assert detail["refunded_amount"] == "100.00"
    assert [request.url.path for request in requests] == [
        "/v1/payment_intents",
        "/v1/refunds",
    ]
