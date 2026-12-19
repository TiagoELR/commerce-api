"""Concurrency invariants: overselling, coupon limits, webhooks and idempotency."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid

from httpx import AsyncClient
from sqlalchemy import func, select

from app.db.session import SessionFactory
from app.models.cart import Cart
from app.models.coupon import Coupon
from app.models.idempotency import StockMovement
from app.models.order import Order, PaymentEvent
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


async def _post_orders(client: AsyncClient, headers: dict[str, str], **kwargs: object):
    return await client.post(
        f"{API}/orders",
        headers=headers,
        json={"shipping_address": shipping_address(), **kwargs},
    )


async def test_concurrent_checkout_cannot_oversell(
    client: AsyncClient, outbox: dict[str, str], db
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=1, price="99.00")
    first = auth_headers(await register_and_login(client, outbox, "a@example.com"))
    second = auth_headers(await register_and_login(client, outbox, "b@example.com"))
    await add_to_cart(client, first, product["id"], 1)
    await add_to_cart(client, second, product["id"], 1)

    responses = await asyncio.gather(
        _post_orders(client, first),
        _post_orders(client, second),
    )
    assert sorted(r.status_code for r in responses) == [201, 409]
    conflict = next(r for r in responses if r.status_code == 409)
    assert conflict.json()["code"] == "INSUFFICIENT_STOCK"

    detail = await client.get(f"{API}/products/{product['slug']}")
    assert detail.json()["stock"] == 0
    async with SessionFactory() as session:
        order_count = await session.scalar(select(func.count()).select_from(Order))
    assert order_count == 1


async def test_concurrent_coupon_redemption_respects_max_uses(
    client: AsyncClient, outbox: dict[str, str], db
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    first_product = await create_product(client, admin, name="One", sku="ONE-1", stock=5)
    second_product = await create_product(client, admin, name="Two", sku="TWO-1", stock=5)
    coupon = await client.post(
        f"{API}/admin/coupons",
        headers=admin,
        json={"code": "ONLYONE", "type": "fixed", "value": "10.00", "max_uses": 1},
    )
    assert coupon.status_code == 201, coupon.text
    coupon_id = coupon.json()["id"]

    first = auth_headers(await register_and_login(client, outbox, "c1@example.com"))
    second = auth_headers(await register_and_login(client, outbox, "c2@example.com"))
    await add_to_cart(client, first, first_product["id"], 1)
    await add_to_cart(client, second, second_product["id"], 1)

    responses = await asyncio.gather(
        _post_orders(client, first, coupon_code="ONLYONE"),
        _post_orders(client, second, coupon_code="ONLYONE"),
    )
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201, 422]
    rejected = next(r for r in responses if r.status_code == 422)
    assert rejected.json()["code"] == "COUPON_EXHAUSTED"

    async with SessionFactory() as session:
        stored_coupon = await session.get(Coupon, uuid.UUID(coupon_id))
        assert stored_coupon is not None
        assert stored_coupon.uses == 1
        order_count = await session.scalar(select(func.count()).select_from(Order))
    assert order_count == 1


async def test_concurrent_duplicate_webhooks_processed_once(
    client: AsyncClient, outbox: dict[str, str], db
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="50.00")
    customer = auth_headers(await register_and_login(client, outbox, "hook@example.com"))
    await add_to_cart(client, customer, product["id"], 2)
    order = await checkout(client, customer)

    event = {
        "id": "evt_concurrent_1",
        "type": "payment.succeeded",
        "data": {"reference": order["payment_reference"], "amount": order["total"]},
    }
    payload, signature = _signed(event)

    async def deliver():
        return await client.post(
            f"{API}/webhooks/payments/fake",
            content=payload,
            headers={
                "X-Webhook-Signature": signature,
                "Content-Type": "application/json",
            },
        )

    responses = await asyncio.gather(deliver(), deliver())
    assert [r.status_code for r in responses] == [200, 200]
    details = sorted(r.json()["detail"] for r in responses)
    assert details == ["ignored (duplicate event)", "processed"]

    async with SessionFactory() as session:
        stored = await session.get(Order, uuid.UUID(order["id"]))
        assert stored is not None
        assert stored.status.value == "paid"
        events = await session.scalar(select(func.count()).select_from(PaymentEvent))
    assert events == 1
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 3


async def test_cancel_and_failed_webhook_restore_stock_once(
    client: AsyncClient, outbox: dict[str, str], db
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="20.00")
    customer = auth_headers(await register_and_login(client, outbox, "race@example.com"))
    await add_to_cart(client, customer, product["id"], 2)
    order = await checkout(client, customer)

    event = {
        "id": "evt_failed_race",
        "type": "payment.failed",
        "data": {"reference": order["payment_reference"], "amount": order["total"]},
    }
    payload, signature = _signed(event)

    async def webhook():
        return await client.post(
            f"{API}/webhooks/payments/fake",
            content=payload,
            headers={
                "X-Webhook-Signature": signature,
                "Content-Type": "application/json",
            },
        )

    async def cancel():
        return await client.post(f"{API}/orders/{order['id']}/cancel", headers=customer)

    webhook_response, cancel_response = await asyncio.gather(webhook(), cancel())
    assert webhook_response.status_code == 200
    assert cancel_response.status_code in (200, 409)

    detail = (await client.get(f"{API}/orders/{order['id']}", headers=customer)).json()
    assert detail["status"] == "cancelled"
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 5

    async with SessionFactory() as session:
        restorations = list(
            (
                await session.scalars(
                    select(StockMovement).where(
                        StockMovement.order_id == uuid.UUID(order["id"]),
                        StockMovement.delta > 0,
                    )
                )
            ).all()
        )
    assert len(restorations) == 1


async def test_cancel_and_success_webhook_leave_consistent_state(
    client: AsyncClient, outbox: dict[str, str], db
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="20.00")
    customer = auth_headers(await register_and_login(client, outbox, "race2@example.com"))
    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)

    event = {
        "id": "evt_paid_race",
        "type": "payment.succeeded",
        "data": {"reference": order["payment_reference"], "amount": order["total"]},
    }
    payload, signature = _signed(event)

    async def webhook():
        return await client.post(
            f"{API}/webhooks/payments/fake",
            content=payload,
            headers={
                "X-Webhook-Signature": signature,
                "Content-Type": "application/json",
            },
        )

    async def cancel():
        return await client.post(f"{API}/orders/{order['id']}/cancel", headers=customer)

    webhook_response, cancel_response = await asyncio.gather(webhook(), cancel())
    assert webhook_response.status_code == 200
    assert cancel_response.status_code in (200, 409)

    async with SessionFactory() as session:
        stored = await session.get(Order, uuid.UUID(order["id"]))
    assert stored is not None
    stock = (await client.get(f"{API}/products/{product['slug']}")).json()["stock"]
    if cancel_response.status_code == 200:
        # Cancel won the race: stock was restored and the late payment that
        # arrived afterwards was reconciled with an automatic refund.
        assert stored.status.value in {"cancelled", "refunded"}
        assert stored.paid_at is None
        assert stock == 5
        if stored.status.value == "refunded":
            assert stored.refunded_amount == stored.total
            assert stored.refunded_at is not None
    else:
        assert cancel_response.status_code == 409
        assert cancel_response.json()["code"] == "ORDER_CANNOT_BE_CANCELLED"
        assert stored.paid_at is not None
        assert stock == 4
        if stored.status.value == "refunded":  # pragma: no cover - defensive
            assert stored.refunded_amount == stored.total
        else:
            assert stored.status.value == "paid"


async def test_concurrent_idempotent_checkout_creates_one_order(
    client: AsyncClient, outbox: dict[str, str], db
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="45.00")
    customer = auth_headers(await register_and_login(client, outbox, "idem-race@example.com"))
    await add_to_cart(client, customer, product["id"], 1)

    headers = {**customer, "Idempotency-Key": "race-key"}
    payload = {"shipping_address": shipping_address()}
    first, second = await asyncio.gather(
        client.post(f"{API}/orders", headers=headers, json=payload),
        client.post(f"{API}/orders", headers=headers, json=payload),
    )
    responses = [first, second]
    assert {r.status_code for r in responses} <= {201, 409}
    assert any(r.status_code == 201 for r in responses)
    for response in responses:
        if response.status_code == 409:
            assert response.json()["code"] == "IDEMPOTENCY_REQUEST_IN_PROGRESS"

    order_ids = {r.json()["id"] for r in responses if r.status_code == 201}
    assert len(order_ids) == 1
    order_id = order_ids.pop()

    async with SessionFactory() as session:
        order_count = await session.scalar(select(func.count()).select_from(Order))
    assert order_count == 1
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 4

    # Once the first request finished, the key replays the stored response.
    replay = await client.post(f"{API}/orders", headers=headers, json=payload)
    assert replay.status_code == 201
    assert replay.json()["id"] == order_id
    assert (await client.get(f"{API}/products/{product['slug']}")).json()["stock"] == 4


async def test_concurrent_cart_creation_returns_single_cart(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    customer = auth_headers(await register_and_login(client, outbox, "cart-race@example.com"))
    first, second = await asyncio.gather(
        client.get(f"{API}/cart", headers=customer),
        client.get(f"{API}/cart", headers=customer),
    )
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]

    async with SessionFactory() as session:
        carts = await session.scalar(select(func.count()).select_from(Cart))
    assert carts == 1


async def test_concurrent_refresh_rotation_allows_one_winner(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    tokens = await register_and_login(client, outbox, "refresh-race@example.com")
    first, second = await asyncio.gather(
        client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}),
        client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}),
    )
    statuses = sorted([first.status_code, second.status_code])
    assert statuses == [200, 401]
    rejected = first if first.status_code == 401 else second
    assert rejected.json()["code"] == "REFRESH_TOKEN_REUSED"
