"""Security primitives and infrastructure endpoints."""

from __future__ import annotations

import types
from datetime import UTC, datetime, timedelta

import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.errors import RateLimitError, ServiceUnavailableError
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
from tests.helpers import (
    API,
    auth_headers,
    login,
    register,
    register_and_login,
    verify_email,
)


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


def test_jwt_without_kid_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    import jwt

    from app.core import config as config_module
    from app.core import security as security_module

    settings = config_module.Settings(
        _env_file=None,
        environment="test",
        secret_key="s" * 40,
        jwt_keys={"v1": "k" * 40},
        jwt_active_kid="v1",
    )
    monkeypatch.setattr(security_module, "get_settings", lambda: settings)
    now = datetime.now(UTC)
    payload = {
        "sub": "user-id",
        "role": "customer",
        "type": "access",
        "jti": "jti-1",
        "sv": 0,
        "iat": now,
        "exp": now + timedelta(minutes=15),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
    }
    # A token signed with SECRET_KEY (or any key) but lacking kid is legacy/invalid.
    legacy = jwt.encode(payload, settings.secret_key.get_secret_value(), algorithm="HS256")
    with pytest.raises(InvalidTokenError):
        decode_token(legacy, expected_type="access")
    no_kid_with_keyring = jwt.encode(payload, "k" * 40, algorithm="HS256")
    with pytest.raises(InvalidTokenError):
        decode_token(no_kid_with_keyring, expected_type="access")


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
    # Increment and TTL are written atomically, so the counter always expires.
    assert await fake_redis.ttl("ratelimit:test:ip:10.0.0.1") > 0
    await fake_redis.aclose()


async def test_rate_limiter_fails_open_when_redis_unavailable(monkeypatch) -> None:
    def unavailable() -> None:
        raise RuntimeError("Redis client is not initialized")

    monkeypatch.setattr("app.core.rate_limit.get_redis", unavailable)
    monkeypatch.setattr(
        "app.core.rate_limit.get_settings",
        lambda: types.SimpleNamespace(rate_limit_enabled=True),
    )

    class FakeClient:
        host = "10.0.0.2"

    class FakeRequest:
        client = FakeClient()

    limiter = RateLimiter(limit=1, window_seconds=60, scope="unavailable")
    await limiter(FakeRequest())  # type: ignore[arg-type]


async def test_rate_limiter_fails_closed_for_sensitive_scope(monkeypatch) -> None:
    def unavailable() -> None:
        raise RuntimeError("Redis client is not initialized")

    monkeypatch.setattr("app.core.rate_limit.get_redis", unavailable)
    monkeypatch.setattr(
        "app.core.rate_limit.get_settings",
        lambda: types.SimpleNamespace(rate_limit_enabled=True),
    )

    class FakeClient:
        host = "10.0.0.3"

    class FakeRequest:
        client = FakeClient()

    limiter = RateLimiter(limit=1, window_seconds=60, scope="login", fail_open=False)
    with pytest.raises(ServiceUnavailableError) as exc:
        await limiter(FakeRequest())  # type: ignore[arg-type]
    assert exc.value.code == "RATE_LIMIT_UNAVAILABLE"
    assert exc.value.status_code == 503
    assert exc.value.headers["Retry-After"] == "1"


async def test_rate_limiter_keys_authenticated_requests_by_user(monkeypatch) -> None:
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.core.rate_limit.get_redis", lambda: fake_redis)
    monkeypatch.setattr(
        "app.core.rate_limit.get_settings",
        lambda: types.SimpleNamespace(rate_limit_enabled=True),
    )
    token, _jti, _exp = create_access_token(subject="user-123", role="customer")

    class FakeClient:
        host = "10.0.0.4"

    class FakeRequest:
        def __init__(self) -> None:
            self.client = FakeClient()
            self.headers = {"authorization": f"Bearer {token}"}

    limiter = RateLimiter(limit=1, window_seconds=60, scope="checkout", by_user=True)
    await limiter(FakeRequest())  # type: ignore[arg-type]
    with pytest.raises(RateLimitError):
        await limiter(FakeRequest())  # type: ignore[arg-type]
    keys = [key async for key in fake_redis.scan_iter("ratelimit:checkout:*")]
    assert keys == ["ratelimit:checkout:user:user-123"]
    await fake_redis.aclose()


