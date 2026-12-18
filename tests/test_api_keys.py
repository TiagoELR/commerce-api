"""B2B API keys: hashed storage, scopes, expiry, rotation, revocation and rate limit."""

from __future__ import annotations

import types
import uuid
from datetime import UTC, datetime, timedelta

import fakeredis.aioredis
import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import RateLimitError
from app.core.rate_limit import RateLimiter
from app.core.security import hash_token
from app.models.api_key import ApiKey
from app.models.audit import AuditLog
from tests.helpers import (
    API,
    PASSWORD,
    add_to_cart,
    admin_tokens,
    auth_headers,
    checkout,
    create_product,
    register_and_login,
    shipping_address,
)

ALL_SCOPES = [
    "orders:read",
    "orders:write",
    "cart:read",
    "cart:write",
    "addresses:read",
    "addresses:write",
    "payments:read",
]


def key_headers(raw_key: str) -> dict[str, str]:
    return {"X-API-Key": raw_key}


async def create_key(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    name: str = "ERP integration",
    scopes: list[str] | None = None,
    expires_at: str | None = None,
) -> dict:
    payload: dict[str, object] = {"name": name, "scopes": scopes or ALL_SCOPES}
    if expires_at is not None:
        payload["expires_at"] = expires_at
    response = await client.post(f"{API}/users/me/api-keys", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def test_create_list_and_hash_api_key(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    tokens = await register_and_login(client, outbox, "keys@example.com")
    headers = auth_headers(tokens)
    me = await client.get(f"{API}/users/me", headers=headers)
    user_id = uuid.UUID(me.json()["id"])

    response = await client.post(
        f"{API}/users/me/api-keys",
        headers=headers,
        json={"name": "  ERP  ", "scopes": ["orders:read", "cart:write", "orders:read"]},
    )
    assert response.status_code == 201, response.text
    created = response.json()
    raw_key = created["key"]
    assert raw_key.startswith("cmk_test_")
    assert raw_key.startswith(f"{created['prefix']}_")
    assert created["name"] == "ERP"
    assert created["scopes"] == ["cart:write", "orders:read"]
    assert created["revoked_at"] is None
    assert created["last_used_at"] is None
    assert is_future(created["expires_at"])
    assert "key_hash" not in created

    record = await db.scalar(select(ApiKey).where(ApiKey.id == uuid.UUID(created["id"])))
    assert record is not None
    assert record.user_id == user_id
    assert record.prefix == created["prefix"]
    assert record.key_hash == hash_token(raw_key)
    assert record.key_hash != raw_key
    assert raw_key not in record.key_hash
    assert record.scopes == ["cart:write", "orders:read"]

    listed = await client.get(f"{API}/users/me/api-keys", headers=headers)
    assert listed.status_code == 200, listed.text
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == created["id"]
    assert "key" not in items[0]
    assert "key_hash" not in items[0]

    audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "api_key.created", AuditLog.resource_id == created["id"]
        )
    )
    assert audit is not None
    assert audit.actor_id == user_id
    assert audit.details["prefix"] == created["prefix"]
    assert audit.details["scopes"] == ["cart:write", "orders:read"]
    assert raw_key not in str(audit.details)
    assert record.key_hash not in str(audit.details)


def is_future(value: str) -> bool:
    expires = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return expires > datetime.now(UTC)


async def test_api_key_creation_validation(client: AsyncClient, outbox: dict[str, str]) -> None:
    tokens = await register_and_login(client, outbox, "validation@example.com")
    headers = auth_headers(tokens)

    invalid_scope = await client.post(
        f"{API}/users/me/api-keys",
        headers=headers,
        json={"name": "Bad", "scopes": ["orders:delete"]},
    )
    assert invalid_scope.status_code == 422
    assert invalid_scope.json()["code"] == "VALIDATION_ERROR"

    empty_scopes = await client.post(
        f"{API}/users/me/api-keys", headers=headers, json={"name": "Bad", "scopes": []}
    )
    assert empty_scopes.status_code == 422

    blank_name = await client.post(
        f"{API}/users/me/api-keys", headers=headers, json={"name": "   ", "scopes": ALL_SCOPES}
    )
    assert blank_name.status_code == 422

    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    expired = await client.post(
        f"{API}/users/me/api-keys",
        headers=headers,
        json={"name": "Past", "scopes": ["orders:read"], "expires_at": past},
    )
    assert expired.status_code == 400
    assert expired.json()["code"] == "INVALID_API_KEY_EXPIRY"

    too_far = (datetime.now(UTC) + timedelta(days=400)).isoformat()
    beyond_max = await client.post(
        f"{API}/users/me/api-keys",
        headers=headers,
        json={"name": "Far", "scopes": ["orders:read"], "expires_at": too_far},
    )
    assert beyond_max.status_code == 400
    assert beyond_max.json()["code"] == "INVALID_API_KEY_EXPIRY"

    custom = (datetime.now(UTC) + timedelta(days=10)).isoformat()
    accepted = await client.post(
        f"{API}/users/me/api-keys",
        headers=headers,
        json={"name": "Custom", "scopes": ["orders:read"], "expires_at": custom},
    )
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["expires_at"].startswith(custom[:10])


