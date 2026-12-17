"""Application configuration loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SECRET = "dev-insecure-secret-key-change-me-000000"  # noqa: S105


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
    jwt_algorithm: Literal["HS256", "HS512"] = "HS256"
    jwt_issuer: str = "commerce-api"
    jwt_audience: str = "commerce-clients"
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 30
    email_token_ttl_hours: int = 24
    password_reset_ttl_minutes: int = 30

    database_url: str = "postgresql+asyncpg://commerce:commerce@localhost:5432/commerce"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle_seconds: int = 1800
    db_echo: bool = False

    redis_url: str = "redis://localhost:6379/0"
    rate_limit_enabled: bool = True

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
    payment_webhook_secret: SecretStr = SecretStr("dev-webhook-secret")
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
    worker_metrics_port: int = 9100
    cleanup_idempotency_days: int = 7
    cleanup_outbox_days: int = 30
    cleanup_cart_days: int = 30
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_starttls: bool = True

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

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
        if self.payment_provider_timeout_seconds <= 0:
            raise ValueError("PAYMENT_PROVIDER_TIMEOUT_SECONDS must be positive")
        if self.environment != "production":
            return self
        if self.secret_key.get_secret_value() == DEFAULT_SECRET:
            raise ValueError("SECRET_KEY must be overridden in production")
        if len(self.secret_key.get_secret_value()) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters in production")
        if self.debug:
            raise ValueError("DEBUG must be disabled in production")
        if "*" in self.allowed_hosts:
            raise ValueError("ALLOWED_HOSTS must be explicit in production")
        if not self.cors_origins:
            raise ValueError("CORS_ORIGINS must be explicit in production")
        if self.email_backend != "smtp":
            raise ValueError("EMAIL_BACKEND must be smtp in production")
        if not self.smtp_host.strip():
            raise ValueError("SMTP_HOST must be configured in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
