"""Additional authentication, verification, profile and session tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ServiceUnavailableError
from app.models.user import EmailVerificationToken, PasswordResetToken, User
from tests.helpers import (
    API,
    PASSWORD,
    auth_headers,
    login,
    register,
    register_and_login,
    verify_email,
)


async def test_resend_verification_flow(client: AsyncClient, outbox: dict[str, str]) -> None:
    await register(client, "resend@example.com")
    first_token = outbox["verify"]

    resent = await client.post(
        f"{API}/auth/resend-verification", json={"email": "resend@example.com"}
    )
    assert resent.status_code == 202
    second_token = outbox["verify"]
    assert second_token != first_token

    old = await client.post(f"{API}/auth/verify-email", json={"token": first_token})
    assert old.status_code == 400
    assert old.json()["code"] == "INVALID_VERIFICATION_TOKEN"

    await verify_email(client, outbox)
    reused = await client.post(f"{API}/auth/verify-email", json={"token": second_token})
    assert reused.status_code == 400

    # Neutral responses: already-verified and unknown accounts look the same.
    verified_again = await client.post(
        f"{API}/auth/resend-verification", json={"email": "resend@example.com"}
    )
    assert verified_again.status_code == 202
    assert outbox["verify"] == second_token

    unknown = await client.post(
        f"{API}/auth/resend-verification", json={"email": "ghost@example.com"}
    )
    assert unknown.status_code == 202
    assert outbox["verify"] == second_token

    bad_email = await client.post(f"{API}/auth/resend-verification", json={"email": "not-an-email"})
    assert bad_email.status_code == 422


async def test_verify_email_invalid_and_expired(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    invalid = await client.post(f"{API}/auth/verify-email", json={"token": "x" * 32})
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "INVALID_VERIFICATION_TOKEN"

    await register(client, "expired@example.com")
    await db.execute(
        update(EmailVerificationToken).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await db.commit()

    expired = await client.post(f"{API}/auth/verify-email", json={"token": outbox["verify"]})
    assert expired.status_code == 400
    assert expired.json()["code"] == "INVALID_VERIFICATION_TOKEN"


async def test_login_errors_do_not_leak_accounts(client: AsyncClient) -> None:
    unknown = await client.post(
        f"{API}/auth/login", json={"email": "ghost@example.com", "password": PASSWORD}
    )
    assert unknown.status_code == 401
    assert unknown.json()["code"] == "INVALID_CREDENTIALS"

    wrong = await client.post(
        f"{API}/auth/login", json={"email": "ghost@example.com", "password": "Wrong-Password-123"}
    )
    assert wrong.status_code == 401
    assert wrong.json()["code"] == "INVALID_CREDENTIALS"


async def test_update_profile(client: AsyncClient, outbox: dict[str, str]) -> None:
    tokens = await register_and_login(client, outbox, "profile@example.com")
    headers = auth_headers(tokens)

    updated = await client.patch(
        f"{API}/users/me", headers=headers, json={"full_name": "  New Name  "}
    )
    assert updated.status_code == 200
    assert updated.json()["full_name"] == "New Name"

    unchanged = await client.patch(f"{API}/users/me", headers=headers, json={})
    assert unchanged.status_code == 200
    assert unchanged.json()["full_name"] == "New Name"

    invalid = await client.patch(f"{API}/users/me", headers=headers, json={"full_name": "X"})
    assert invalid.status_code == 422


async def test_change_password_revokes_sessions(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    tokens = await register_and_login(client, outbox, "change@example.com")
    headers = auth_headers(tokens)

    wrong_current = await client.post(
        f"{API}/users/me/change-password",
        headers=headers,
        json={"current_password": "Wrong-Password-123", "new_password": "N3w-Strong-Password-456"},
    )
    assert wrong_current.status_code == 401
    assert wrong_current.json()["code"] == "INVALID_CURRENT_PASSWORD"

    changed = await client.post(
        f"{API}/users/me/change-password",
        headers=headers,
        json={"current_password": PASSWORD, "new_password": "N3w-Strong-Password-456"},
    )
    assert changed.status_code == 200

    old_access = await client.get(f"{API}/users/me", headers=headers)
    assert old_access.status_code == 401
    assert old_access.json()["code"] == "TOKEN_REVOKED"

    old_refresh = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert old_refresh.status_code == 401

    old_login = await client.post(
        f"{API}/auth/login", json={"email": "change@example.com", "password": PASSWORD}
    )
    assert old_login.status_code == 401

    new_login = await login(client, "change@example.com", "N3w-Strong-Password-456")
    assert new_login["access_token"]


async def test_inactive_user_is_rejected_everywhere(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    tokens = await register_and_login(client, outbox, "disabled@example.com")
    await db.execute(
        update(User).where(User.email == "disabled@example.com").values(is_active=False)
    )
    await db.commit()

    me = await client.get(f"{API}/users/me", headers=auth_headers(tokens))
    assert me.status_code == 401
    assert me.json()["code"] == "INVALID_TOKEN"

    login_attempt = await client.post(
        f"{API}/auth/login", json={"email": "disabled@example.com", "password": PASSWORD}
    )
    assert login_attempt.status_code == 403
    assert login_attempt.json()["code"] == "ACCOUNT_DISABLED"

    refreshed = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 401

    forgot = await client.post(
        f"{API}/auth/forgot-password", json={"email": "disabled@example.com"}
    )
    assert forgot.status_code == 202
    assert "reset" not in outbox


async def test_reset_token_invalid_and_expired(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    invalid = await client.post(
        f"{API}/auth/reset-password",
        json={"token": "z" * 32, "new_password": "N3w-Strong-Password-456"},
    )
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "INVALID_RESET_TOKEN"

    await register_and_login(client, outbox, "reset-exp@example.com")
    await client.post(f"{API}/auth/forgot-password", json={"email": "reset-exp@example.com"})
    await db.execute(
        update(PasswordResetToken).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await db.commit()

    expired = await client.post(
        f"{API}/auth/reset-password",
        json={"token": outbox["reset"], "new_password": "N3w-Strong-Password-456"},
    )
    assert expired.status_code == 400
    assert expired.json()["code"] == "INVALID_RESET_TOKEN"


async def test_password_reset_request_invalidates_previous_tokens(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    await register_and_login(client, outbox, "reset-old@example.com")
    await client.post(f"{API}/auth/forgot-password", json={"email": "reset-old@example.com"})
    first = outbox["reset"]
    await client.post(f"{API}/auth/forgot-password", json={"email": "reset-old@example.com"})
    second = outbox["reset"]
    assert first != second

    old = await client.post(
        f"{API}/auth/reset-password",
        json={"token": first, "new_password": "N3w-Strong-Password-456"},
    )
    assert old.status_code == 400
    assert old.json()["code"] == "INVALID_RESET_TOKEN"

    fresh = await client.post(
        f"{API}/auth/reset-password",
        json={"token": second, "new_password": "N3w-Strong-Password-456"},
    )
    assert fresh.status_code == 200


async def test_reset_token_is_single_use_under_concurrency(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    await register_and_login(client, outbox, "reset-race@example.com")
    await client.post(f"{API}/auth/forgot-password", json={"email": "reset-race@example.com"})
    token = outbox["reset"]

    async def reset() -> int:
        response = await client.post(
            f"{API}/auth/reset-password",
            json={"token": token, "new_password": "N3w-Strong-Password-456"},
        )
        return response.status_code

    statuses = await asyncio.gather(reset(), reset())
    assert sorted(statuses) == [200, 400]


@pytest.fixture
def auth_rate_limits(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("LOGIN_MAX_FAILED_ATTEMPTS", "3")
    monkeypatch.setenv("LOGIN_LOCKOUT_SECONDS", "60")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_login_account_lockout_after_failed_attempts(
    client: AsyncClient, outbox: dict[str, str], auth_rate_limits
) -> None:
    await register(client, "lockout@example.com")
    await verify_email(client, outbox)

    for _ in range(3):
        failed = await client.post(
            f"{API}/auth/login",
            json={"email": "lockout@example.com", "password": "Wrong-Password-123"},
        )
        assert failed.status_code == 401
        assert failed.json()["code"] == "INVALID_CREDENTIALS"

    locked = await client.post(
        f"{API}/auth/login", json={"email": "lockout@example.com", "password": PASSWORD}
    )
    assert locked.status_code == 429
    assert locked.json()["code"] == "RATE_LIMITED"
    assert int(locked.headers["Retry-After"]) >= 1

    # Unknown accounts follow the same policy (no enumeration signal).
    for _ in range(3):
        ghost = await client.post(
            f"{API}/auth/login",
            json={"email": "ghost-lockout@example.com", "password": "Wrong-Password-123"},
        )
        assert ghost.status_code == 401
    ghost_locked = await client.post(
        f"{API}/auth/login",
        json={"email": "ghost-lockout@example.com", "password": PASSWORD},
    )
    assert ghost_locked.status_code == 429
    assert ghost_locked.json()["code"] == "RATE_LIMITED"


async def test_successful_login_clears_account_failures(
    client: AsyncClient, outbox: dict[str, str], auth_rate_limits
) -> None:
    email = "lockout-reset@example.com"
    await register(client, email)
    await verify_email(client, outbox)

    for _ in range(2):
        failed = await client.post(
            f"{API}/auth/login", json={"email": email, "password": "Wrong-Password-123"}
        )
        assert failed.status_code == 401
    assert (await login(client, email))["access_token"]

    for _ in range(2):
        failed = await client.post(
            f"{API}/auth/login", json={"email": email, "password": "Wrong-Password-123"}
        )
        assert failed.status_code == 401
    # Counter was cleared by the successful login; two failures are not a lockout.
    assert (await login(client, email))["access_token"]


async def test_login_lockout_fails_closed_when_redis_unavailable(
    auth_rate_limits, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.rate_limit import check_login_lockout

    def unavailable() -> None:
        raise RuntimeError("Redis client is not initialized")

    monkeypatch.setattr("app.core.rate_limit.get_redis", unavailable)
    with pytest.raises(ServiceUnavailableError) as exc:
        await check_login_lockout("locked@example.com")
    assert exc.value.code == "RATE_LIMIT_UNAVAILABLE"
    assert exc.value.headers["Retry-After"] == "1"
