"""Payment provider registry."""

from __future__ import annotations

from app.core.config import get_settings
from app.core.errors import AppError
from app.payments.base import PaymentProvider
from app.payments.fake import FakePaymentProvider


def get_payment_provider(name: str | None = None) -> PaymentProvider:
    settings = get_settings()
    provider_name = (name or settings.payment_provider).lower()
    if provider_name == "fake":
        return FakePaymentProvider(settings.payment_webhook_secret.get_secret_value())
    raise AppError(
        "UNSUPPORTED_PAYMENT_PROVIDER",
        f"Payment provider '{provider_name}' is not configured",
        status_code=400,
    )
