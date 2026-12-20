"""Cart, checkout, coupon, stock and payment webhook flows."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Product
from app.models.idempotency import IdempotencyKey
from app.models.order import Order
from app.schemas.order import OrderCreate
from tests.helpers import API, admin_tokens, auth_headers, register_and_login

WEBHOOK_SECRET = "test-webhook-secret"


async def _create_product(
    client: AsyncClient, headers: dict[str, str], *, stock: int = 10, price: str = "100.00"
) -> dict:
    response = await client.post(
        f"{API}/admin/products",
        headers=headers,
        json={"name": "Widget", "sku": "WGT-1", "price": price, "stock": stock},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _add_to_cart(
    client: AsyncClient, headers: dict[str, str], product_id: str, quantity: int = 1
) -> dict:
    response = await client.post(
        f"{API}/cart/items",
        headers=headers,
        json={"product_id": product_id, "quantity": quantity},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _checkout(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    coupon_code: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    extra = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    response = await client.post(
        f"{API}/orders",
        headers={**headers, **extra},
        json={
            "shipping_address": {
                "recipient": "Test Customer",
                "line1": "Rua A, 1",
                "city": "Sao Paulo",
                "state": "SP",
                "postal_code": "01000-000",
                "country": "BR",
            },
            "coupon_code": coupon_code,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _signed_webhook(event: dict) -> tuple[bytes, str]:
    payload = json.dumps(event).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    return payload, signature


async def test_full_checkout_with_coupon_and_webhook(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await _create_product(client, admin, stock=5, price="100.00")
    coupon = await client.post(
        f"{API}/admin/coupons",
        headers=admin,
        json={"code": "tenoff", "type": "percent", "value": "10.00"},
    )
    assert coupon.status_code == 201, coupon.text

    customer_tokens = await register_and_login(client, outbox, "buyer@example.com")
    customer = auth_headers(customer_tokens)
    await _add_to_cart(client, customer, product["id"], 2)

    order = await _checkout(client, customer, coupon_code="TENOFF")
    assert order["status"] == "pending_payment"
    assert order["subtotal"] == "200.00"
    assert order["discount_total"] == "20.00"
    assert order["total"] == "180.00"
    assert order["payment_client_secret"]
    assert len(order["items"]) == 1

    # Stock is reserved synchronously.
    refreshed = await client.get(f"{API}/products/widget")
    assert refreshed.json()["stock"] == 3

    # Cart is closed after checkout.
    cart = await client.get(f"{API}/cart", headers=customer)
    assert cart.json()["items"] == []

    event = {
        "id": "evt_paid_1",
        "type": "payment.succeeded",
        "data": {"reference": order["payment_reference"], "amount": order["total"]},
    }
    payload, signature = _signed_webhook(event)
    webhook = await client.post(
        f"{API}/webhooks/payments/fake",
        content=payload,
        headers={"X-Webhook-Signature": signature, "Content-Type": "application/json"},
    )
    assert webhook.status_code == 200, webhook.text

    paid = await client.get(f"{API}/orders/{order['id']}", headers=customer)
    assert paid.json()["status"] == "paid"
    assert paid.json()["paid_at"] is not None

    # Duplicate delivery is ignored but acknowledged.
    duplicate = await client.post(
        f"{API}/webhooks/payments/fake",
        content=payload,
        headers={"X-Webhook-Signature": signature, "Content-Type": "application/json"},
    )
    assert duplicate.status_code == 200
    assert "ignored" in duplicate.json()["detail"]


async def test_webhook_signature_is_verified(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    response = await client.post(
        f"{API}/webhooks/payments/fake",
        content=b'{"id":"evt_x","type":"payment.succeeded","data":{"reference":"fake_X"}}',
        headers={"X-Webhook-Signature": "invalid"},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "INVALID_SIGNATURE"


async def test_idempotent_checkout(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await _create_product(client, admin, stock=10)

    customer_tokens = await register_and_login(client, outbox, "idem@example.com")
    customer = auth_headers(customer_tokens)
    await _add_to_cart(client, customer, product["id"], 1)

    first = await _checkout(client, customer, idempotency_key="checkout-1")
    second = await _checkout(client, customer, idempotency_key="checkout-1")
    assert first["id"] == second["id"]

    orders = (await db.execute(select(Order))).scalars().all()
    assert len(orders) == 1

    # Same key with a different payload is rejected.
    response = await client.post(
        f"{API}/orders",
        headers={**customer, "Idempotency-Key": "checkout-1"},
        json={
            "shipping_address": {
                "recipient": "Other",
                "line1": "Rua B, 2",
                "city": "Rio",
                "state": "RJ",
                "postal_code": "20000-000",
                "country": "BR",
            }
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_idempotency_key_is_normalized_and_response_stored_atomically(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await _create_product(client, admin, stock=5)
    customer = auth_headers(await register_and_login(client, outbox, "idem-atomic@example.com"))
    await _add_to_cart(client, customer, product["id"], 1)

    first = await _checkout(client, customer, idempotency_key="  atomic-key  ")
    replay = await _checkout(client, customer, idempotency_key="atomic-key")
    assert first["id"] == replay["id"]

    db.expire_all()
    record = await db.scalar(select(IdempotencyKey).where(IdempotencyKey.key == "atomic-key"))
    assert record is not None
    assert record.response_status == 201
    assert record.response_body is not None
    assert record.response_body["id"] == first["id"]
    assert record.response_body["payment_client_secret"] == first["payment_client_secret"]


async def test_stale_in_progress_claim_is_reclaimed_but_fresh_claim_conflicts(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await _create_product(client, admin, stock=5)
    customer = auth_headers(await register_and_login(client, outbox, "idem-stale@example.com"))
    await _add_to_cart(client, customer, product["id"], 1)
    me = await client.get(f"{API}/users/me", headers=customer)
    user_id = uuid.UUID(me.json()["id"])

    payload = OrderCreate.model_validate(
        {
            "shipping_address": {
                "recipient": "Test Customer",
                "line1": "Rua A, 1",
                "city": "Sao Paulo",
                "state": "SP",
                "postal_code": "01000-000",
                "country": "BR",
            },
            "coupon_code": None,
        }
    )
    request_hash = hashlib.sha256(payload.model_dump_json().encode("utf-8")).hexdigest()
    claim = IdempotencyKey(
        user_id=user_id,
        key="stale-checkout",
        request_hash=request_hash,
        created_at=datetime.now(UTC),
    )
    db.add(claim)
    await db.commit()

    fresh = await client.post(
        f"{API}/orders",
        headers={**customer, "Idempotency-Key": "stale-checkout"},
        json=payload.model_dump(mode="json"),
    )
    assert fresh.status_code == 409
    assert fresh.json()["code"] == "IDEMPOTENCY_REQUEST_IN_PROGRESS"

    claim.created_at = datetime.now(UTC) - timedelta(hours=1)
    await db.commit()

    retried = await client.post(
        f"{API}/orders",
        headers={**customer, "Idempotency-Key": "stale-checkout"},
        json=payload.model_dump(mode="json"),
    )
    assert retried.status_code == 201, retried.text
    order_id = retried.json()["id"]

    db.expire_all()
    stored = await db.scalar(select(IdempotencyKey).where(IdempotencyKey.key == "stale-checkout"))
    assert stored is not None
    assert stored.response_status == 201
    assert stored.response_body is not None
    assert stored.response_body["id"] == order_id


async def test_insufficient_stock_and_cancel_restores(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await _create_product(client, admin, stock=2)

    customer_tokens = await register_and_login(client, outbox, "stock@example.com")
    customer = auth_headers(customer_tokens)
    await _add_to_cart(client, customer, product["id"], 2)

    # Simulate another sale draining stock after the cart was filled.
    row = (await db.execute(select(Product).where(Product.id == product["id"]))).scalar_one()
    row.stock = 0
    await db.commit()

    response = await client.post(
        f"{API}/orders",
        headers=customer,
        json={
            "shipping_address": {
                "recipient": "Test",
                "line1": "Rua C, 3",
                "city": "Curitiba",
                "state": "PR",
                "postal_code": "80000-000",
                "country": "BR",
            }
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "INSUFFICIENT_STOCK"

    # Restore stock and checkout, then cancel to verify compensation.
    row.stock = 2
    await db.commit()
    order = await _checkout(client, customer)
    cancelled = await client.post(f"{API}/orders/{order['id']}/cancel", headers=customer)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    refreshed = await client.get(f"{API}/products/widget")
    assert refreshed.json()["stock"] == 2

    again = await client.post(f"{API}/orders/{order['id']}/cancel", headers=customer)
    assert again.status_code == 409


async def test_order_totals_use_server_side_prices(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await _create_product(client, admin, stock=3, price="19.99")

    customer_tokens = await register_and_login(client, outbox, "price@example.com")
    customer = auth_headers(customer_tokens)
    await _add_to_cart(client, customer, product["id"], 3)

    order = await _checkout(client, customer)
    assert Decimal(order["total"]) == Decimal("59.97")