async def test_api_key_scoped_b2b_flow_and_last_used(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = await admin_tokens(client, outbox, db)
    product = await create_product(
        client, auth_headers(admin), name="B2B Widget", sku="B2B-1", price="42.00", stock=5
    )
    tokens = await register_and_login(client, outbox, "b2b@example.com")
    created = await create_key(client, auth_headers(tokens))
    headers = key_headers(created["key"])

    address = await client.post(
        f"{API}/addresses", headers=headers, json={**shipping_address(), "label": "Office"}
    )
    assert address.status_code == 201, address.text
    await add_to_cart(client, headers, product["id"])

    order = await checkout(client, headers)
    assert order["status"] == "pending_payment"

    listed = await client.get(f"{API}/orders", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1
    fetched = await client.get(f"{API}/orders/{order['id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["id"] == order["id"]
    cart = await client.get(f"{API}/cart", headers=headers)
    assert cart.status_code == 200
    providers = await client.get(f"{API}/payments/providers", headers=headers)
    assert providers.status_code == 200

    record = await db.scalar(select(ApiKey).where(ApiKey.id == uuid.UUID(created["id"])))
    assert record is not None
    assert record.last_used_at is not None
    assert record.last_used_at > datetime.now(UTC) - timedelta(minutes=5)


async def test_api_key_scopes_are_enforced_and_management_requires_jwt(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = await admin_tokens(client, outbox, db)
    product = await create_product(client, auth_headers(admin), sku="SCOPE-1")
    tokens = await register_and_login(client, outbox, "scope@example.com")
    jwt_headers = auth_headers(tokens)
    created = await create_key(client, jwt_headers, scopes=["orders:read"])
    headers = key_headers(created["key"])

    allowed = await client.get(f"{API}/orders", headers=headers)
    assert allowed.status_code == 200

    forbidden_cart = await client.get(f"{API}/cart", headers=headers)
    assert forbidden_cart.status_code == 403
    assert forbidden_cart.json()["code"] == "INSUFFICIENT_SCOPE"

    forbidden_add = await client.post(
        f"{API}/cart/items", headers=headers, json={"product_id": product["id"], "quantity": 1}
    )
    assert forbidden_add.status_code == 403
    assert forbidden_add.json()["code"] == "INSUFFICIENT_SCOPE"

    forbidden_order = await client.post(
        f"{API}/orders", headers=headers, json={"shipping_address": shipping_address()}
    )
    assert forbidden_order.status_code == 403
    assert forbidden_order.json()["code"] == "INSUFFICIENT_SCOPE"

    # API keys cannot manage keys or call JWT-only profile endpoints.
    management = await client.get(f"{API}/users/me/api-keys", headers=headers)
    assert management.status_code == 401
    assert management.json()["code"] == "NOT_AUTHENTICATED"
    profile = await client.get(f"{API}/users/me", headers=headers)
    assert profile.status_code == 401

    missing = await client.get(f"{API}/orders")
    assert missing.status_code == 401
    assert missing.json()["code"] == "NOT_AUTHENTICATED"

    invalid = await client.get(f"{API}/orders", headers=key_headers("not-a-valid-key"))
    assert invalid.status_code == 401
    assert invalid.json()["code"] == "INVALID_API_KEY"

    # Bearer takes precedence over X-API-Key.
    precedence = await client.get(
        f"{API}/orders",
        headers={"Authorization": "Bearer invalid.jwt.token", "X-API-Key": created["key"]},
    )
    assert precedence.status_code == 401
    assert precedence.json()["code"] == "INVALID_TOKEN"


async def test_api_key_revocation_rotation_and_isolation(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    tokens = await register_and_login(client, outbox, "rotate@example.com")
    jwt_headers = auth_headers(tokens)
    created = await create_key(
        client, jwt_headers, name="Rotating", scopes=["orders:read", "payments:read"]
    )

    rotated = await client.post(
        f"{API}/users/me/api-keys/{created['id']}/rotate", headers=jwt_headers
    )
    assert rotated.status_code == 200, rotated.text
    replacement = rotated.json()
    assert replacement["id"] != created["id"]
    assert replacement["key"] != created["key"]
    assert replacement["name"] == "Rotating"
    assert replacement["scopes"] == ["orders:read", "payments:read"]

    old_use = await client.get(f"{API}/orders", headers=key_headers(created["key"]))
    assert old_use.status_code == 401
    assert old_use.json()["code"] == "API_KEY_REVOKED"
    new_use = await client.get(f"{API}/orders", headers=key_headers(replacement["key"]))
    assert new_use.status_code == 200

    old_row = await db.scalar(select(ApiKey).where(ApiKey.id == uuid.UUID(created["id"])))
    assert old_row is not None
    assert old_row.revoked_at is not None
    assert old_row.revoked_reason == "rotated"

    rotated_again = await client.post(
        f"{API}/users/me/api-keys/{created['id']}/rotate", headers=jwt_headers
    )
    assert rotated_again.status_code == 409
    assert rotated_again.json()["code"] == "API_KEY_ALREADY_REVOKED"

    revoked = await client.request(
        "DELETE", f"{API}/users/me/api-keys/{replacement['id']}", headers=jwt_headers
    )
    assert revoked.status_code == 204
    after = await client.get(f"{API}/orders", headers=key_headers(replacement["key"]))
    assert after.status_code == 401
    assert after.json()["code"] == "API_KEY_REVOKED"

    twice = await client.request(
        "DELETE", f"{API}/users/me/api-keys/{replacement['id']}", headers=jwt_headers
    )
    assert twice.status_code == 409
    assert twice.json()["code"] == "API_KEY_ALREADY_REVOKED"

    other = await register_and_login(client, outbox, "other@example.com")
    foreign = await client.request(
        "DELETE", f"{API}/users/me/api-keys/{created['id']}", headers=auth_headers(other)
    )
    assert foreign.status_code == 404
    assert foreign.json()["code"] == "API_KEY_NOT_FOUND"

    actions = set(
        (
            await db.scalars(
                select(AuditLog.action).where(
                    AuditLog.action.in_(["api_key.rotated", "api_key.revoked"])
                )
            )
        ).all()
    )
    assert actions == {"api_key.rotated", "api_key.revoked"}


async def test_api_key_expiry_and_account_deletion_revokes_keys(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    tokens = await register_and_login(client, outbox, "expire@example.com")
    jwt_headers = auth_headers(tokens)
    created = await create_key(client, jwt_headers, scopes=["orders:read"])

    key_id = uuid.UUID(created["id"])
    await db.execute(
        update(ApiKey)
        .where(ApiKey.id == key_id)
        .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await db.commit()

    expired = await client.get(f"{API}/orders", headers=key_headers(created["key"]))
    assert expired.status_code == 401
    assert expired.json()["code"] == "API_KEY_EXPIRED"

    second = await create_key(client, jwt_headers, name="Before delete", scopes=["orders:read"])
    deleted = await client.request(
        "DELETE", f"{API}/users/me", headers=jwt_headers, json={"password": PASSWORD}
    )
    assert deleted.status_code == 204
    row = await db.scalar(select(ApiKey).where(ApiKey.id == uuid.UUID(second["id"])))
    assert row is not None
    assert row.revoked_at is not None
    assert row.revoked_reason == "account_deleted"
    after_delete = await client.get(f"{API}/orders", headers=key_headers(second["key"]))
    assert after_delete.status_code == 401
    assert after_delete.json()["code"] == "API_KEY_REVOKED"


async def test_api_key_rate_limiter_keys_by_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.core.rate_limit.get_redis", lambda: fake_redis)
    monkeypatch.setattr(
        "app.core.rate_limit.get_settings",
        lambda: types.SimpleNamespace(rate_limit_enabled=True),
    )

    class FakeRequest:
        def __init__(self, api_key: str | None) -> None:
            self.client = types.SimpleNamespace(host="10.0.0.9")
            self.headers = {"x-api-key": api_key} if api_key else {}

    limiter = RateLimiter(limit=1, window_seconds=60, scope="api_key", by_api_key=True)
    first = "cmk_test_aaaaaaaaaa_secret-one"
    second = "cmk_test_bbbbbbbbbb_secret-two"
    await limiter(FakeRequest(first))  # type: ignore[arg-type]
    with pytest.raises(RateLimitError):
        await limiter(FakeRequest(first))  # type: ignore[arg-type]
    await limiter(FakeRequest(second))  # type: ignore[arg-type]
    # Requests without an API key are not throttled by this limiter.
    await limiter(FakeRequest(None))  # type: ignore[arg-type]
    await limiter(FakeRequest(None))  # type: ignore[arg-type]

    keys = {key async for key in fake_redis.scan_iter("ratelimit:api_key:*")}
    expected = {
        f"ratelimit:api_key:api_key:{hash_token(first)}",
        f"ratelimit:api_key:api_key:{hash_token(second)}",
    }
    assert keys == expected
    assert all(first not in key and second not in key for key in keys)
    await fake_redis.aclose()
