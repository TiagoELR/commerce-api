"""Resilience primitives, feature flags and OpenAPI contract tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.core.circuit_breaker import CircuitBreaker, CircuitOpenError
from app.core.config import Settings
from app.core.features import is_feature_enabled


def test_circuit_breaker_transitions() -> None:
    breaker = CircuitBreaker("smtp", failure_threshold=2, recovery_seconds=30)
    assert breaker.allow(now=0)
    breaker.record_failure(now=1)
    assert breaker.allow(now=2)
    breaker.record_failure(now=3)
    assert not breaker.allow(now=10)
    # Cooldown elapsed -> half-open probe allowed.
    assert breaker.allow(now=34)
    # Probe failed -> window restarted.
    breaker.record_failure(now=34)
    assert not breaker.allow(now=40)
    assert breaker.allow(now=65)
    breaker.record_success()
    assert breaker.allow(now=100)


async def test_smtp_circuit_breaker_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import email as email_module

    email_module.reset_smtp_breaker()
    settings = Settings(
        _env_file=None,
        environment="staging",
        secret_key="s" * 40,
        allowed_hosts=["api.staging.example.com"],
        cors_origins=["https://shop.staging.example.com"],
        email_backend="smtp",
        smtp_host="smtp.example.com",
        email_delivery="outbox",
        rate_limit_enabled=True,
        admin_mfa_required=True,
        payment_webhook_secret="w" * 40,
        smtp_timeout_seconds=3.5,
        circuit_breaker_failure_threshold=2,
        circuit_breaker_recovery_seconds=60,
    )
    monkeypatch.setattr(email_module, "get_settings", lambda: settings)

    captured: dict[str, object] = {}

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            captured.update(host=host, port=port, timeout=timeout)

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def starttls(self, context: object) -> None:
            return None

        def login(self, user: str, password: str) -> None:
            return None

        def send_message(self, message: object) -> None:
            raise OSError("smtp down")

    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSMTP)
    for _ in range(2):
        with pytest.raises(OSError):
            await email_module.send_email("to@example.com", "subject", "body")
    assert captured["timeout"] == 3.5

    with pytest.raises(CircuitOpenError):
        await email_module.send_email("to@example.com", "subject", "body")
    email_module.reset_smtp_breaker()


def test_feature_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.core.features.get_settings",
        lambda: SimpleNamespace(feature_flags={"new_checkout": True}),
    )
    assert is_feature_enabled("new_checkout") is True
    assert is_feature_enabled("missing") is False
    assert is_feature_enabled("missing", default=True) is True


async def test_span_annotation_handles_inactive_span() -> None:
    from app.core.observability import annotate_current_span

    annotate_current_span(**{"order.id": "123", "empty": None})


def test_openapi_snapshot_matches_application() -> None:
    from app.main import app

    snapshot = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    assert snapshot.exists(), "Run `make openapi` to generate docs/openapi.json"
    current = json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert snapshot.read_text(encoding="utf-8") == current


def test_configured_captcha_secret_is_secret() -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        captcha_provider="turnstile",
        captcha_secret=SecretStr("token"),
    )
    assert settings.captcha_provider == "turnstile"
