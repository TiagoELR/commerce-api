"""Settings validation, especially production safety guardrails."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import DEFAULT_SECRET, Settings

VALID_SECRET = "p" * 40


VALID_WEBHOOK_SECRET = "w" * 40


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
        "email_delivery": "outbox",
        "rate_limit_enabled": True,
        "admin_mfa_required": True,
        "payment_provider": "stripe",
        "payment_provider_options": {"api_key": "sk_test_placeholder"},
        "payment_webhook_secret": VALID_WEBHOOK_SECRET,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_production_settings_accept_explicit_safe_values() -> None:
    settings = _settings()

    assert settings.is_production is True
    assert settings.allowed_hosts == ["api.example.com"]
    assert settings.cors_origins == ["https://shop.example.com"]


def test_staging_settings_share_production_guardrails() -> None:
    settings = _settings(environment="staging", payment_provider="fake")

    assert settings.is_hardened is True
    assert settings.is_production is False

    with pytest.raises(ValidationError, match="SECRET_KEY must be overridden in staging"):
        _settings(environment="staging", secret_key=DEFAULT_SECRET)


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
        ({"cors_origins": ["*"]}, "CORS_ORIGINS must not contain wildcards in production"),
        (
            {"cors_origins": ["http://shop.example.com"]},
            "CORS_ORIGINS must use https in production",
        ),
        ({"email_backend": "console"}, "EMAIL_BACKEND must be smtp in production"),
        ({"smtp_host": "  "}, "SMTP_HOST must be configured in production"),
        ({"email_delivery": "sync"}, "EMAIL_DELIVERY must be outbox in production"),
        ({"rate_limit_enabled": False}, "RATE_LIMIT_ENABLED must be true in production"),
        ({"admin_mfa_required": False}, "ADMIN_MFA_REQUIRED must be true in production"),
        (
            {"payment_webhook_secret": "dev-webhook-secret"},
            "PAYMENT_WEBHOOK_SECRET must be overridden in production",
        ),
        (
            {"payment_webhook_secret": "short"},
            "PAYMENT_WEBHOOK_SECRET must be at least 32 characters",
        ),
        ({"payment_provider": "fake"}, "PAYMENT_PROVIDER must not be fake in production"),
        (
            {"payment_provider_options": {}},
            "Stripe provider requires api_key",
        ),
        (
            {"payment_provider_options": {"api_key": "sk_test", "api_base": "http://x"}},
            "Stripe api_base must use https",
        ),
        (
            {
                "payment_provider_options": {
                    "api_key": "sk_test",
                    "webhook_tolerance_seconds": "0",
                }
            },
            "Stripe webhook_tolerance_seconds must be positive",
        ),
    ],
)
def test_production_settings_reject_unsafe_values(
    overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _settings(**overrides)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"cors_origins": ["*"]}, "CORS_ORIGINS must not contain wildcards in staging"),
        ({"email_delivery": "sync"}, "EMAIL_DELIVERY must be outbox in staging"),
        ({"rate_limit_enabled": False}, "RATE_LIMIT_ENABLED must be true in staging"),
        ({"admin_mfa_required": False}, "ADMIN_MFA_REQUIRED must be true in staging"),
        (
            {"payment_webhook_secret": "dev-webhook-secret"},
            "PAYMENT_WEBHOOK_SECRET must be overridden in staging",
        ),
        ({"payment_provider_options": {}}, "Stripe provider requires api_key"),
    ],
)
def test_staging_settings_reject_unsafe_values(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _settings(environment="staging", **overrides)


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
            "idempotency_in_progress_timeout_seconds",
            0,
            "IDEMPOTENCY_IN_PROGRESS_TIMEOUT_SECONDS must be positive",
        ),
        (
            "db_prepared_statement_cache_size",
            -1,
            "DB_PREPARED_STATEMENT_CACHE_SIZE must be non-negative",
        ),
        ("db_statement_timeout_ms", -1, "DB_STATEMENT_TIMEOUT_MS must be non-negative"),
        ("db_lock_timeout_ms", -1, "DB_LOCK_TIMEOUT_MS must be non-negative"),
        (
            "db_idle_in_transaction_timeout_ms",
            -1,
            "DB_IDLE_IN_TRANSACTION_TIMEOUT_MS must be non-negative",
        ),
        ("cleanup_payment_events_days", 0, "CLEANUP_PAYMENT_EVENTS_DAYS must be positive"),
        ("cleanup_audit_logs_days", 0, "CLEANUP_AUDIT_LOGS_DAYS must be positive"),
        ("cleanup_api_keys_days", 0, "CLEANUP_API_KEYS_DAYS must be positive"),
        ("cleanup_batch_size", 0, "CLEANUP_BATCH_SIZE must be positive"),
        ("webhook_timeout_seconds", 0, "WEBHOOK_TIMEOUT_SECONDS must be positive"),
        ("webhook_max_attempts", 0, "WEBHOOK_MAX_ATTEMPTS must be positive"),
        (
            "payment_provider_timeout_seconds",
            0,
            "PAYMENT_PROVIDER_TIMEOUT_SECONDS must be positive",
        ),
        ("smtp_timeout_seconds", 0, "SMTP_TIMEOUT_SECONDS must be positive"),
        (
            "circuit_breaker_failure_threshold",
            0,
            "CIRCUIT_BREAKER_FAILURE_THRESHOLD must be positive",
        ),
        (
            "circuit_breaker_recovery_seconds",
            0,
            "CIRCUIT_BREAKER_RECOVERY_SECONDS must be positive",
        ),
        ("rate_limit_general_limit", 0, "RATE_LIMIT_GENERAL_LIMIT must be positive"),
        ("rate_limit_checkout_limit", 0, "RATE_LIMIT_CHECKOUT_LIMIT must be positive"),
        ("rate_limit_webhook_limit", 0, "RATE_LIMIT_WEBHOOK_LIMIT must be positive"),
        ("login_max_failed_attempts", 0, "LOGIN_MAX_FAILED_ATTEMPTS must be positive"),
        ("login_lockout_seconds", 0, "LOGIN_LOCKOUT_SECONDS must be positive"),
        ("max_request_body_bytes", 0, "MAX_REQUEST_BODY_BYTES must be positive"),
    ],
)
def test_general_settings_validate_ranges(field: str, value: object, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, environment="test", **{field: value})  # type: ignore[arg-type]


def test_db_connect_args_disable_prepared_statement_caches_for_pgbouncer() -> None:
    from app.db.session import build_connect_args

    settings = Settings(
        _env_file=None,
        environment="test",
        db_prepared_statement_cache_size=0,
        db_statement_timeout_ms=15000,
        db_lock_timeout_ms=5000,
        db_idle_in_transaction_timeout_ms=60000,
    )
    assert build_connect_args(settings) == {
        "prepared_statement_cache_size": 0,
        "statement_cache_size": 0,
        "server_settings": {
            "statement_timeout": "15000",
            "lock_timeout": "5000",
            "idle_in_transaction_session_timeout": "60000",
        },
    }

    defaults = Settings(_env_file=None, environment="test")
    assert build_connect_args(defaults) == {
        "prepared_statement_cache_size": 100,
        "statement_cache_size": 100,
    }


def test_captcha_provider_requires_secret() -> None:
    with pytest.raises(ValidationError, match="CAPTCHA_SECRET is required"):
        Settings(
            _env_file=None,
            environment="test",
            captcha_provider="turnstile",
            captcha_secret="",
        )


def test_jwt_rotation_settings_require_active_kid() -> None:
    with pytest.raises(ValidationError, match="JWT_ACTIVE_KID must exist in JWT_KEYS"):
        _settings(jwt_keys={"old": "k" * 40}, jwt_active_kid="new")

    with pytest.raises(ValidationError, match="at least 32 characters"):
        _settings(jwt_keys={"v1": "short"}, jwt_active_kid="v1")

    settings = _settings(
        jwt_keys={"old": "o" * 40, "new": "n" * 40},
        jwt_active_kid="new",
    )
    assert settings.jwt_signing_key() == ("new", "n" * 40)
    assert settings.jwt_keyring() == {"old": "o" * 40, "new": "n" * 40}