def test_jwt_key_rotation_accepts_old_kid_and_rejects_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import config as config_module
    from app.core import security as security_module

    old_settings = config_module.Settings(
        _env_file=None,
        environment="test",
        secret_key="o" * 40,
        jwt_keys={"old": "o" * 40},
        jwt_active_kid="old",
    )
    monkeypatch.setattr(security_module, "get_settings", lambda: old_settings)
    old_token, _jti, _exp = create_access_token(subject="user-1", role="customer")
    assert decode_token(old_token, expected_type="access")["sub"] == "user-1"

    rotated = config_module.Settings(
        _env_file=None,
        environment="test",
        secret_key="o" * 40,
        jwt_keys={"old": "o" * 40, "new": "n" * 40},
        jwt_active_kid="new",
    )
    monkeypatch.setattr(security_module, "get_settings", lambda: rotated)
    assert decode_token(old_token, expected_type="access")["sub"] == "user-1"
    new_token, _jti, _exp = create_access_token(subject="user-2", role="customer")
    assert decode_token(new_token, expected_type="access")["sub"] == "user-2"

    monkeypatch.setattr(security_module, "get_settings", lambda: old_settings)
    with pytest.raises(InvalidTokenError):
        # Signed with a key that is not in this env's keyring.
        decode_token(new_token, expected_type="access")
    with pytest.raises(InvalidTokenError):
        decode_token("not-a-jwt", expected_type="access")


async def test_auth_fails_open_when_denylist_redis_unavailable(
    client: AsyncClient, outbox: dict[str, str], monkeypatch
) -> None:
    tokens = await register_and_login(client, outbox, "fail-open@example.com")

    def unavailable() -> None:
        raise RuntimeError("Redis client is not initialized")

    monkeypatch.setattr("app.api.deps.get_redis", unavailable)
    response = await client.get(f"{API}/users/me", headers=auth_headers(tokens))

    assert response.status_code == 200
    assert response.json()["email"] == "fail-open@example.com"


async def test_health_endpoints(client: AsyncClient) -> None:
    live = await client.get("/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "ok"

    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"] == {"database": "ok", "redis": "ok"}


async def test_metrics_expose_build_and_pool_info(client: AsyncClient) -> None:
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert "commerce_api_info" in response.text
    assert 'commerce_db_pool_connections{state="size"}' in response.text
    assert 'commerce_db_pool_connections{state="checked_out"}' in response.text


async def test_auth_metrics_count_outcomes(client: AsyncClient, outbox: dict[str, str]) -> None:
    await register(client)
    await verify_email(client, outbox)
    await login(client)

    response = await client.get("/metrics")
    assert 'commerce_auth_requests_total{action="register",result="success"}' in response.text
    assert 'commerce_auth_requests_total{action="login",result="success"}' in response.text


def test_trace_context_is_attached_to_logs() -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    from app.core.observability import add_trace_context

    assert "trace_id" not in add_trace_context(None, "info", {"event": "x"})

    trace.set_tracer_provider(TracerProvider())
    with trace.get_tracer("test").start_as_current_span("unit"):
        event = add_trace_context(None, "info", {"event": "x"})
    assert len(str(event["trace_id"])) == 32
    assert len(str(event["span_id"])) == 16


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
    assert "strict-transport-security" not in api.headers


async def test_production_app_hides_docs_and_enables_hsts(monkeypatch) -> None:
    from app.core import middleware as middleware_module
    from app.core import observability
    from app.core.config import Settings
    from app.main import create_app

    settings = Settings(
        _env_file=None,
        environment="production",
        secret_key="p" * 40,
        allowed_hosts=["api.example.com"],
        cors_origins=["https://shop.example.com"],
        docs_enabled=True,
        email_backend="smtp",
        smtp_host="smtp.example.com",
        email_delivery="outbox",
        rate_limit_enabled=True,
        admin_mfa_required=True,
        payment_provider="hyperswitch",
        payment_provider_options={
            "api_key": "snd_test_placeholder",
            "api_base": "https://hyperswitch.example.com",
        },
        payment_webhook_secret="w" * 40,
    )
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr(middleware_module, "get_settings", lambda: settings)
    monkeypatch.setattr(observability, "get_settings", lambda: settings)
    monkeypatch.setattr(observability, "_sentry_initialized", False)

    production_app = create_app()
    transport = ASGITransport(app=production_app)
    async with AsyncClient(transport=transport, base_url="http://api.example.com") as prod:
        live = await prod.get("/health/live")
        assert live.status_code == 200
        assert live.headers["strict-transport-security"] == (
            "max-age=63072000; includeSubDomains; preload"
        )
        assert live.headers["x-content-type-options"] == "nosniff"
        assert live.headers["cross-origin-resource-policy"] == "same-origin"
        assert live.headers["cache-control"] == "no-store"

        assert (await prod.get("/docs")).status_code == 404
        assert (await prod.get("/openapi.json")).status_code == 404
        assert (await prod.get("/")).json()["docs"] is None
        # Metrics stay available to the internal Prometheus scrape; the ingress
        # denies the public /metrics path.
        assert (await prod.get("/metrics")).status_code == 200


async def test_unknown_route_uses_problem_json(client: AsyncClient) -> None:
    response = await client.get("/does-not-exist")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


async def test_authentication_required(client: AsyncClient) -> None:
    response = await client.get(f"{API}/orders")
    assert response.status_code == 401
    assert response.json()["code"] == "NOT_AUTHENTICATED"
    assert response.headers["www-authenticate"] == "Bearer"
