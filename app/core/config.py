"""Application configuration loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SECRET = "dev-insecure-secret-key-change-me-000000"  # noqa: S105
DEFAULT_WEBHOOK_SECRET = "dev-webhook-secret"  # noqa: S105


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "commerce-api"
    environment: Literal["local", "test", "staging", "production"] = "local"
    debug: bool = False
    log_level: str = "INFO"
    api_v1_prefix: str = "/api/v1"
    docs_enabled: bool = True

    secret_key: SecretStr = SecretStr(DEFAULT_SECRET)
    # Key rotation: JWT_KEYS is a JSON object {"kid": "secret"} and
    # JWT_ACTIVE_KID selects which key signs new tokens. Old keys stay valid
    # for verification until all outstanding tokens have expired.
    jwt_active_kid: str = "v1"
    jwt_keys: dict[str, str] = {}
    jwt_algorithm: Literal["HS256", "HS512"] = "HS256"
    jwt_issuer: str = "commerce-api"
    jwt_audience: str = "commerce-clients"
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 30
    email_token_ttl_hours: int = 24
    password_reset_ttl_minutes: int = 30
    # Account-scoped brute-force protection on login (hashed normalized e-mail).
    login_max_failed_attempts: int = 5
    login_lockout_seconds: int = 900
    # Hard cap for request bodies (Content-Length and chunked uploads).
    max_request_body_bytes: int = 1_048_576
    # When true, admin endpoints require MFA to be enabled on the admin user.
    admin_mfa_required: bool = False
    # B2B API keys always expire; callers may request a shorter TTL up to the max.
    api_key_default_ttl_days: int = 90
    api_key_max_ttl_days: int = 365

    database_url: str = "postgresql+asyncpg://commerce:commerce@localhost:5432/commerce"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle_seconds: int = 1800
    db_echo: bool = False
    # Set to 0 in production when DATABASE_URL points at a transaction-pooling
    # PgBouncer: both SQLAlchemy and asyncpg prepared statement caches must be
    # disabled because a server connection can change between statements.
    db_prepared_statement_cache_size: int = 100
    # Optional PostgreSQL session timeouts (milliseconds); 0 leaves them unset.
    db_statement_timeout_ms: int = 0
    db_lock_timeout_ms: int = 0
    db_idle_in_transaction_timeout_ms: int = 0

    redis_url: str = "redis://localhost:6379/0"
    rate_limit_enabled: bool = True
    rate_limit_general_limit: int = 300
    rate_limit_general_window_seconds: int = 60
    rate_limit_checkout_limit: int = 20
    rate_limit_checkout_window_seconds: int = 60
    rate_limit_webhook_limit: int = 120
    rate_limit_webhook_window_seconds: int = 60
    rate_limit_api_key_limit: int = 120
    rate_limit_api_key_window_seconds: int = 60

    # Optional bot protection on register/login (configure the secret only
    # when captcha_provider is not "none").
    captcha_provider: Literal["none", "turnstile", "hcaptcha"] = "none"
    captcha_secret: SecretStr = SecretStr("")
    # Runtime feature flags as JSON, e.g. FEATURE_FLAGS='{"new_checkout": false}'.
    feature_flags: dict[str, bool] = {}

    # Observability
    otel_enabled: bool = False
    otel_service_name: str = "commerce-api"
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"
    otel_exporter_otlp_headers: str = ""
    otel_traces_sample_ratio: float = 0.1
    otel_exporter_timeout_seconds: float = 10.0
    sentry_dsn: SecretStr | None = None
    sentry_traces_sample_rate: float = 0.0

    cors_origins: list[str] = []
    allowed_hosts: list[str] = ["*"]

    payment_provider: str = "fake"
    payment_webhook_secret: SecretStr = SecretStr(DEFAULT_WEBHOOK_SECRET)
    # Provider-specific runtime options as JSON, e.g. '{"api_base":"https://..."}'.
    # Put real credentials in a Secret and keep them out of version control.
    payment_provider_options: dict[str, str] = {}
    payment_provider_timeout_seconds: float = 10.0
    currency: str = "BRL"

    email_backend: Literal["console", "smtp"] = "console"
    email_from: str = "no-reply@commerce.local"
    frontend_url: str = "http://localhost:3000"
    # sync: send inside the request (local/tests); outbox: worker delivers with retry.
    email_delivery: Literal["sync", "outbox"] = "sync"
    outbox_poll_seconds: float = 2.0
    outbox_batch_size: int = 20
    outbox_max_attempts: int = 5
    outbox_visibility_timeout_seconds: int = 300
    webhook_timeout_seconds: float = 10.0
    webhook_max_attempts: int = 5
    webhook_allow_private_networks: bool = False
    worker_metrics_port: int = 9100
    # Checkout idempotency claims without a stored response older than this are
    # considered abandoned and may be reclaimed by a retry.
    idempotency_in_progress_timeout_seconds: int = 120
    cleanup_idempotency_days: int = 7
    cleanup_outbox_days: int = 30
    cleanup_cart_days: int = 30
    cleanup_payment_events_days: int = 90
    cleanup_audit_logs_days: int = 365
    cleanup_api_keys_days: int = 180
    cleanup_batch_size: int = 1000
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_starttls: bool = True
    smtp_timeout_seconds: float = 10.0
    circuit_breaker_failure_threshold: int = 5
    circuit_breaker_recovery_seconds: int = 30

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_hardened(self) -> bool:
        """Staging and production share the same fail-closed guardrails."""
        return self.environment in {"staging", "production"}

    def jwt_keyring(self) -> dict[str, str]:
        if self.jwt_keys:
            return dict(self.jwt_keys)
        return {"v1": self.secret_key.get_secret_value()}

    def jwt_signing_key(self) -> tuple[str, str]:
        keyring = self.jwt_keyring()
        kid = self.jwt_active_kid if self.jwt_active_kid in keyring else next(iter(keyring))
        return kid, keyring[kid]

    @model_validator(mode="after")
    def _enforce_production_safety(self) -> "Settings":
        if not 0 <= self.otel_traces_sample_ratio <= 1:
            raise ValueError("OTEL_TRACES_SAMPLE_RATIO must be between 0 and 1")
        if not 0 <= self.sentry_traces_sample_rate <= 1:
            raise ValueError("SENTRY_TRACES_SAMPLE_RATE must be between 0 and 1")
        if self.outbox_batch_size < 1 or self.outbox_max_attempts < 1:
            raise ValueError("OUTBOX_BATCH_SIZE and OUTBOX_MAX_ATTEMPTS must be positive")
        if self.outbox_poll_seconds <= 0:
            raise ValueError("OUTBOX_POLL_SECONDS must be positive")
        if self.webhook_timeout_seconds <= 0:
            raise ValueError("WEBHOOK_TIMEOUT_SECONDS must be positive")
        if self.webhook_max_attempts < 1:
            raise ValueError("WEBHOOK_MAX_ATTEMPTS must be positive")
        if self.payment_provider_timeout_seconds <= 0:
            raise ValueError("PAYMENT_PROVIDER_TIMEOUT_SECONDS must be positive")
        if self.smtp_timeout_seconds <= 0:
            raise ValueError("SMTP_TIMEOUT_SECONDS must be positive")
        if self.circuit_breaker_failure_threshold < 1:
            raise ValueError("CIRCUIT_BREAKER_FAILURE_THRESHOLD must be positive")
        if self.circuit_breaker_recovery_seconds < 1:
            raise ValueError("CIRCUIT_BREAKER_RECOVERY_SECONDS must be positive")
        for name in (
            "rate_limit_general_limit",
            "rate_limit_general_window_seconds",
            "rate_limit_checkout_limit",
            "rate_limit_checkout_window_seconds",
            "rate_limit_webhook_limit",
            "rate_limit_webhook_window_seconds",
            "rate_limit_api_key_limit",
            "rate_limit_api_key_window_seconds",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"{name.upper()} must be positive")
        if self.login_max_failed_attempts < 1:
            raise ValueError("LOGIN_MAX_FAILED_ATTEMPTS must be positive")
        if self.login_lockout_seconds < 1:
            raise ValueError("LOGIN_LOCKOUT_SECONDS must be positive")
        if self.max_request_body_bytes < 1:
            raise ValueError("MAX_REQUEST_BODY_BYTES must be positive")
        if self.idempotency_in_progress_timeout_seconds < 1:
            raise ValueError("IDEMPOTENCY_IN_PROGRESS_TIMEOUT_SECONDS must be positive")
        if self.api_key_default_ttl_days < 1:
            raise ValueError("API_KEY_DEFAULT_TTL_DAYS must be positive")
        if self.api_key_max_ttl_days < self.api_key_default_ttl_days:
            raise ValueError("API_KEY_MAX_TTL_DAYS must be >= API_KEY_DEFAULT_TTL_DAYS")
        if self.db_prepared_statement_cache_size < 0:
            raise ValueError("DB_PREPARED_STATEMENT_CACHE_SIZE must be non-negative")
        for name in (
            "db_statement_timeout_ms",
            "db_lock_timeout_ms",
            "db_idle_in_transaction_timeout_ms",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name.upper()} must be non-negative")
        for name in (
            "cleanup_idempotency_days",
            "cleanup_outbox_days",
            "cleanup_cart_days",
            "cleanup_payment_events_days",
            "cleanup_audit_logs_days",
            "cleanup_api_keys_days",
            "cleanup_batch_size",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"{name.upper()} must be positive")
        if self.jwt_keys:
            if self.jwt_active_kid not in self.jwt_keys:
                raise ValueError("JWT_ACTIVE_KID must exist in JWT_KEYS")
            if any(not key for key in self.jwt_keys.values()):
                raise ValueError("JWT_KEYS must not contain empty secrets")
        if self.captcha_provider != "none" and not self.captcha_secret.get_secret_value().strip():
            raise ValueError("CAPTCHA_SECRET is required when CAPTCHA_PROVIDER is enabled")
        if len(self.currency) != 3 or not self.currency.isalpha():
            raise ValueError("CURRENCY must be a 3-letter ISO code")
        if not self.is_hardened:
            return self

        env = self.environment
        secret = self.secret_key.get_secret_value()
        if secret == DEFAULT_SECRET:
            raise ValueError(f"SECRET_KEY must be overridden in {env}")
        if len(secret) < 32:
            raise ValueError(f"SECRET_KEY must be at least 32 characters in {env}")
        if any(len(key) < 32 for key in self.jwt_keyring().values()):
            raise ValueError(f"Every JWT signing key must be at least 32 characters in {env}")
        if self.jwt_active_kid not in self.jwt_keyring():
            raise ValueError("JWT_ACTIVE_KID must exist in the configured keyring")
        if self.debug:
            raise ValueError(f"DEBUG must be disabled in {env}")
        if "*" in self.allowed_hosts:
            raise ValueError(f"ALLOWED_HOSTS must be explicit in {env}")
        if not self.cors_origins:
            raise ValueError(f"CORS_ORIGINS must be explicit in {env}")
        for origin in self.cors_origins:
            if "*" in origin:
                raise ValueError(f"CORS_ORIGINS must not contain wildcards in {env}")
            if not origin.lower().startswith("https://"):
                raise ValueError(f"CORS_ORIGINS must use https in {env}")
        if self.email_backend != "smtp":
            raise ValueError(f"EMAIL_BACKEND must be smtp in {env}")
        if not self.smtp_host.strip():
            raise ValueError(f"SMTP_HOST must be configured in {env}")
        if self.email_delivery != "outbox":
            raise ValueError(f"EMAIL_DELIVERY must be outbox in {env}")
        if not self.rate_limit_enabled:
            raise ValueError(f"RATE_LIMIT_ENABLED must be true in {env}")
        if not self.admin_mfa_required:
            raise ValueError(f"ADMIN_MFA_REQUIRED must be true in {env}")

        webhook_secret = self.payment_webhook_secret.get_secret_value()
        if webhook_secret == DEFAULT_WEBHOOK_SECRET:
            raise ValueError(f"PAYMENT_WEBHOOK_SECRET must be overridden in {env}")
        if len(webhook_secret) < 32:
            raise ValueError(f"PAYMENT_WEBHOOK_SECRET must be at least 32 characters in {env}")

        provider = self.payment_provider.strip().lower()
        if not provider:
            raise ValueError(f"PAYMENT_PROVIDER must be configured in {env}")
        if self.is_production and provider == "fake":
            raise ValueError("PAYMENT_PROVIDER must not be fake in production")
        if provider == "stripe":
            api_key = self.payment_provider_options.get("api_key", "").strip()
            if not api_key:
                raise ValueError(
                    f"Stripe provider requires api_key in PAYMENT_PROVIDER_OPTIONS in {env}"
                )
            api_base = self.payment_provider_options.get("api_base", "").strip()
            if api_base and not api_base.lower().startswith("https://"):
                raise ValueError(f"Stripe api_base must use https in {env}")
            tolerance_raw = self.payment_provider_options.get(
                "webhook_tolerance_seconds", "300"
            ).strip()
            try:
                tolerance = int(tolerance_raw)
            except ValueError as exc:
                raise ValueError(
                    f"Stripe webhook_tolerance_seconds must be an integer in {env}"
                ) from exc
            if tolerance < 1:
                raise ValueError(f"Stripe webhook_tolerance_seconds must be positive in {env}")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
