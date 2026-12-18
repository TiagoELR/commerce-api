"""MFA (TOTP), captcha helpers and auth protection tests."""

from __future__ import annotations

import types

import pytest
from httpx import AsyncClient
from pydantic import SecretStr

from app.core.errors import AppError, ServiceUnavailableError
from app.core.mfa import generate_totp_secret, provisioning_uri, totp_code, verify_totp
from tests.helpers import API, PASSWORD, auth_headers, login, register_and_login

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


def test_totp_matches_rfc6238_vectors() -> None:
    assert totp_code(RFC_SECRET, timestamp=59, digits=8) == "94287082"
    assert totp_code(RFC_SECRET, timestamp=1111111109, digits=8) == "07081804"
    assert verify_totp(RFC_SECRET, "94287082", timestamp=59, digits=8)
    assert verify_totp(RFC_SECRET, "287082", timestamp=60)
    assert not verify_totp(RFC_SECRET, "000000", timestamp=59)
    assert not verify_totp(None, "123456")
    assert not verify_totp("not-base32!", "123456")
    assert not verify_totp(RFC_SECRET, "abc")
    secret = generate_totp_secret()
    assert verify_totp(secret, totp_code(secret))
    assert "otpauth://totp/" in provisioning_uri(secret, "user@example.com")


async def test_mfa_setup_enable_login_and_disable(
    client: AsyncClient, outbox: dict[str, str]
) -> None:
    email = "mfa@example.com"
    tokens = await register_and_login(client, outbox, email)
    headers = auth_headers(tokens)

    setup = await client.post(f"{API}/auth/mfa/setup", headers=headers)
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")

    bad_enable = await client.post(
        f"{API}/auth/mfa/enable", headers=headers, json={"code": "000000"}
    )
    assert bad_enable.status_code == 400
    assert bad_enable.json()["code"] == "INVALID_MFA_CODE"

    enable = await client.post(
        f"{API}/auth/mfa/enable", headers=headers, json={"code": totp_code(secret)}
    )
    assert enable.status_code == 200

    missing = await client.post(f"{API}/auth/login", json={"email": email, "password": PASSWORD})
    assert missing.status_code == 401
    assert missing.json()["code"] == "INVALID_MFA_CODE"

    ok = await client.post(
        f"{API}/auth/login",
        json={"email": email, "password": PASSWORD, "otp": totp_code(secret)},
    )
    assert ok.status_code == 200, ok.text

    wrong_password = await client.post(
        f"{API}/auth/mfa/disable",
        headers=headers,
        json={"password": "wrong-password", "code": totp_code(secret)},
    )
    assert wrong_password.status_code == 401

    disabled = await client.post(
        f"{API}/auth/mfa/disable",
        headers=headers,
        json={"password": PASSWORD, "code": totp_code(secret)},
    )
    assert disabled.status_code == 200
    assert (await login(client, email))["access_token"]


async def test_mfa_enable_requires_setup_and_admin_mfa_enforcement(
    client: AsyncClient, outbox: dict[str, str], monkeypatch: pytest.MonkeyPatch, db
) -> None:
    from app.api import deps
    from tests.helpers import promote_to_admin, register, verify_email

    email = "admin2@example.com"
    await register(client, email)
    await verify_email(client, outbox)
    await promote_to_admin(db, email)
    tokens = await login(client, email)
    headers = auth_headers(tokens)

    not_configured = await client.post(
        f"{API}/auth/mfa/enable", headers=headers, json={"code": "123456"}
    )
    assert not_configured.status_code == 409
    assert not_configured.json()["code"] == "MFA_NOT_CONFIGURED"

    monkeypatch.setattr(
        deps, "get_settings", lambda: types.SimpleNamespace(admin_mfa_required=True)
    )
    blocked = await client.get(f"{API}/admin/audit-logs", headers=headers)
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "MFA_REQUIRED"

    setup = await client.post(f"{API}/auth/mfa/setup", headers=headers)
    secret = setup.json()["secret"]
    enable = await client.post(
        f"{API}/auth/mfa/enable", headers=headers, json={"code": totp_code(secret)}
    )
    assert enable.status_code == 200
    allowed = await client.get(f"{API}/admin/audit-logs", headers=headers)
    assert allowed.status_code == 200


async def test_captcha_verification_paths(
    monkeypatch: pytest.MonkeyPatch, client: AsyncClient
) -> None:
    from app.core import captcha

    settings = types.SimpleNamespace(
        captcha_provider="turnstile",
        captcha_secret=SecretStr("captcha-secret"),
    )
    monkeypatch.setattr(captcha, "get_settings", lambda: settings)

    with pytest.raises(AppError) as missing:
        await captcha.verify_captcha(None)
    assert missing.value.code == "CAPTCHA_REQUIRED"

    monkeypatch.setattr(captcha, "_post_form", lambda url, payload: {"success": False})
    with pytest.raises(AppError) as failed:
        await captcha.verify_captcha("token")
    assert failed.value.code == "CAPTCHA_FAILED"

    monkeypatch.setattr(captcha, "_post_form", lambda url, payload: {"success": True})
    await captcha.verify_captcha("token", remote_ip="127.0.0.1")

    def boom(url: str, payload: dict[str, str]) -> dict[str, object]:
        raise OSError("network down")

    monkeypatch.setattr(captcha, "_post_form", boom)
    with pytest.raises(ServiceUnavailableError):
        await captcha.verify_captcha("token")

    async def reject(_token: str | None, *, remote_ip: str | None = None) -> None:
        raise AppError("CAPTCHA_FAILED", "Captcha verification failed", status_code=400)

    monkeypatch.setattr("app.api.v1.auth.verify_captcha", reject)
    response = await client.post(
        f"{API}/auth/register",
        json={
            "email": "captcha@example.com",
            "password": PASSWORD,
            "full_name": "Captcha User",
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == "CAPTCHA_FAILED"
