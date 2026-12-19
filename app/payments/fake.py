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
from decimal import Decimal, InvalidOperation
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
            data = body["data"]
            if not isinstance(data, dict):
                raise TypeError("data must be an object")
            reference = str(data["reference"])
            raw_amount = data.get("amount")
            amount: Decimal | None = None
            if raw_amount is not None:
                try:
                    amount = Decimal(str(raw_amount))
                except (InvalidOperation, ValueError) as exc:
                    raise AppError(
                        "INVALID_WEBHOOK_PAYLOAD",
                        "Webhook amount is malformed",
                        status_code=400,
                    ) from exc
                if amount <= 0:
                    raise AppError(
                        "INVALID_WEBHOOK_PAYLOAD",
                        "Webhook amount must be positive",
                        status_code=400,
                    )
            refund_reference_raw = data.get("refund_reference") or data.get("refund_id")
            refund_reference = (
                str(refund_reference_raw) if refund_reference_raw is not None else None
            )
            raw_currency = data.get("currency")
            currency = str(raw_currency).upper() if raw_currency is not None else None
        except AppError:
            raise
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
            amount=amount,
            currency=currency,
            refund_reference=refund_reference,
        )

    async def cancel_payment(self, *, reference: str) -> bool:
        return True

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        return RefundResult(
            reference=f"refund_{reference}_{secrets.token_hex(4)}",
            status="refunded",
            amount=amount,
            currency=currency,
        )


def sign_payload(payload: bytes, secret: str) -> str:
    """Helper for integration tests and local tooling."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
