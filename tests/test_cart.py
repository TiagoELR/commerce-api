"""Cart lifecycle and isolation."""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import (
    API,
    add_to_cart,
    admin_tokens,
    auth_headers,
    create_product,
    register_and_login,
)


async def test_cart_add_update_remove_clear(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5, price="10.00")
    customer = auth_headers(await register_and_login(client, outbox, "cart@example.com"))

    empty = await client.get(f"{API}/cart", headers=customer)
    assert empty.status_code == 200
    assert empty.json()["items"] == []
    assert empty.json()["subtotal"] == "0.00"

    added = await add_to_cart(client, customer, product["id"], 2)
    assert added["total_items"] == 2
    assert added["subtotal"] == "20.00"
    item = added["items"][0]
    assert item["quantity"] == 2
    assert item["line_total"] == "20.00"
    assert item["available_stock"] == 5

    # Adding the same product increments the existing line.
    incremented = await add_to_cart(client, customer, product["id"], 2)
    assert len(incremented["items"]) == 1
    assert incremented["items"][0]["quantity"] == 4
    assert incremented["subtotal"] == "40.00"

    too_many = await client.post(
        f"{API}/cart/items",
        headers=customer,
        json={"product_id": product["id"], "quantity": 2},
    )
    assert too_many.status_code == 409
    assert too_many.json()["code"] == "INSUFFICIENT_STOCK"

    updated = await client.patch(
        f"{API}/cart/items/{item['id']}",
        headers=customer,
        json={"quantity": 3},
    )
    assert updated.status_code == 200
    assert updated.json()["subtotal"] == "30.00"

    over_stock = await client.patch(
        f"{API}/cart/items/{item['id']}",
        headers=customer,
        json={"quantity": 6},
    )
    assert over_stock.status_code == 409
    assert over_stock.json()["code"] == "INSUFFICIENT_STOCK"

    missing = uuid.uuid4()
    patch_missing = await client.patch(
        f"{API}/cart/items/{missing}", headers=customer, json={"quantity": 1}
    )
    assert patch_missing.status_code == 404
    assert patch_missing.json()["code"] == "CART_ITEM_NOT_FOUND"

    delete_missing = await client.delete(f"{API}/cart/items/{missing}", headers=customer)
    assert delete_missing.status_code == 404

    removed = await client.delete(f"{API}/cart/items/{item['id']}", headers=customer)
    assert removed.status_code == 200
    assert removed.json()["items"] == []

    await add_to_cart(client, customer, product["id"], 1)
    cleared = await client.delete(f"{API}/cart", headers=customer)
    assert cleared.status_code == 200
    assert cleared.json()["items"] == []

    unknown = await client.post(
        f"{API}/cart/items",
        headers=customer,
        json={"product_id": str(uuid.uuid4()), "quantity": 1},
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "PRODUCT_NOT_FOUND"

    await client.delete(f"{API}/admin/products/{product['id']}", headers=admin)
    inactive = await client.post(
        f"{API}/cart/items",
        headers=customer,
        json={"product_id": product["id"], "quantity": 1},
    )
    assert inactive.status_code == 404
    assert inactive.json()["code"] == "PRODUCT_NOT_FOUND"


async def test_cart_is_isolated_per_user(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, stock=5)
    first = auth_headers(await register_and_login(client, outbox, "first@example.com"))
    second = auth_headers(await register_and_login(client, outbox, "second@example.com"))

    cart = await add_to_cart(client, first, product["id"], 2)
    item_id = cart["items"][0]["id"]

    other_cart = await client.get(f"{API}/cart", headers=second)
    assert other_cart.json()["items"] == []
    assert other_cart.json()["id"] != cart["id"]

    # Users cannot see or mutate another user's cart items.
    assert (
        await client.patch(f"{API}/cart/items/{item_id}", headers=second, json={"quantity": 1})
    ).status_code == 404
    assert (await client.delete(f"{API}/cart/items/{item_id}", headers=second)).status_code == 404

    still_there = await client.get(f"{API}/cart", headers=first)
    assert still_there.json()["items"][0]["quantity"] == 2
