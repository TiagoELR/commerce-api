"""Admin catalog, coupon and order management flows."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order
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


async def _create_coupon(client: AsyncClient, headers: dict[str, str], **body: object) -> dict:
    response = await client.post(f"{API}/admin/coupons", headers=headers, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _signed(event: dict) -> tuple[bytes, str]:
    payload = json.dumps(event).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    return payload, signature


async def test_admin_category_lifecycle(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))

    root = await client.post(f"{API}/admin/categories", headers=admin, json={"name": "Clothing"})
    assert root.status_code == 201, root.text
    root_body = root.json()
    assert root_body["slug"] == "clothing"

    duplicate = await client.post(
        f"{API}/admin/categories", headers=admin, json={"name": "Clothing"}
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "CATEGORY_SLUG_TAKEN"

    missing_parent = await client.post(
        f"{API}/admin/categories",
        headers=admin,
        json={"name": "Orphan", "parent_id": str(uuid.uuid4())},
    )
    assert missing_parent.status_code == 404
    assert missing_parent.json()["code"] == "PARENT_CATEGORY_NOT_FOUND"

    child = await client.post(
        f"{API}/admin/categories",
        headers=admin,
        json={"name": "Shirts", "parent_id": root_body["id"], "slug": "shirts-custom"},
    )
    assert child.status_code == 201
    child_body = child.json()
    assert child_body["parent_id"] == root_body["id"]
    assert child_body["slug"] == "shirts-custom"

    self_parent = await client.patch(
        f"{API}/admin/categories/{root_body['id']}",
        headers=admin,
        json={"parent_id": root_body["id"]},
    )
    assert self_parent.status_code == 409
    assert self_parent.json()["code"] == "INVALID_PARENT"

    missing = await client.patch(
        f"{API}/admin/categories/{uuid.uuid4()}", headers=admin, json={"name": "Nope"}
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "CATEGORY_NOT_FOUND"

    updated = await client.patch(
        f"{API}/admin/categories/{child_body['id']}",
        headers=admin,
        json={"name": "T-Shirts", "is_active": False},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "T-Shirts"
    assert updated.json()["is_active"] is False

    public = await client.get(f"{API}/categories")
    assert [row["slug"] for row in public.json()] == ["clothing"]

    admin_list = await client.get(f"{API}/admin/categories", headers=admin)
    assert {row["slug"] for row in admin_list.json()} == {"clothing", "shirts-custom"}

    deleted = await client.delete(f"{API}/admin/categories/{root_body['id']}", headers=admin)
    assert deleted.status_code == 204
    assert (await client.get(f"{API}/categories")).json() == []

    delete_missing = await client.delete(f"{API}/admin/categories/{uuid.uuid4()}", headers=admin)
    assert delete_missing.status_code == 404

    bad_parent = await client.patch(
        f"{API}/admin/categories/{child_body['id']}",
        headers=admin,
        json={"parent_id": str(uuid.uuid4())},
    )
    assert bad_parent.status_code == 404
    assert bad_parent.json()["code"] == "PARENT_CATEGORY_NOT_FOUND"


async def test_admin_product_listing_and_updates(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))

    category = await client.post(f"{API}/admin/categories", headers=admin, json={"name": "Tools"})
    category_id = category.json()["id"]

    missing_category = await client.post(
        f"{API}/admin/products",
        headers=admin,
        json={
            "name": "Ghost",
            "sku": "GHO-1",
            "price": "10.00",
            "stock": 1,
            "category_id": str(uuid.uuid4()),
        },
    )
    assert missing_category.status_code == 404
    assert missing_category.json()["code"] == "CATEGORY_NOT_FOUND"

    first = await create_product(
        client,
        admin,
        name="Red Hammer",
        sku="HAM-1",
        price="50.00",
        stock=5,
        category_id=category_id,
    )
    duplicate = await client.post(
        f"{API}/admin/products",
        headers=admin,
        json={"name": "Red Hammer", "sku": "OTHER", "price": "10.00"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "PRODUCT_SLUG_TAKEN"

    await create_product(client, admin, name="Blue Saw", sku="SAW-1", price="70.00", stock=3)
    await create_product(client, admin, name="Green Drill", sku="DRI-1", price="90.00", stock=2)

    public_page = await client.get(f"{API}/products", params={"limit": 2, "offset": 1})
    assert public_page.status_code == 200
    body = public_page.json()
    assert body["total"] == 3
    assert body["limit"] == 2
    assert body["offset"] == 1
    assert len(body["items"]) == 2

    invalid_page = await client.get(f"{API}/products", params={"limit": 0})
    assert invalid_page.status_code == 422

    by_category = await client.get(f"{API}/products", params={"category_id": category_id})
    assert by_category.json()["total"] == 1
    assert by_category.json()["items"][0]["sku"] == "HAM-1"

    by_sku = await client.get(f"{API}/products", params={"q": "saw"})
    assert by_sku.json()["total"] == 1
    assert by_sku.json()["items"][0]["name"] == "Blue Saw"

    deactivated = await client.delete(f"{API}/admin/products/{first['id']}", headers=admin)
    assert deactivated.status_code == 204
    assert (await client.get(f"{API}/products")).json()["total"] == 2

    admin_active = await client.get(
        f"{API}/admin/products", headers=admin, params={"include_inactive": "false"}
    )
    assert admin_active.json()["total"] == 2
    admin_all = await client.get(f"{API}/admin/products", headers=admin)
    assert admin_all.json()["total"] == 3

    updated = await client.patch(
        f"{API}/admin/products/{first['id']}",
        headers=admin,
        json={
            "name": "Red Hammer Pro",
            "description": "Heavy duty",
            "price": "55.50",
            "currency": "brl",
            "stock": 9,
            "is_active": True,
            "image_url": "https://example.com/hammer.png",
            "attributes": {"weight": "2kg"},
        },
    )
    assert updated.status_code == 200
    updated_body = updated.json()
    assert updated_body["name"] == "Red Hammer Pro"
    assert updated_body["price"] == "55.50"
    assert updated_body["currency"] == "BRL"
    assert updated_body["stock"] == 9
    assert updated_body["is_active"] is True
    assert updated_body["attributes"] == {"weight": "2kg"}

    bad_category = await client.patch(
        f"{API}/admin/products/{first['id']}",
        headers=admin,
        json={"category_id": str(uuid.uuid4())},
    )
    assert bad_category.status_code == 404
    assert bad_category.json()["code"] == "CATEGORY_NOT_FOUND"

    missing_product = await client.patch(
        f"{API}/admin/products/{uuid.uuid4()}", headers=admin, json={"stock": 1}
    )
    assert missing_product.status_code == 404
    assert missing_product.json()["code"] == "PRODUCT_NOT_FOUND"


async def test_coupon_admin_crud_and_validation(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))

    coupon = await _create_coupon(
        client,
        admin,
        code="tenoff",
        type="percent",
        value="10.00",
        min_subtotal="50.00",
        max_uses=100,
    )
    assert coupon["code"] == "TENOFF"
    assert coupon["type"] == "percent"
    assert coupon["uses"] == 0
    assert coupon["is_active"] is True

    duplicate = await client.post(
        f"{API}/admin/coupons",
        headers=admin,
        json={"code": "TENOFF", "type": "fixed", "value": "5.00"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "COUPON_CODE_TAKEN"

    invalid_percent = await client.post(
        f"{API}/admin/coupons",
        headers=admin,
        json={"code": "HUGE", "type": "percent", "value": "150.00"},
    )
    assert invalid_percent.status_code == 422

    now = datetime.now(UTC)
    invalid_window = await client.post(
        f"{API}/admin/coupons",
        headers=admin,
        json={
            "code": "WINDOW",
            "type": "fixed",
            "value": "5.00",
            "valid_from": (now + timedelta(days=2)).isoformat(),
            "valid_until": (now + timedelta(days=1)).isoformat(),
        },
    )
    assert invalid_window.status_code == 422

    await _create_coupon(client, admin, code="fixed5", type="fixed", value="5.00")
    listing = await client.get(f"{API}/admin/coupons", headers=admin, params={"limit": 1})
    assert listing.status_code == 200
    assert listing.json()["total"] == 2
    assert len(listing.json()["items"]) == 1

    bad_update = await client.patch(
        f"{API}/admin/coupons/{coupon['id']}",
        headers=admin,
        json={"value": "150.00"},
    )
    assert bad_update.status_code == 422
    assert bad_update.json()["code"] == "INVALID_COUPON_VALUE"

    updated = await client.patch(
        f"{API}/admin/coupons/{coupon['id']}",
        headers=admin,
        json={
            "value": "15.00",
            "min_subtotal": "20.00",
            "max_uses": 5,
            "valid_until": (now + timedelta(days=30)).isoformat(),
            "is_active": False,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["value"] == "15.00"
    assert updated.json()["min_subtotal"] == "20.00"
    assert updated.json()["max_uses"] == 5
    assert updated.json()["is_active"] is False

    missing = await client.patch(
        f"{API}/admin/coupons/{uuid.uuid4()}", headers=admin, json={"is_active": True}
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "COUPON_NOT_FOUND"


async def test_coupon_validation_rules_at_checkout(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=20, price="100.00")
    customer = auth_headers(await register_and_login(client, outbox, "coupons@example.com"))

    async def try_coupon(code: str, *, price: str = "100.00") -> tuple[int, dict]:
        # Failed checkouts roll back but keep the cart; start each attempt clean.
        await client.delete(f"{API}/cart", headers=customer)
        item = await create_product(
            client,
            admin,
            name=f"P-{uuid.uuid4().hex[:6]}",
            sku=f"S-{uuid.uuid4().hex[:8]}",
            price=price,
            stock=5,
        )
        await add_to_cart(client, customer, item["id"], 1)
        response = await client.post(
            f"{API}/orders",
            headers=customer,
            json={"shipping_address": shipping_address(), "coupon_code": code},
        )
        return response.status_code, response.json()

    missing = await try_coupon("NOPE")
    assert missing[0] == 422
    assert missing[1]["code"] == "COUPON_INVALID"

    inactive = await _create_coupon(
        client, admin, code="INACTIVE", type="fixed", value="5.00", is_active=False
    )
    assert inactive["is_active"] is False
    status_code, body = await try_coupon("INACTIVE")
    assert status_code == 422
    assert body["code"] == "COUPON_INVALID"

    await _create_coupon(
        client,
        admin,
        code="EXPIRED",
        type="fixed",
        value="5.00",
        valid_until=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    )
    status_code, body = await try_coupon("EXPIRED")
    assert status_code == 422
    assert body["code"] == "COUPON_EXPIRED"

    await _create_coupon(
        client,
        admin,
        code="FUTURE",
        type="fixed",
        value="5.00",
        valid_from=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
    )
    status_code, body = await try_coupon("FUTURE")
    assert status_code == 422
    assert body["code"] == "COUPON_EXPIRED"

    await _create_coupon(
        client, admin, code="MIN500", type="fixed", value="5.00", min_subtotal="500.00"
    )
    status_code, body = await try_coupon("MIN500")
    assert status_code == 422
    assert body["code"] == "COUPON_MIN_SUBTOTAL_NOT_MET"

    await _create_coupon(client, admin, code="FIXED200", type="fixed", value="200.00")
    status_code, order = await try_coupon("FIXED200")
    assert status_code == 201, order
    assert order["discount_total"] == "100.00"
    assert order["total"] == "0.00"

    await _create_coupon(client, admin, code="THIRD", type="percent", value="33.33")
    status_code, order = await try_coupon("THIRD", price="19.99")
    assert status_code == 201, order
    assert order["discount_total"] == "6.66"
    assert order["total"] == "13.33"

    # max_uses is enforced sequentially and the redemption count is persisted.
    coupon = await _create_coupon(
        client, admin, code="ONCE", type="fixed", value="10.00", max_uses=1
    )
    other = auth_headers(await register_and_login(client, outbox, "other@example.com"))
    await client.delete(f"{API}/cart", headers=customer)
    await add_to_cart(client, customer, product["id"], 1)
    first_order = await checkout(client, customer, coupon_code="ONCE")
    assert first_order["discount_total"] == "10.00"

    remaining = await create_product(
        client, admin, name="Second", sku=f"S-{uuid.uuid4().hex[:8]}", price="100.00", stock=5
    )
    await add_to_cart(client, other, remaining["id"], 1)
    exhausted = await client.post(
        f"{API}/orders",
        headers=other,
        json={"shipping_address": shipping_address(), "coupon_code": "ONCE"},
    )
    assert exhausted.status_code == 422
    assert exhausted.json()["code"] == "COUPON_EXHAUSTED"

    coupons = await client.get(f"{API}/admin/coupons", headers=admin)
    stored = next(row for row in coupons.json()["items"] if row["id"] == coupon["id"])
    assert stored["uses"] == 1


async def test_admin_order_status_transitions(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="80.00")
    customer = auth_headers(await register_and_login(client, outbox, "track@example.com"))
    await add_to_cart(client, customer, product["id"], 2)
    order = await checkout(client, customer)

    pending_list = await client.get(
        f"{API}/admin/orders", headers=admin, params={"status": "pending_payment", "limit": 5}
    )
    assert pending_list.status_code == 200
    assert pending_list.json()["total"] == 1
    paid_list = await client.get(f"{API}/admin/orders", headers=admin, params={"status": "paid"})
    assert paid_list.json()["total"] == 0

    missing = await client.patch(
        f"{API}/admin/orders/{uuid.uuid4()}/status",
        headers=admin,
        json={"status": "paid"},
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "ORDER_NOT_FOUND"

    invalid = await client.patch(
        f"{API}/admin/orders/{order['id']}/status",
        headers=admin,
        json={"status": "shipped"},
    )
    assert invalid.status_code == 409
    assert invalid.json()["code"] == "INVALID_STATUS_TRANSITION"

    same = await client.patch(
        f"{API}/admin/orders/{order['id']}/status",
        headers=admin,
        json={"status": "pending_payment"},
    )
    assert same.status_code == 200
    assert same.json()["status"] == "pending_payment"

    paid = await client.patch(
        f"{API}/admin/orders/{order['id']}/status", headers=admin, json={"status": "paid"}
    )
    assert paid.status_code == 200
    assert paid.json()["paid_at"] is not None

    cannot_cancel_paid = await client.patch(
        f"{API}/admin/orders/{order['id']}/status",
        headers=admin,
        json={"status": "cancelled"},
    )
    assert cannot_cancel_paid.status_code == 409
    assert cannot_cancel_paid.json()["code"] == "INVALID_STATUS_TRANSITION"

    shipped = await client.patch(
        f"{API}/admin/orders/{order['id']}/status", headers=admin, json={"status": "shipped"}
    )
    assert shipped.status_code == 200

    delivered = await client.patch(
        f"{API}/admin/orders/{order['id']}/status", headers=admin, json={"status": "delivered"}
    )
    assert delivered.status_code == 200

    terminal = await client.patch(
        f"{API}/admin/orders/{order['id']}/status", headers=admin, json={"status": "cancelled"}
    )
    assert terminal.status_code == 409

    # Admin cancellation of a pending order restores stock once.
    second = await create_product(client, admin, name="Second", sku="SEC-1", price="25.00", stock=4)
    await add_to_cart(client, customer, second["id"], 3)
    pending = await checkout(client, customer)
    assert (await client.get(f"{API}/products/{second['slug']}")).json()["stock"] == 1

    cancelled = await client.patch(
        f"{API}/admin/orders/{pending['id']}/status",
        headers=admin,
        json={"status": "cancelled"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["cancelled_at"] is not None
    assert (await client.get(f"{API}/products/{second['slug']}")).json()["stock"] == 4

    # A late payment webhook for a cancelled order is refunded automatically.
    event = {
        "id": "evt_late_paid",
        "type": "payment.succeeded",
        "data": {"reference": pending["payment_reference"], "amount": pending["total"]},
    }
    payload, signature = _signed(event)
    webhook = await client.post(
        f"{API}/webhooks/payments/fake",
        content=payload,
        headers={"X-Webhook-Signature": signature, "Content-Type": "application/json"},
    )
    assert webhook.status_code == 200
    stored = await db.get(Order, uuid.UUID(pending["id"]))
    assert stored is not None
    await db.refresh(stored)
    assert stored.status.value == "refunded"
    assert stored.refunded_amount == stored.total
    assert (await client.get(f"{API}/products/{second['slug']}")).json()["stock"] == 4
