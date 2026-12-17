"""Settings validation, especially production safety guardrails."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import DEFAULT_SECRET, Settings

VALID_SECRET = "p" * 40


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "environment": "production",
        "secret_key": VALID_SECRET,
        "allowed_hosts": ["api.example.com"],
        "cors_origins": ["https://shop.example.com"],
        "debug": False,
        "email_backend": "smtp",
        "smtp_host": "smtp.example.com",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_production_settings_accept_explicit_safe_values() -> None:
    settings = _settings()

    assert settings.is_production is True
    assert settings.allowed_hosts == ["api.example.com"]
    assert settings.cors_origins == ["https://shop.example.com"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"secret_key": DEFAULT_SECRET}, "SECRET_KEY must be overridden in production"),
        ({"secret_key": "too-short"}, "SECRET_KEY must be at least 32 characters"),
        ({"debug": True}, "DEBUG must be disabled in production"),
        (
            {"allowed_hosts": ["api.example.com", "*"]},
            "ALLOWED_HOSTS must be explicit in production",
        ),
        ({"cors_origins": []}, "CORS_ORIGINS must be explicit in production"),
        ({"email_backend": "console"}, "EMAIL_BACKEND must be smtp in production"),
        ({"smtp_host": "  "}, "SMTP_HOST must be configured in production"),
    ],
)
def test_production_settings_reject_unsafe_values(
    overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _settings(**overrides)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("otel_traces_sample_ratio", -0.1, "OTEL_TRACES_SAMPLE_RATIO"),
        ("otel_traces_sample_ratio", 1.1, "OTEL_TRACES_SAMPLE_RATIO"),
        ("sentry_traces_sample_rate", 1.5, "SENTRY_TRACES_SAMPLE_RATE"),
        ("outbox_batch_size", 0, "OUTBOX_BATCH_SIZE and OUTBOX_MAX_ATTEMPTS"),
        ("outbox_max_attempts", 0, "OUTBOX_BATCH_SIZE and OUTBOX_MAX_ATTEMPTS"),
        ("outbox_poll_seconds", 0, "OUTBOX_POLL_SECONDS must be positive"),
        (
            "payment_provider_timeout_seconds",
            0,
            "PAYMENT_PROVIDER_TIMEOUT_SECONDS must be positive",
        ),
    ],
)
def test_general_settings_validate_ranges(field: str, value: object, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, environment="test", **{field: value})  # type: ignore[arg-type]
