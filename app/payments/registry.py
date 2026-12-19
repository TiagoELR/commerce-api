"""Provider registry: plug a new gateway in without touching the order flow."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.core.config import get_settings
from app.core.errors import AppError
from app.payments.base import PaymentCapabilities, PaymentProvider, ProviderConfig
from app.payments.fake import FakePaymentProvider
from app.payments.stripe import (
    DEFAULT_API_BASE,
    DEFAULT_WEBHOOK_TOLERANCE_SECONDS,
    StripePaymentProvider,
)

ProviderFactory = Callable[[ProviderConfig], PaymentProvider]


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    name: str
    factory: ProviderFactory
    capabilities: PaymentCapabilities


_REGISTRY: dict[str, ProviderSpec] = {}


def register_provider(spec: ProviderSpec, *, override: bool = False) -> None:
    """Register a provider factory.

    Raises ValueError on duplicate names unless ``override`` is set (useful in
    tests). Called at import time by built-in providers and by plugins.
    """
    key = spec.name.strip().lower()
    if not key:
        raise ValueError("provider name cannot be empty")
    if key in _REGISTRY and not override:
        raise ValueError(f"payment provider '{key}' is already registered")
    _REGISTRY[key] = ProviderSpec(name=key, factory=spec.factory, capabilities=spec.capabilities)


def _config() -> ProviderConfig:
    settings = get_settings()
    return ProviderConfig(
        webhook_secret=settings.payment_webhook_secret.get_secret_value(),
        environment=settings.environment,
        options=settings.payment_provider_options,
        timeout_seconds=settings.payment_provider_timeout_seconds,
    )


def get_provider_spec(name: str) -> ProviderSpec:
    key = name.strip().lower()
    spec = _REGISTRY.get(key)
    if spec is None:
        available = ", ".join(sorted(_REGISTRY)) or "none"
        raise AppError(
            "UNSUPPORTED_PAYMENT_PROVIDER",
            f"Payment provider '{key}' is not configured (available: {available})",
            status_code=400,
        )
    return spec


def get_payment_provider(name: str | None = None) -> PaymentProvider:
    settings = get_settings()
    key = (name or settings.payment_provider).strip().lower()
    spec = get_provider_spec(key)
    return spec.factory(_config())


def list_providers() -> list[ProviderSpec]:
    return [_REGISTRY[key] for key in sorted(_REGISTRY)]


def unregister_provider(name: str) -> bool:
    """Remove a provider (tests and hot-reload tooling)."""
    return _REGISTRY.pop(name.strip().lower(), None) is not None


def configured_provider_name() -> str:
    return get_settings().payment_provider.strip().lower()


def _stripe_factory(config: ProviderConfig) -> PaymentProvider:
    api_key = config.options.get("api_key", "").strip()
    if not api_key:
        raise AppError(
            "PAYMENT_PROVIDER_NOT_CONFIGURED",
            "Stripe provider requires api_key in PAYMENT_PROVIDER_OPTIONS",
            status_code=503,
        )
    tolerance_raw = config.options.get(
        "webhook_tolerance_seconds", str(DEFAULT_WEBHOOK_TOLERANCE_SECONDS)
    )
    try:
        tolerance_seconds = int(tolerance_raw)
    except ValueError as exc:
        raise AppError(
            "PAYMENT_PROVIDER_NOT_CONFIGURED",
            "Stripe webhook_tolerance_seconds must be an integer",
            status_code=503,
        ) from exc
    if tolerance_seconds < 1:
        raise AppError(
            "PAYMENT_PROVIDER_NOT_CONFIGURED",
            "Stripe webhook_tolerance_seconds must be positive",
            status_code=503,
        )
    return StripePaymentProvider(
        api_key=api_key,
        webhook_secret=config.webhook_secret,
        api_base=config.options.get("api_base", DEFAULT_API_BASE),
        tolerance_seconds=tolerance_seconds,
        timeout_seconds=config.timeout_seconds,
    )


register_provider(
    ProviderSpec(
        name=FakePaymentProvider.name,
        factory=lambda config: FakePaymentProvider(config.webhook_secret),
        capabilities=FakePaymentProvider.capabilities,
    )
)
register_provider(
    ProviderSpec(
        name=StripePaymentProvider.name,
        factory=_stripe_factory,
        capabilities=StripePaymentProvider.capabilities,
    )
)
