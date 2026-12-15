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
    currency: str = "BRL"

    email_backend: Literal["console", "smtp"] = "console"
    email_from: str = "no-reply@commerce.local"
    frontend_url: str = "http://localhost:3000"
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
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
