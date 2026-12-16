"""Operational CLI: admin bootstrap and cleanup command."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app import cli
from app.core.security import hash_password, verify_password
from app.db.session import SessionFactory
from app.models.enums import UserRole
from app.models.user import User

PASSWORD = "Str0ng-Password-123"


async def test_create_admin_creates_verified_admin(capsys: pytest.CaptureFixture[str]) -> None:
    await cli.create_admin("  Admin.Load@Example.com ", PASSWORD, " Load Admin ")

    captured = capsys.readouterr()
    assert captured.out == "admin created: admin.load@example.com\n"
    async with SessionFactory() as session:
        user = await session.scalar(select(User).where(User.email == "admin.load@example.com"))
    assert user is not None
    assert user.role is UserRole.ADMIN
    assert user.is_email_verified is True
    assert user.is_active is True
    assert user.full_name == "Load Admin"
    assert verify_password(PASSWORD, user.hashed_password)


async def test_create_admin_promotes_existing_user(capsys: pytest.CaptureFixture[str]) -> None:
    async with SessionFactory() as session:
        session.add(
            User(
                email="promote@example.com",
                hashed_password=hash_password("Old-Password-123"),
                full_name="Existing Customer",
                role=UserRole.CUSTOMER,
                is_email_verified=False,
                is_active=False,
            )
        )
        await session.commit()

    await cli.create_admin("PROMOTE@example.com", PASSWORD, "New Name")

    captured = capsys.readouterr()
    assert captured.out == "existing user promoted to admin: promote@example.com\n"
    async with SessionFactory() as session:
        user = await session.scalar(select(User).where(User.email == "promote@example.com"))
    assert user is not None
    assert user.role is UserRole.ADMIN
    assert user.is_email_verified is True
    assert user.is_active is True
    assert user.full_name == "Existing Customer"
    assert verify_password("Old-Password-123", user.hashed_password)


async def test_create_admin_rejects_weak_password() -> None:
    with pytest.raises(ValueError, match="at least 12 characters"):
        await cli.create_admin("weak@example.com", "weak", "Weak")

    async with SessionFactory() as session:
        assert await session.scalar(select(User).where(User.email == "weak@example.com")) is None


def _mock_cli_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop() -> None:
        return None

    monkeypatch.setattr(cli, "dispose_engine", noop)


def test_cli_main_create_admin_with_args(monkeypatch: pytest.MonkeyPatch) -> None:
    called: dict[str, str] = {}

    async def fake_create_admin(email: str, password: str, full_name: str) -> None:
        called.update(email=email, password=password, full_name=full_name)

    monkeypatch.setattr(cli, "create_admin", fake_create_admin)
    _mock_cli_runtime(monkeypatch)

    code = cli.main(
        [
            "create-admin",
            "--email",
            "ops@example.com",
            "--password",
            PASSWORD,
            "--full-name",
            "Ops Admin",
        ]
    )

    assert code == 0
    assert called == {"email": "ops@example.com", "password": PASSWORD, "full_name": "Ops Admin"}


def test_cli_main_prompts_for_password(monkeypatch: pytest.MonkeyPatch) -> None:
    called: dict[str, str] = {}

    async def fake_create_admin(email: str, password: str, full_name: str) -> None:
        called.update(email=email, password=password, full_name=full_name)

    monkeypatch.setattr(cli, "create_admin", fake_create_admin)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: PASSWORD)
    _mock_cli_runtime(monkeypatch)

    code = cli.main(["create-admin", "--email", "prompt@example.com"])

    assert code == 0
    assert called == {
        "email": "prompt@example.com",
        "password": PASSWORD,
        "full_name": "Administrator",
    }


def test_cli_main_cleanup_prints_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_run_cleanup() -> dict[str, int]:
        return {"email_verification_tokens": 2, "outbox_messages": 1}

    monkeypatch.setattr(cli, "run_cleanup", fake_run_cleanup)
    _mock_cli_runtime(monkeypatch)

    code = cli.main(["cleanup"])

    assert code == 0
    assert capsys.readouterr().out == ('{"email_verification_tokens": 2, "outbox_messages": 1}\n')


def test_cli_main_reports_invalid_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fail_create_admin(_email: str, _password: str, _full_name: str) -> None:
        raise ValueError("password must contain an uppercase letter")

    monkeypatch.setattr(cli, "create_admin", fail_create_admin)
    _mock_cli_runtime(monkeypatch)

    code = cli.main(["create-admin", "--email", "x@example.com", "--password", "weak"])

    assert code == 1
    assert "invalid input: password must contain an uppercase letter" in capsys.readouterr().err
