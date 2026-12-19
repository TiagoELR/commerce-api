"""Refund lifecycle: admin refunds, partial refunds, webhooks and events."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from prometheus_client import generate_latest
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.audit import AuditLog
from app.models.enums import RefundStatus
from app.models.refund import Refund
from app.payments.base import (
    PaymentCapabilities,
    PaymentEventData,
    PaymentEventType,
    PaymentIntent,
    PaymentProvider,
    RefundResult,
)
from app.payments.registry import ProviderSpec, register_provider, unregister_provider
from tests.helpers import (
    API,
    add_to_cart,
    admin_tokens,
    auth_headers,
    checkout,
    create_product,
    register_and_login,
)
from tests.test_webhooks import create_endpoint, webhook_messages

WEBHOOK_SECRET = "test-webhook-secret"
REFUND_EVENTS = ["order.refunded", "payment.refunded"]


def _metric(name: str, **labels: str) -> float:
    for family in text_string_to_metric_families(generate_latest().decode()):
        for sample in family.samples:
            if sample.name == name and all(sample.labels.get(k) == v for k, v in labels.items()):
                return float(sample.value)
    return 0.0


def _signed_payment_event(event: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    payload = json.dumps(event).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    return payload, {
        "X-Webhook-Signature": signature,
        "Content-Type": "application/json",
    }


async def _post_fake_event(client: AsyncClient, event: dict[str, Any]) -> None:
    payload, headers = _signed_payment_event(event)
    response = await client.post(f"{API}/webhooks/payments/fake", content=payload, headers=headers)
    assert response.status_code == 200, response.text


async def _paid_order(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    *,
    email: str = "refund@example.com",
    price: str = "100.00",
) -> tuple[dict[str, str], dict[str, str], dict[str, Any], dict[str, Any]]:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    suffix = uuid.uuid4().hex[:8]
    product = await create_product(
        client, admin, name=f"Widget {suffix}", sku=f"SKU-{suffix}", stock=5, price=price
    )
    customer = auth_headers(await register_and_login(client, outbox, email))
    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)
    await _post_fake_event(
        client,
        {
            "id": f"evt_paid_{uuid.uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"reference": order["payment_reference"], "amount": order["total"]},
        },
    )
    return admin, customer, order, product


class _CustomProvider(PaymentProvider):
    name = "custom-refund"
    capabilities = PaymentCapabilities(
        supports_refund=True,
        supports_partial_refund=True,
        webhook_signature_header="X-Test-Signature",
    )

    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent:
        return PaymentIntent(
            reference=f"{self.name}_{order_number}",
            client_secret="test_secret",
            status="requires_confirmation",
        )

    def parse_webhook(self, payload: bytes, headers: Mapping[str, str]) -> PaymentEventData:
        body = json.loads(payload)
        data = body["data"]
        raw_type = body["type"]
        event_type = {
            "payment.succeeded": PaymentEventType.SUCCEEDED,
            "payment.failed": PaymentEventType.FAILED,
            "payment.refunded": PaymentEventType.REFUNDED,
            "payment.refund_failed": PaymentEventType.REFUND_FAILED,
        }.get(raw_type, PaymentEventType.IGNORED)
        raw_amount = data.get("amount")
        return PaymentEventData(
            id=str(body["id"]),
            type=event_type,
            reference=str(data["reference"]),
            raw=body,
            raw_type=raw_type,
            amount=Decimal(str(raw_amount)) if raw_amount is not None else None,
            refund_reference=data.get("refund_reference"),
        )

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        return RefundResult(
            reference=f"refund_{uuid.uuid4().hex[:8]}",
            status="refunded",
            amount=amount,
        )


class _NoRefundProvider(_CustomProvider):
    name = "norefund"
    capabilities = PaymentCapabilities(
        supports_refund=False,
        supports_partial_refund=False,
        webhook_signature_header="X-Test-Signature",
    )


class _FullOnlyRefundProvider(_CustomProvider):
    name = "fullonlyrefund"
    capabilities = PaymentCapabilities(
        supports_refund=True,
        supports_partial_refund=False,
        webhook_signature_header="X-Test-Signature",
    )
    calls = 0

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        type(self).calls += 1
        return RefundResult(reference="re_full_1", status="succeeded", amount=amount)


class _FailingRefundProvider(_CustomProvider):
    name = "failingrefund"

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        raise RuntimeError("refund gateway exploded")


class _SlowRefundProvider(_CustomProvider):
    name = "slowrefund"

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        await asyncio.sleep(30)
        return RefundResult(reference="late", status="succeeded", amount=amount)


class _PendingRefundProvider(_CustomProvider):
    name = "pendingrefund"

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        return RefundResult(reference="re_pending_1", status="pending", amount=amount)


class _CountingRefundProvider(_CustomProvider):
    name = "countingrefund"
    calls = 0

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        type(self).calls += 1
        return RefundResult(
            reference=f"re_count_{type(self).calls}",
            status="succeeded",
            amount=amount,
            currency=currency,
        )


class _RejectingRefundProvider(_CustomProvider):
    name = "rejectingrefund"

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        return RefundResult(
            reference="re_rejected_1",
            status="failed",
            amount=amount,
            currency=currency,
        )


class _MismatchedResultRefundProvider(_CustomProvider):
    name = "mismatchedrefund"

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        return RefundResult(
            reference="re_mismatch_1",
            status="succeeded",
            amount=amount + Decimal("1.00"),
            currency=currency,
        )


class _WrongCurrencyRefundProvider(_CustomProvider):
    name = "wrongcurrencyrefund"

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        return RefundResult(
            reference="re_currency_1",
            status="succeeded",
            amount=amount,
            currency="USD",
        )


@contextmanager
def _use_provider(
    monkeypatch: pytest.MonkeyPatch, provider_cls: type[_CustomProvider]
) -> Iterator[type[_CustomProvider]]:
    spec = ProviderSpec(
        name=provider_cls.name,
        factory=lambda _config: provider_cls(),
        capabilities=provider_cls.capabilities,
    )
    register_provider(spec, override=True)
    monkeypatch.setattr(get_settings(), "payment_provider", provider_cls.name)
    try:
        yield provider_cls
    finally:
        unregister_provider(provider_cls.name)


async def _custom_order(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    *,
    email: str = "custom@example.com",
    price: str = "100.00",
    mark_paid: bool = True,
    admin: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, Any]]:
    if admin is None:
        admin = auth_headers(await admin_tokens(client, outbox, db))
    suffix = uuid.uuid4().hex[:8]
    product = await create_product(
        client,
        admin,
        name=f"Widget {suffix}",
        sku=f"SKU-{suffix}",
        stock=5,
        price=price,
    )
    customer = auth_headers(await register_and_login(client, outbox, email))
    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)
    if mark_paid:
        response = await client.patch(
            f"{API}/admin/orders/{order['id']}/status",
            headers=admin,
            json={"status": "paid"},
        )
        assert response.status_code == 200, response.text
        order = response.json()
    return admin, customer, order


async def test_full_refund_admin_flow_audit_and_events(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin, customer, order, _ = await _paid_order(client, outbox, db)
    await create_endpoint(client, customer, events=REFUND_EVENTS)

    response = await client.post(
        f"{API}/admin/orders/{order['id']}/refund",
        headers=admin,
        json={"reason": "customer request"},
    )
    assert response.status_code == 201, response.text
    refund = response.json()
    assert refund["order_id"] == order["id"]
    assert refund["provider"] == "fake"
    assert refund["reference"].startswith("refund_fake_")
    assert refund["amount"] == "100.00"
    assert refund["currency"] == "BRL"
    assert refund["status"] == "succeeded"
    assert refund["reason"] == "customer request"
    assert refund["created_by_id"] is not None

    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "refunded"
    assert detail["refunded_amount"] == "100.00"
    assert detail["refunded_at"] is not None

    listed = await client.get(f"{API}/admin/orders/{order['id']}/refunds", headers=admin)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [refund["id"]]

    audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "order.refunded",
            AuditLog.resource_id == order["id"],
        )
    )
    assert audit is not None
    assert audit.details["refund_id"] == refund["id"]
    assert audit.details["amount"] == "100.00"
    assert audit.details["status"] == "succeeded"

    pending = [message for message in await webhook_messages() if message.status == "pending"]
    assert {message.payload["event"] for message in pending} == {
        "order.refunded",
        "payment.refunded",
    }
    for message in pending:
        assert message.payload["data"]["status"] == "refunded"
        assert message.payload["data"]["refund"]["amount"] == "100.00"
        assert message.payload["data"]["refund"]["id"] == refund["id"]

    again = await client.post(f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={})
    assert again.status_code == 409
    assert again.json()["code"] == "ORDER_NOT_REFUNDABLE"
    direct = await client.patch(
        f"{API}/admin/orders/{order['id']}/status",
        headers=admin,
        json={"status": "refunded"},
    )
    assert direct.status_code == 409
    assert direct.json()["code"] == "REFUND_ENDPOINT_REQUIRED"


async def test_partial_refunds_and_validation(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin, customer, order, _ = await _paid_order(client, outbox, db, price="100.00")
    await create_endpoint(client, customer, events=REFUND_EVENTS)

    partial = await client.post(
        f"{API}/admin/orders/{order['id']}/refund",
        headers=admin,
        json={"amount": "30.00", "reason": "damaged item"},
    )
    assert partial.status_code == 201, partial.text
    assert partial.json()["status"] == "succeeded"
    assert partial.json()["amount"] == "30.00"

    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "paid"
    assert detail["refunded_amount"] == "30.00"
    assert detail["refunded_at"] is None

    pending = [message for message in await webhook_messages() if message.status == "pending"]
    assert [message.payload["event"] for message in pending] == ["payment.refunded"]

    too_much = await client.post(
        f"{API}/admin/orders/{order['id']}/refund",
        headers=admin,
        json={"amount": "80.00"},
    )
    assert too_much.status_code == 409
    assert too_much.json()["code"] == "REFUND_AMOUNT_EXCEEDS_REMAINING"

    invalid = await client.post(
        f"{API}/admin/orders/{order['id']}/refund",
        headers=admin,
        json={"amount": "0"},
    )
    assert invalid.status_code == 422

    rest = await client.post(f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={})
    assert rest.status_code == 201, rest.text
    assert rest.json()["amount"] == "70.00"

    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "refunded"
    assert detail["refunded_amount"] == "100.00"
    assert detail["refunded_at"] is not None

    events = [
        message.payload["event"]
        for message in await webhook_messages()
        if message.status == "pending"
    ]
    assert events.count("payment.refunded") == 2
    assert events.count("order.refunded") == 1

    listed = await client.get(f"{API}/admin/orders/{order['id']}/refunds", headers=admin)
    assert [item["status"] for item in listed.json()] == ["succeeded", "succeeded"]
    assert [item["amount"] for item in listed.json()] == ["30.00", "70.00"]


async def test_refund_preconditions_and_admin_only(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="100.00")
    customer_tokens = await register_and_login(client, outbox, "pending@example.com")
    customer = auth_headers(customer_tokens)
    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)

    forbidden = await client.post(
        f"{API}/admin/orders/{order['id']}/refund", headers=customer, json={}
    )
    assert forbidden.status_code == 403
    unauth = await client.post(f"{API}/admin/orders/{order['id']}/refund", json={})
    assert unauth.status_code == 401
    missing = await client.post(f"{API}/admin/orders/{uuid.uuid4()}/refund", headers=admin, json={})
    assert missing.status_code == 404
    assert missing.json()["code"] == "ORDER_NOT_FOUND"

    not_paid = await client.post(f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={})
    assert not_paid.status_code == 409
    assert not_paid.json()["code"] == "ORDER_NOT_REFUNDABLE"

    paid = await client.patch(
        f"{API}/admin/orders/{order['id']}/status",
        headers=admin,
        json={"status": "paid"},
    )
    assert paid.status_code == 200
    direct = await client.patch(
        f"{API}/admin/orders/{order['id']}/status",
        headers=admin,
        json={"status": "refunded"},
    )
    assert direct.status_code == 409
    assert direct.json()["code"] == "REFUND_ENDPOINT_REQUIRED"


async def test_refund_requires_provider_capability_and_partial_support(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _use_provider(monkeypatch, _NoRefundProvider):
        admin, customer, order = await _custom_order(
            client, outbox, db, email="norefund@example.com"
        )
        response = await client.post(
            f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={}
        )
    assert response.status_code == 501
    assert response.json()["code"] == "UNSUPPORTED_PAYMENT_OPERATION"
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "paid"
    assert detail["refunded_amount"] == "0.00"

    _FullOnlyRefundProvider.calls = 0
    with _use_provider(monkeypatch, _FullOnlyRefundProvider):
        admin, _, order = await _custom_order(
            client, outbox, db, email="fullonly@example.com", admin=admin
        )
        partial = await client.post(
            f"{API}/admin/orders/{order['id']}/refund",
            headers=admin,
            json={"amount": "10.00"},
        )
        assert partial.status_code == 501
        assert partial.json()["code"] == "UNSUPPORTED_PAYMENT_OPERATION"
        full = await client.post(f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={})
        assert full.status_code == 201, full.text
        assert full.json()["amount"] == "100.00"
    assert _FullOnlyRefundProvider.calls == 1


async def test_refund_provider_failure_and_timeout_rollback(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error_before = _metric(
        "commerce_payment_refunds_total", provider="failingrefund", result="error"
    )
    with _use_provider(monkeypatch, _FailingRefundProvider):
        admin, customer, order = await _custom_order(
            client, outbox, db, email="failrefund@example.com"
        )
        failed = await client.post(
            f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={}
        )
    assert failed.status_code == 502
    assert failed.json()["code"] == "PAYMENT_PROVIDER_ERROR"
    assert (
        _metric("commerce_payment_refunds_total", provider="failingrefund", result="error")
        == error_before + 1
    )
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "paid"
    assert detail["refunded_amount"] == "0.00"
    failed_row = await db.scalar(select(Refund).where(Refund.order_id == uuid.UUID(order["id"])))
    assert failed_row is not None
    assert failed_row.status is RefundStatus.FAILED

    timeout_before = _metric(
        "commerce_payment_refunds_total", provider="slowrefund", result="timeout"
    )
    with _use_provider(monkeypatch, _SlowRefundProvider):
        admin, customer, order = await _custom_order(
            client, outbox, db, email="slowrefund@example.com", admin=admin
        )
        monkeypatch.setattr(get_settings(), "payment_provider_timeout_seconds", 0.01)
        timed_out = await client.post(
            f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={}
        )
    assert timed_out.status_code == 502
    assert timed_out.json()["detail"] == "Payment provider timed out"
    assert (
        _metric("commerce_payment_refunds_total", provider="slowrefund", result="timeout")
        == timeout_before + 1
    )
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "paid"
    assert detail["refunded_amount"] == "0.00"
    timeout_row = await db.scalar(select(Refund).where(Refund.order_id == uuid.UUID(order["id"])))
    assert timeout_row is not None
    assert timeout_row.status is RefundStatus.FAILED


async def test_pending_refund_is_reconciled_by_webhook(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _use_provider(monkeypatch, _PendingRefundProvider):
        admin, customer, order = await _custom_order(
            client, outbox, db, email="pendingrefund@example.com"
        )
        response = await client.post(
            f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={}
        )
        assert response.status_code == 201, response.text
        refund = response.json()
        assert refund["status"] == "pending"
        detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
        assert detail["status"] == "paid"
        assert detail["refunded_amount"] == "0.00"

        event = {
            "id": "evt_refund_pending_1",
            "type": "payment.refunded",
            "data": {
                "reference": order["payment_reference"],
                "amount": "100.00",
                "refund_reference": "re_pending_1",
            },
        }
        payload = json.dumps(event).encode()
        hook = await client.post(
            f"{API}/webhooks/payments/pendingrefund",
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert hook.status_code == 200, hook.text
        assert hook.json()["detail"] == "processed"

        detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
        assert detail["status"] == "refunded"
        assert detail["refunded_amount"] == "100.00"
        assert detail["refunded_at"] is not None

        listed = await client.get(f"{API}/admin/orders/{order['id']}/refunds", headers=admin)
        rows = listed.json()
        assert len(rows) == 1
        assert rows[0]["id"] == refund["id"]
        assert rows[0]["status"] == "succeeded"

        # The same delivery is deduplicated by event id, and a new event for
        # the same provider refund reference is ignored without double counting.
        duplicate = await client.post(
            f"{API}/webhooks/payments/pendingrefund",
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert duplicate.status_code == 200
        assert "duplicate" in duplicate.json()["detail"]
        other_event = {**event, "id": "evt_refund_pending_2"}
        repeated = await client.post(
            f"{API}/webhooks/payments/pendingrefund",
            content=json.dumps(other_event).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert repeated.status_code == 200
        detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
        assert detail["refunded_amount"] == "100.00"
        assert await db.scalar(select(func.count()).select_from(Refund)) == 1
        stored = await db.scalar(select(Refund))
        assert stored is not None
        assert stored.status is RefundStatus.SUCCEEDED


async def test_refund_idempotency_key_replays_and_persists(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CountingRefundProvider.calls = 0
    with _use_provider(monkeypatch, _CountingRefundProvider):
        admin, customer, order = await _custom_order(
            client, outbox, db, email="idemrefund@example.com"
        )
        headers = {**admin, "Idempotency-Key": "refund-request-1"}
        first = await client.post(
            f"{API}/admin/orders/{order['id']}/refund",
            headers=headers,
            json={"amount": "40.00", "reason": "manual"},
        )
        assert first.status_code == 201, first.text
        second = await client.post(
            f"{API}/admin/orders/{order['id']}/refund",
            headers=headers,
            json={"amount": "40.00", "reason": "manual"},
        )
        assert second.status_code == 201, second.text
        assert second.json()["id"] == first.json()["id"]
        assert _CountingRefundProvider.calls == 1

        conflict = await client.post(
            f"{API}/admin/orders/{order['id']}/refund",
            headers=headers,
            json={"amount": "10.00"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    stored = await db.scalar(select(Refund).where(Refund.id == uuid.UUID(first.json()["id"])))
    assert stored is not None
    assert stored.idempotency_key == "refund-request-1"
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["refunded_amount"] == "40.00"


async def test_pending_refund_reserves_balance_and_failure_releases_it(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _use_provider(monkeypatch, _PendingRefundProvider):
        admin, customer, order = await _custom_order(
            client, outbox, db, email="reserve@example.com"
        )
        pending = await client.post(
            f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={}
        )
        assert pending.status_code == 201, pending.text
        assert pending.json()["status"] == "pending"
        refund_id = pending.json()["id"]

        # The pending amount is reserved: a second full/partial refund is rejected.
        blocked = await client.post(
            f"{API}/admin/orders/{order['id']}/refund",
            headers=admin,
            json={"amount": "10.00"},
        )
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "ORDER_NOT_REFUNDABLE"

        failed_event = {
            "id": "evt_refund_failed_1",
            "type": "payment.refund_failed",
            "data": {
                "reference": order["payment_reference"],
                "amount": "100.00",
                "refund_reference": "re_pending_1",
            },
        }
        response = await client.post(
            f"{API}/webhooks/payments/pendingrefund",
            content=json.dumps(failed_event).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["detail"] == "processed"

        stored = await db.scalar(select(Refund).where(Refund.id == uuid.UUID(refund_id)))
        assert stored is not None
        assert stored.status is RefundStatus.FAILED
        retry = await client.post(
            f"{API}/admin/orders/{order['id']}/refund",
            headers=admin,
            json={"amount": "40.00"},
        )
        assert retry.status_code == 201, retry.text
        assert retry.json()["status"] == "pending"
        detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
        assert detail["status"] == "paid"
        assert detail["refunded_amount"] == "0.00"


@pytest.mark.parametrize(
    "provider_cls",
    [_RejectingRefundProvider, _MismatchedResultRefundProvider, _WrongCurrencyRefundProvider],
)
async def test_refund_provider_failed_or_invalid_result_is_persisted_as_failed(
    client: AsyncClient,
    outbox: dict[str, str],
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    provider_cls: type[_CustomProvider],
) -> None:
    with _use_provider(monkeypatch, provider_cls):
        admin, customer, order = await _custom_order(
            client, outbox, db, email=f"{provider_cls.name}@example.com"
        )
        response = await client.post(
            f"{API}/admin/orders/{order['id']}/refund", headers=admin, json={}
        )
    assert response.status_code == 502
    assert response.json()["code"] == "PAYMENT_PROVIDER_ERROR"
    stored = await db.scalar(select(Refund).where(Refund.order_id == uuid.UUID(order["id"])))
    assert stored is not None
    assert stored.status is RefundStatus.FAILED
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "paid"
    assert detail["refunded_amount"] == "0.00"


async def test_refunded_webhook_partial_full_and_invalid_amounts(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    _, customer, order, _ = await _paid_order(client, outbox, db, email="hookrefund@example.com")
    reference = order["payment_reference"]

    partial = {
        "id": "evt_refund_partial_1",
        "type": "payment.refunded",
        "data": {"reference": reference, "amount": "40.00", "refund_reference": "re_1"},
    }
    await _post_fake_event(client, partial)
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "paid"
    assert detail["refunded_amount"] == "40.00"

    oversized = {
        "id": "evt_refund_oversized",
        "type": "payment.refunded",
        "data": {"reference": reference, "amount": "70.00", "refund_reference": "re_bad"},
    }
    await _post_fake_event(client, oversized)
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["refunded_amount"] == "40.00"
    assert await db.scalar(select(func.count()).select_from(Refund)) == 1

    rest = {
        "id": "evt_refund_partial_2",
        "type": "payment.refunded",
        "data": {"reference": reference, "amount": "60.00", "refund_reference": "re_2"},
    }
    await _post_fake_event(client, rest)
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "refunded"
    assert detail["refunded_amount"] == "100.00"
    assert detail["refunded_at"] is not None

    extra = {
        "id": "evt_refund_extra",
        "type": "payment.refunded",
        "data": {"reference": reference, "amount": "10.00", "refund_reference": "re_3"},
    }
    await _post_fake_event(client, extra)
    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["refunded_amount"] == "100.00"
    assert await db.scalar(select(func.count()).select_from(Refund)) == 2

    invalid_payload = {
        "id": "evt_refund_invalid_amount",
        "type": "payment.refunded",
        "data": {"reference": reference, "amount": "-5.00"},
    }
    payload, headers = _signed_payment_event(invalid_payload)
    invalid = await client.post(f"{API}/webhooks/payments/fake", content=payload, headers=headers)
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "INVALID_WEBHOOK_PAYLOAD"
