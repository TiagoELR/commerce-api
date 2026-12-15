"""Security primitives and infrastructure endpoints."""

from __future__ import annotations

import types
from datetime import UTC, datetime

import fakeredis.aioredis
import pytest
from httpx import AsyncClient

from app.core.errors import RateLimitError
from app.core.rate_limit import RateLimiter
from app.core.security import (
    InvalidTokenError,
    create_access_token,
    decode_token,
    generate_opaque_token,
    hash_password,
    hash_token,
    verify_password,
)
from tests.helpers import API


def test_password_hashing_is_salted() -> None:
    first = hash_password("Str0ng-Password-123")
    second = hash_password("Str0ng-Password-123")
    assert first != second
    assert verify_password("Str0ng-Password-123", first)
    assert not verify_password("wrong-password", first)
    assert not verify_password("Str0ng-Password-123", None)


def test_jwt_roundtrip_and_type_confusion() -> None:
    token, jti, expires_at = create_access_token(subject="user-id", role="customer")
    payload = decode_token(token, expected_type="access")
    assert payload["sub"] == "user-id"
    assert payload["jti"] == jti
    assert payload["role"] == "customer"
    assert expires_at > datetime.now(UTC)

    with pytest.raises(InvalidTokenError):
        decode_token(token, expected_type="refresh")

    with pytest.raises(InvalidTokenError):
        decode_token(token + "tampered", expected_type="access")


def test_opaque_tokens_are_hashed() -> None:
    raw, hashed = generate_opaque_token()
    assert raw != hashed
    assert hash_token(raw) == hashed


async def test_rate_limiter_blocks_after_limit(monkeypatch) -> None:
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.core.rate_limit.get_redis", lambda: fake_redis)
    monkeypatch.setattr(
        "app.core.rate_limit.get_settings",
        lambda: types.SimpleNamespace(rate_limit_enabled=True),
    )

    class FakeClient:
        host = "10.0.0.1"

    class FakeRequest:
        client = FakeClient()

    limiter = RateLimiter(limit=2, window_seconds=60, scope="test")
    await limiter(FakeRequest())  # type: ignore[arg-type]
    await limiter(FakeRequest())  # type: ignore[arg-type]
    with pytest.raises(RateLimitError) as exc:
        await limiter(FakeRequest())  # type: ignore[arg-type]
    assert exc.value.headers["Retry-After"]
    await fake_redis.aclose()


async def test_health_endpoints(client: AsyncClient) -> None:
    live = await client.get("/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "ok"

    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"] == {"database": "ok", "redis": "ok"}


async def test_swagger_ui_uses_local_assets(client: AsyncClient) -> None:
    docs = await client.get("/docs")
    assert docs.status_code == 200
    assert "/static/swagger/swagger-ui-bundle.js" in docs.text
    assert "cdn.jsdelivr.net" not in docs.text
    assert "script-src 'self' 'unsafe-inline'" in docs.headers["content-security-policy"]

    asset = await client.get("/static/swagger/swagger-ui.css")
    assert asset.status_code == 200

    api = await client.get("/health/live")
    assert api.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"


async def test_unknown_route_uses_problem_json(client: AsyncClient) -> None:
    response = await client.get("/does-not-exist")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


async def test_authentication_required(client: AsyncClient) -> None:
    response = await client.get(f"{API}/orders")
    assert response.status_code == 401
    assert response.json()["code"] == "NOT_AUTHENTICATED"
    assert response.headers["www-authenticate"] == "Bearer"
