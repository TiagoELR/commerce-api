"""Test helpers for auth flows."""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import UserRole
from app.models.user import User

PASSWORD = "Str0ng-Password-123"
API = "/api/v1"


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
