"""Deterministic fake provider used locally and in tests.

Webhooks are HMAC-SHA256 signed with PAYMENT_WEBHOOK_SECRET so the whole
signature/idempotency pipeline is exercised without an external dependency.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from decimal import Decimal
from typing import Any

from app.core.errors import AppError, InvalidSignatureError
from app.payments.base import PaymentEventData, PaymentIntent, PaymentProvider


class FakePaymentProvider(PaymentProvider):
    name = "fake"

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

    def parse_webhook(self, payload: bytes, signature: str | None) -> PaymentEventData:
        expected = hmac.new(self._webhook_secret, payload, hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(expected, signature):
            raise InvalidSignatureError()
        try:
            body: dict[str, Any] = json.loads(payload)
            event_id = str(body["id"])
            event_type = str(body["type"])
            reference = str(body["data"]["reference"])
        except (ValueError, KeyError, TypeError) as exc:
            raise AppError(
                "INVALID_WEBHOOK_PAYLOAD",
                "Webhook payload is malformed",
                status_code=400,
            ) from exc
        return PaymentEventData(id=event_id, type=event_type, reference=reference, raw=body)


def sign_payload(payload: bytes, secret: str) -> str:
    """Helper for integration tests and local tooling."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
