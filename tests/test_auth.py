"""Authentication, session rotation and account recovery."""

from __future__ import annotations

from httpx import AsyncClient

from tests.helpers import (
    API,
    PASSWORD,
    auth_headers,
    login,
    register,
    register_and_login,
    verify_email,
)


async def test_register_requires_email_verification(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    body = await register(client)
    assert body["email"] == "customer@example.com"
    assert body["is_email_verified"] is False
    assert "password" not in body and "hashed_password" not in body

    response = await client.post(
        f"{API}/auth/login",
        json={"email": "customer@example.com", "password": PASSWORD},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "EMAIL_NOT_VERIFIED"

    await verify_email(client, outbox)
    tokens = await login(client)
    assert tokens["token_type"] == "bearer"
    assert tokens["expires_in"] > 0


async def test_duplicate_registration_conflicts(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    await register(client)
    response = await client.post(
        f"{API}/auth/register",
        json={
            "email": "CUSTOMER@example.com",
            "password": PASSWORD,
            "full_name": "Other",
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "EMAIL_ALREADY_REGISTERED"


async def test_weak_password_rejected(client: AsyncClient) -> None:
    response = await client.post(
        f"{API}/auth/register",
        json={"email": "weak@example.com", "password": "short", "full_name": "Weak"},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


async def test_me_and_refresh_rotation(client: AsyncClient, outbox: dict[str, str]) -> None:
    tokens = await register_and_login(client, outbox)
    headers = auth_headers(tokens)

    me = await client.get(f"{API}/users/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["email"] == "customer@example.com"

    refreshed = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 200
    new_tokens = refreshed.json()
    assert new_tokens["refresh_token"] != tokens["refresh_token"]

    # Reusing the rotated token must revoke the whole family.
    reuse = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert reuse.status_code == 401
    assert reuse.json()["code"] == "REFRESH_TOKEN_REUSED"

    family_revoked = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": new_tokens["refresh_token"]}
    )
    assert family_revoked.status_code == 401


async def test_logout_revokes_session(client: AsyncClient, outbox: dict[str, str]) -> None:
    tokens = await register_and_login(client, outbox)
    headers = auth_headers(tokens)

    response = await client.post(
        f"{API}/auth/logout",
        headers=headers,
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert response.status_code == 204

    refreshed = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 401

    # Access token is denylisted by jti until it expires.
    me = await client.get(f"{API}/users/me", headers=headers)
    assert me.status_code == 401
    assert me.json()["code"] == "TOKEN_REVOKED"


async def test_password_reset_flow(client: AsyncClient, outbox: dict[str, str]) -> None:
    tokens = await register_and_login(client, outbox)

    response = await client.post(
        f"{API}/auth/forgot-password", json={"email": "customer@example.com"}
    )
    assert response.status_code == 202

    new_password = "N3w-Strong-Password-456"
    reset = await client.post(
        f"{API}/auth/reset-password",
        json={"token": outbox["reset"], "new_password": new_password},
    )
    assert reset.status_code == 200

    old_login = await client.post(
        f"{API}/auth/login",
        json={"email": "customer@example.com", "password": PASSWORD},
    )
    assert old_login.status_code == 401

    new_login = await client.post(
        f"{API}/auth/login",
        json={"email": "customer@example.com", "password": new_password},
    )
    assert new_login.status_code == 200

    # Outstanding access tokens are revoked immediately through session_version.
    old_access = await client.get(f"{API}/users/me", headers=auth_headers(tokens))
    assert old_access.status_code == 401
    assert old_access.json()["code"] == "TOKEN_REVOKED"

    # Previous refresh token family was revoked.
    refreshed = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 401

    # Reset token is single-use.
    replay = await client.post(
        f"{API}/auth/reset-password",
        json={"token": outbox["reset"], "new_password": new_password},
    )
    assert replay.status_code == 400


async def test_forgot_password_does_not_leak_accounts(client: AsyncClient) -> None:
    response = await client.post(f"{API}/auth/forgot-password", json={"email": "ghost@example.com"})
    assert response.status_code == 202
    assert "reset" not in response.json()


async def test_registration_survives_sync_email_failure(client: AsyncClient, monkeypatch) -> None:
    async def broken_email(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("smtp offline")

    monkeypatch.setattr("app.services.auth.send_verification_email", broken_email)

    user = await register(client, "email-outage@example.com")

    assert user["email"] == "email-outage@example.com"
    assert user["is_email_verified"] is False


async def test_password_reset_request_survives_sync_email_failure(
    client: AsyncClient, outbox: dict[str, str], monkeypatch
) -> None:
    await register(client, "reset-outage@example.com")

    async def broken_email(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("smtp offline")

    monkeypatch.setattr("app.services.auth.send_password_reset_email", broken_email)
    response = await client.post(
        f"{API}/auth/forgot-password", json={"email": "reset-outage@example.com"}
    )

    assert response.status_code == 202
    assert "reset" not in response.json()
