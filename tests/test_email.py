"""Transactional e-mail delivery: console logging, SMTP and link generation."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from app.core.config import get_settings
from app.services import email as email_module
from app.services.email import send_email, send_password_reset_email, send_verification_email


@pytest.fixture
def email_env(monkeypatch):
    """Patch environment variables and reset cached settings around a test."""
    with monkeypatch.context() as patch:
        patch.setenv("EMAIL_BACKEND", "console")
        get_settings.cache_clear()
        yield patch
    get_settings.cache_clear()


class FakeSMTP:
    instances: list[FakeSMTP] = []

    def __init__(self, host: str, port: int, timeout: int) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.calls: list[tuple[str, object]] = []
        self.message: EmailMessage | None = None
        self.closed = False
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *_args: object) -> None:
        self.closed = True

    def starttls(self, context: object) -> None:
        self.calls.append(("starttls", context))

    def login(self, user: str, password: str) -> None:
        self.calls.append(("login", (user, password)))

    def send_message(self, message: EmailMessage) -> None:
        self.message = message


async def test_console_backend_logs_verification_link(email_env, monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    class FakeLogger:
        def info(self, event: str, **kwargs: object) -> None:
            captured.append({"event": event, **kwargs})

    monkeypatch.setattr(email_module, "logger", FakeLogger())
    email_env.setenv("FRONTEND_URL", "https://shop.example.com")
    get_settings.cache_clear()

    token = "a/b+c=d&e"
    await send_verification_email("buyer@example.com", token)

    assert len(captured) == 1
    assert captured[0]["event"] == "email_console_backend"
    assert captured[0]["to"] == "buyer@example.com"
    assert "body" not in captured[0]
    body_length = captured[0]["body_length"]
    assert isinstance(body_length, int)
    assert body_length > 0
    assert token not in str(captured[0])
    assert "https://shop.example.com" not in str(captured[0])


async def test_console_backend_logs_password_reset_link(email_env, monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    class FakeLogger:
        def info(self, event: str, **kwargs: object) -> None:
            captured.append({"event": event, **kwargs})

    monkeypatch.setattr(email_module, "logger", FakeLogger())
    email_env.setenv("FRONTEND_URL", "https://shop.example.com")
    get_settings.cache_clear()

    await send_password_reset_email("buyer@example.com", "reset/token+1")

    assert captured[0]["subject"] == "Recuperação de senha"
    assert "body" not in captured[0]
    assert "reset/token+1" not in str(captured[0])
    assert "reset%2Ftoken%2B1" not in str(captured[0])


async def test_smtp_backend_uses_starttls_and_login(email_env, monkeypatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSMTP)
    email_env.setenv("EMAIL_BACKEND", "smtp")
    email_env.setenv("SMTP_HOST", "smtp.test")
    email_env.setenv("SMTP_PORT", "2525")
    email_env.setenv("SMTP_STARTTLS", "true")
    email_env.setenv("SMTP_USER", "mailer")
    email_env.setenv("SMTP_PASSWORD", "smtp-secret")
    email_env.setenv("EMAIL_FROM", "no-reply@shop.example.com")
    get_settings.cache_clear()

    await send_email("buyer@example.com", "Assunto", "Corpo da mensagem")

    [smtp] = FakeSMTP.instances
    assert (smtp.host, smtp.port, smtp.timeout) == ("smtp.test", 2525, 10)
    assert smtp.closed is True
    assert [name for name, _ in smtp.calls] == ["starttls", "login"]
    assert smtp.calls[1][1] == ("mailer", "smtp-secret")
    message = smtp.message
    assert message is not None
    assert message["From"] == "no-reply@shop.example.com"
    assert message["To"] == "buyer@example.com"
    assert message["Subject"] == "Assunto"
    assert "Corpo da mensagem" in message.get_content()


async def test_smtp_backend_without_starttls_or_login(email_env, monkeypatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSMTP)
    email_env.setenv("EMAIL_BACKEND", "smtp")
    email_env.setenv("SMTP_HOST", "smtp.test")
    email_env.setenv("SMTP_STARTTLS", "false")
    email_env.setenv("SMTP_USER", "")
    get_settings.cache_clear()

    await send_email("buyer@example.com", "Assunto", "Corpo")

    [smtp] = FakeSMTP.instances
    assert smtp.calls == []
    message = smtp.message
    assert message is not None
    assert message["To"] == "buyer@example.com"
