"""Deterministic fake provider used locally and in tests.

Webhooks are HMAC-SHA256 signed with PAYMENT_WEBHOOK_SECRET so the whole
signature/idempotency pipeline is exercised without an external dependency.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from app.core.errors import AppError, InvalidSignatureError
from app.payments.base import (
    PaymentCapabilities,
    PaymentEventData,
    PaymentEventType,
    PaymentIntent,
    PaymentProvider,
    RefundResult,
)

_EVENT_TYPES = {
    "payment.succeeded": PaymentEventType.SUCCEEDED,
    "payment.failed": PaymentEventType.FAILED,
    "payment.refunded": PaymentEventType.REFUNDED,
}


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive lookup for plain dicts and Starlette Headers."""
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


class FakePaymentProvider(PaymentProvider):
    name = "fake"
    capabilities = PaymentCapabilities(
        supports_refund=True,
        supports_partial_refund=True,
        supports_pix=False,
        webhook_signature_header="X-Webhook-Signature",
    )

    def __init__(self, webhook_secret: str) -> None:
        self._webhook_secret = webhook_secret.encode("utf-8")

    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent:
        return PaymentIntent(
            reference=f"fake_{order_number}",
            client_secret=f"fake_secret_{secrets.token_urlsafe(24)}",
            status="requires_confirmation",
        )

    def parse_webhook(self, payload: bytes, headers: Mapping[str, str]) -> PaymentEventData:
        signature = _header(headers, self.capabilities.webhook_signature_header)
        expected = hmac.new(self._webhook_secret, payload, hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(expected, signature):
            raise InvalidSignatureError()
        try:
            body: dict[str, Any] = json.loads(payload)
            event_id = str(body["id"])
            raw_type = str(body["type"])
            reference = str(body["data"]["reference"])
        except (ValueError, KeyError, TypeError) as exc:
            raise AppError(
                "INVALID_WEBHOOK_PAYLOAD",
                "Webhook payload is malformed",
                status_code=400,
            ) from exc
        return PaymentEventData(
            id=event_id,
            type=_EVENT_TYPES.get(raw_type, PaymentEventType.IGNORED),
            reference=reference,
            raw=body,
            raw_type=raw_type,
        )

    async def refund(self, *, reference: str, amount: Decimal, currency: str) -> RefundResult:
        return RefundResult(
            reference=f"refund_{reference}",
            status="refunded",
            amount=amount,
        )


def sign_payload(payload: bytes, secret: str) -> str:
    """Helper for integration tests and local tooling."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
