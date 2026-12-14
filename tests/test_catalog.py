"""Catalog administration and public browsing."""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import API, admin_tokens, auth_headers


async def test_admin_product_lifecycle(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    tokens = await admin_tokens(client, outbox, db)
    headers = auth_headers(tokens)

    category = await client.post(
        f"{API}/admin/categories",
        headers=headers,
        json={"name": "Electronics"},
    )
    assert category.status_code == 201, category.text
    category_id = category.json()["id"]

    product = await client.post(
        f"{API}/admin/products",
        headers=headers,
        json={
            "category_id": category_id,
            "name": "Mechanical Keyboard",
            "sku": "kb-001",
            "price": "349.90",
            "stock": 10,
        },
    )
    assert product.status_code == 201, product.text
    body = product.json()
    assert body["slug"] == "mechanical-keyboard"
    assert body["sku"] == "KB-001"
    assert body["price"] == "349.90"

    listing = await client.get(f"{API}/products", params={"q": "keyboard"})
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["name"] == "Mechanical Keyboard"

    detail = await client.get(f"{API}/products/mechanical-keyboard")
    assert detail.status_code == 200

    updated = await client.patch(
        f"{API}/admin/products/{body['id']}",
        headers=headers,
        json={"price": "299.90", "stock": 7},
    )
    assert updated.status_code == 200
    assert updated.json()["stock"] == 7

    deleted = await client.delete(f"{API}/admin/products/{body['id']}", headers=headers)
    assert deleted.status_code == 204

    hidden = await client.get(f"{API}/products/mechanical-keyboard")
    assert hidden.status_code == 404


async def test_admin_requires_role(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    from tests.helpers import register_and_login

    tokens = await register_and_login(client, outbox)
    response = await client.get(f"{API}/admin/products", headers=auth_headers(tokens))
    assert response.status_code == 403
    assert response.json()["code"] == "ADMIN_REQUIRED"


async def test_duplicate_sku_conflicts(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    tokens = await admin_tokens(client, outbox, db)
    headers = auth_headers(tokens)
    payload = {"name": "Item A", "sku": "SKU-1", "price": "10.00", "stock": 1}
    first = await client.post(f"{API}/admin/products", headers=headers, json=payload)
    assert first.status_code == 201

    duplicate = await client.post(
        f"{API}/admin/products",
        headers=headers,
        json={**payload, "name": "Item B"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "PRODUCT_SKU_TAKEN"
