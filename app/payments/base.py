"""Provider-agnostic payment contract.

Every provider (fake, Stripe, Mercado Pago, ...) implements this interface and
maps its native events to :class:`PaymentEventType`. The order service never
depends on provider-specific strings, headers or SDK types.
"""

from __future__ import annotations

import enum
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar

from app.core.errors import UnsupportedPaymentOperation


class PaymentEventType(enum.StrEnum):
    """Canonical events the order lifecycle understands."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REFUNDED = "refunded"
    REFUND_FAILED = "refund_failed"
    IGNORED = "ignored"


@dataclass(frozen=True, slots=True)
class PaymentCapabilities:
    """Static provider features, safe to expose to clients."""

    supports_refund: bool = False
    supports_partial_refund: bool = False
    supports_pix: bool = False
    webhook_signature_header: str = "X-Webhook-Signature"


@dataclass(frozen=True, slots=True)
class PaymentIntent:
    reference: str
    client_secret: str
    status: str
    redirect_url: str | None = None


@dataclass(frozen=True, slots=True)
class PaymentEventData:
    id: str
    type: PaymentEventType
    reference: str
    raw: dict[str, Any]
    raw_type: str = ""
    # Optional amount for payment/refund events (in major currency units).
    amount: Decimal | None = None
    # Optional ISO currency code reported by the provider.
    currency: str | None = None
    # Provider-side refund identifier, used to reconcile with local Refund rows.
    refund_reference: str | None = None


@dataclass(frozen=True, slots=True)
class RefundResult:
    reference: str
    status: str
    amount: Decimal
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Runtime configuration handed to provider factories.

    `options` carries provider-specific values (API base URL, account id, ...)
    so adding a provider does not require new application settings.
    """

    webhook_secret: str
    environment: str
    options: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float = 10.0


class PaymentProvider(ABC):
    name: ClassVar[str]
    capabilities: ClassVar[PaymentCapabilities] = PaymentCapabilities()

    @abstractmethod
    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent: ...

    @abstractmethod
    def parse_webhook(self, payload: bytes, headers: Mapping[str, str]) -> PaymentEventData:
        """Verify authenticity and normalize the provider payload.

        Implementations must reject unsigned/invalid requests with
        ``InvalidSignatureError`` and malformed bodies with an ``AppError``.
        """

    async def cancel_payment(self, *, reference: str) -> bool:
        """Cancel an outstanding payment intent.

        Returns True when the provider cancelled/voided the intent. Providers
        that cannot cancel may keep the default False; the order service logs
        that cancellation was not propagated.
        """
        return False

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        raise UnsupportedPaymentOperation("refunds")
