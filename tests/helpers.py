"""Test helpers for auth, cart and checkout flows."""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import UserRole
from app.models.user import User

PASSWORD = "Str0ng-Password-123"
API = "/api/v1"


def shipping_address() -> dict[str, str]:
    return {
        "recipient": "Test Customer",
        "line1": "Rua A, 1",
        "city": "Sao Paulo",
        "state": "SP",
        "postal_code": "01000-000",
        "country": "BR",
    }


async def create_product(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    name: str = "Widget",
    sku: str = "WGT-1",
    price: str = "100.00",
    stock: int = 10,
    **extra: Any,
) -> dict:
    response = await client.post(
        f"{API}/admin/products",
        headers=headers,
        json={"name": name, "sku": sku, "price": price, "stock": stock, **extra},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def add_to_cart(
    client: AsyncClient,
    headers: dict[str, str],
    product_id: str,
    quantity: int = 1,
) -> dict:
    response = await client.post(
        f"{API}/cart/items",
        headers=headers,
        json={"product_id": product_id, "quantity": quantity},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def checkout(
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
        json={"shipping_address": shipping_address(), "coupon_code": coupon_code},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def register(
    client: AsyncClient, email: str = "customer@example.com", password: str = PASSWORD
) -> dict:
    response = await client.post(
        f"{API}/auth/register",
        json={"email": email, "password": password, "full_name": "Test Customer"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def verify_email(client: AsyncClient, outbox: dict[str, str]) -> None:
    response = await client.post(f"{API}/auth/verify-email", json={"token": outbox["verify"]})
    assert response.status_code == 200, response.text


async def login(
    client: AsyncClient, email: str = "customer@example.com", password: str = PASSWORD
) -> dict:
    response = await client.post(f"{API}/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


async def register_and_login(
    client: AsyncClient, outbox: dict[str, str], email: str = "customer@example.com"
) -> dict:
    await register(client, email)
    await verify_email(client, outbox)
    return await login(client, email)


def auth_headers(tokens: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def promote_to_admin(db: AsyncSession, email: str) -> None:
    await db.execute(update(User).where(User.email == email).values(role=UserRole.ADMIN))
    await db.commit()


async def admin_tokens(client: AsyncClient, outbox: dict[str, str], db: AsyncSession) -> dict:
    email = "admin@example.com"
    await register(client, email)
    await verify_email(client, outbox)
    await promote_to_admin(db, email)
    return await login(client, email)
