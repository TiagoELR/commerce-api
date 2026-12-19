"""Order listing, webhook edge cases and checkout preconditions."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid

from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import PaymentEvent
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

WEBHOOK_SECRET = "test-webhook-secret"


def _signed(event: dict) -> tuple[bytes, str]:
    payload = json.dumps(event).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    return payload, signature


async def _post_webhook(
    client: AsyncClient, event: dict, *, provider: str = "fake", signature: str | None = None
) -> Response:
    payload, computed = _signed(event)
    return await client.post(
        f"{API}/webhooks/payments/{provider}",
        content=payload,
        headers={
            "X-Webhook-Signature": signature or computed,
            "Content-Type": "application/json",
        },
    )


async def test_order_listing_and_user_isolation(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="30.00")
    buyer = auth_headers(await register_and_login(client, outbox, "buyer@example.com"))
    other = auth_headers(await register_and_login(client, outbox, "other@example.com"))

    await add_to_cart(client, buyer, product["id"], 2)
    order = await checkout(client, buyer)

    mine = await client.get(f"{API}/orders", headers=buyer)
    assert mine.status_code == 200
    assert mine.json()["total"] == 1
    assert mine.json()["items"][0]["id"] == order["id"]

    theirs = await client.get(f"{API}/orders", headers=other)
    assert theirs.json()["total"] == 0

    detail = await client.get(f"{API}/orders/{order['id']}", headers=buyer)
    assert detail.status_code == 200
    assert detail.json()["shipping_address"]["recipient"] == "Test Customer"
    assert detail.json()["items"][0]["line_total"] == "60.00"

    hidden = await client.get(f"{API}/orders/{order['id']}", headers=other)
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "ORDER_NOT_FOUND"

    cancel = await client.post(f"{API}/orders/{order['id']}/cancel", headers=other)
    assert cancel.status_code == 404


async def test_checkout_requires_items_and_available_products(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=3)
    customer = auth_headers(await register_and_login(client, outbox, "empty@example.com"))

    empty = await client.post(
        f"{API}/orders",
        headers=customer,
        json={"shipping_address": shipping_address()},
    )
    assert empty.status_code == 409
    assert empty.json()["code"] == "CART_EMPTY"

    await add_to_cart(client, customer, product["id"], 1)
    await client.delete(f"{API}/admin/products/{product['id']}", headers=admin)
    unavailable = await client.post(
        f"{API}/orders",
        headers=customer,
        json={"shipping_address": shipping_address()},
    )
    assert unavailable.status_code == 409
    assert unavailable.json()["code"] == "PRODUCT_UNAVAILABLE"

    # Nothing was reserved and the cart was not closed.
    stored = await client.get(f"{API}/admin/products", headers=admin)
    item = next(row for row in stored.json()["items"] if row["id"] == product["id"])
    assert item["stock"] == 3
    cart = await client.get(f"{API}/cart", headers=customer)
    assert len(cart.json()["items"]) == 1


async def test_failed_webhook_cancels_and_restores_stock(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="40.00")
    customer = auth_headers(await register_and_login(client, outbox, "fail@example.com"))
    await add_to_cart(client, customer, product["id"], 2)
    order = await checkout(client, customer)
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 3

    failed_event = {
        "id": "evt_failed_1",
        "type": "payment.failed",
        "data": {"reference": order["payment_reference"], "amount": order["total"]},
    }
    failed = await _post_webhook(client, failed_event)
    assert failed.status_code == 200
    assert failed.json()["detail"] == "processed"

    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "cancelled"
    assert detail["cancelled_at"] is not None
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 5

    duplicate = await _post_webhook(client, failed_event)
    assert duplicate.status_code == 200
    assert "duplicate" in duplicate.json()["detail"]
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 5

    late_success = {
        "id": "evt_success_late",
        "type": "payment.succeeded",
        "data": {"reference": order["payment_reference"], "amount": order["total"]},
    }
    late = await _post_webhook(client, late_success)
    assert late.status_code == 200
    late_order = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    # A captured payment for a cancelled order is reconciled with a refund.
    assert late_order["status"] == "refunded"
    assert late_order["refunded_amount"] == order["total"]
    assert late_order["refunded_at"] is not None
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 5


async def test_refunded_ignored_and_orphan_webhooks(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="25.00")
    customer = auth_headers(await register_and_login(client, outbox, "events@example.com"))
    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)

    for event_id, raw_type in (
        ("evt_pending", "payment.pending"),
        ("evt_refunded", "payment.refunded"),
    ):
        event = {
            "id": event_id,
            "type": raw_type,
            "data": {"reference": order["payment_reference"], "amount": order["total"]},
        }
        response = await _post_webhook(client, event)
        assert response.status_code == 200, response.text
        assert response.json()["detail"] == "processed"
        detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
        assert detail["status"] == "pending_payment"
        assert detail["paid_at"] is None

    orphan_event = {
        "id": "evt_orphan",
        "type": "payment.succeeded",
        "data": {"reference": "fake_DOES-NOT-EXIST", "amount": "10.00"},
    }
    # Orphan events are not committed as processed: the provider must retry.
    orphan = await _post_webhook(client, orphan_event)
    assert orphan.status_code == 503
    assert orphan.json()["code"] == "WEBHOOK_ORDER_NOT_FOUND"

    orphan_dup = await _post_webhook(client, orphan_event)
    assert orphan_dup.status_code == 503

    count = await db.scalar(select(func.count()).select_from(PaymentEvent))
    assert count == 2


async def test_webhook_rejects_malformed_payload_and_unknown_provider(
    client: AsyncClient,
) -> None:
    malformed = b'{"id":"evt_bad"}'
    signature = hmac.new(WEBHOOK_SECRET.encode(), malformed, hashlib.sha256).hexdigest()
    response = await client.post(
        f"{API}/webhooks/payments/fake",
        content=malformed,
        headers={"X-Webhook-Signature": signature, "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_WEBHOOK_PAYLOAD"

    unknown = await _post_webhook(
        client,
        {
            "id": "evt_unknown",
            "type": "payment.succeeded",
            "data": {"reference": "fake_ORD-1"},
        },
        provider="unknown-gateway",
    )
    assert unknown.status_code == 400
    assert unknown.json()["code"] == "UNSUPPORTED_PAYMENT_PROVIDER"


async def test_order_cancel_unknown_order(client: AsyncClient, outbox: dict[str, str]) -> None:
    customer = auth_headers(await register_and_login(client, outbox, "nobody@example.com"))
    response = await client.post(f"{API}/orders/{uuid.uuid4()}/cancel", headers=customer)
    assert response.status_code == 404
    assert response.json()["code"] == "ORDER_NOT_FOUND"
