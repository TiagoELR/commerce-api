"""Stripe payment provider adapter using the HTTP API directly.

The adapter depends only on ``httpx`` (already part of the stack), so no
proprietary SDK is required. Configure it with:

    PAYMENT_PROVIDER=stripe
    PAYMENT_PROVIDER_OPTIONS={"api_key":"sk_live_...","api_base":"https://api.stripe.com"}

``api_key`` belongs in a Secret (or external secret manager); never commit it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from app.core.errors import AppError, InvalidSignatureError, PaymentProviderError
from app.payments.base import (
    PaymentCapabilities,
    PaymentEventData,
    PaymentEventType,
    PaymentIntent,
    PaymentProvider,
    RefundResult,
)

DEFAULT_API_BASE = "https://api.stripe.com"
DEFAULT_WEBHOOK_TOLERANCE_SECONDS = 300


def _header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _invalid_payload(message: str = "Webhook payload is malformed") -> AppError:
    return AppError("INVALID_WEBHOOK_PAYLOAD", message, status_code=400)


def _money_from_minor(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid_payload("Webhook amount is malformed")
    if value <= 0:
        raise _invalid_payload("Webhook amount must be positive")
    return (Decimal(value) / Decimal(100)).quantize(Decimal("0.01"))


def _minor_units(amount: Decimal) -> int:
    value = int((amount * Decimal(100)).to_integral_value())
    if value <= 0:
        raise PaymentProviderError("Payment amount must be positive")
    return value


def _build_http_client(api_base: str, api_key: str, timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=api_base.rstrip("/"),
        timeout=httpx.Timeout(timeout),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
        follow_redirects=False,
    )


class StripePaymentProvider(PaymentProvider):
    """Minimal Stripe PaymentIntents/Refunds adapter.

    Events expected from Stripe:
    - ``payment_intent.succeeded`` -> ``SUCCEEDED``
    - ``payment_intent.payment_failed`` / ``payment_intent.canceled`` -> ``FAILED``
    - ``refund.created`` / ``refund.updated`` (non-failed) -> ``REFUNDED``
    - ``charge.refunded`` when the full charge amount was refunded -> ``REFUNDED``

    Subscribe the webhook endpoint to those events (or at least the
    ``payment_intent.*``, ``refund.*`` family and ``charge.refunded``).
    """

    name = "stripe"
    capabilities = PaymentCapabilities(
        supports_refund=True,
        supports_partial_refund=True,
        supports_pix=True,
        webhook_signature_header="Stripe-Signature",
    )

    def __init__(
        self,
        *,
        api_key: str,
        webhook_secret: str,
        api_base: str = DEFAULT_API_BASE,
        tolerance_seconds: int = DEFAULT_WEBHOOK_TOLERANCE_SECONDS,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not api_key.strip():
            raise AppError(
                "PAYMENT_PROVIDER_NOT_CONFIGURED",
                "Stripe provider requires api_key in PAYMENT_PROVIDER_OPTIONS",
                status_code=503,
            )
        if tolerance_seconds < 1:
            raise ValueError("webhook tolerance must be positive")
        if timeout_seconds <= 0:
            raise ValueError("timeout must be positive")
        self._api_key = api_key.strip()
        self._webhook_secret = webhook_secret.encode("utf-8")
        self._api_base = api_base.strip() or DEFAULT_API_BASE
        self._tolerance_seconds = tolerance_seconds
        self._timeout_seconds = timeout_seconds

    async def _request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            async with _build_http_client(
                self._api_base, self._api_key, self._timeout_seconds
            ) as client:
                response = await client.request(method, path, data=data, headers=headers)
        except httpx.HTTPError as exc:
            raise PaymentProviderError("Payment provider is unavailable") from exc
        if response.status_code >= 400:
            raise PaymentProviderError("Payment provider rejected the request")
        try:
            payload = response.json()
        except ValueError as exc:
            raise PaymentProviderError("Payment provider returned an invalid response") from exc
        if not isinstance(payload, dict):
            raise PaymentProviderError("Payment provider returned an invalid response")
        return payload

    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent:
        payload = await self._request(
            "POST",
            "/v1/payment_intents",
            data={
                "amount": str(_minor_units(amount)),
                "currency": currency.lower(),
                "metadata[order_number]": order_number,
                "receipt_email": customer_email,
                "automatic_payment_methods[enabled]": "true",
            },
        )
        reference = payload.get("id")
        client_secret = payload.get("client_secret")
        if not isinstance(reference, str) or not isinstance(client_secret, str):
            raise PaymentProviderError("Payment provider returned an incomplete payment intent")
        redirect_url: str | None = None
        next_action = payload.get("next_action")
        if isinstance(next_action, dict):
            redirect = next_action.get("redirect_to_url")
            if isinstance(redirect, dict) and isinstance(redirect.get("url"), str):
                redirect_url = redirect["url"]
        return PaymentIntent(
            reference=reference,
            client_secret=client_secret,
            status=str(payload.get("status") or "unknown"),
            redirect_url=redirect_url,
        )

    def parse_webhook(self, payload: bytes, headers: Mapping[str, str]) -> PaymentEventData:
        signature_header = _header(headers, self.capabilities.webhook_signature_header)
        if not signature_header:
            raise InvalidSignatureError()
        timestamp: str | None = None
        signatures: list[str] = []
        for part in signature_header.split(","):
            key, separator, value = part.strip().partition("=")
            if not separator:
                continue
            if key == "t":
                timestamp = value
            elif key == "v1":
                signatures.append(value)
        if not timestamp or not signatures:
            raise InvalidSignatureError()
        try:
            timestamp_int = int(timestamp)
        except ValueError as exc:
            raise InvalidSignatureError() from exc
        if abs(int(time.time()) - timestamp_int) > self._tolerance_seconds:
            raise InvalidSignatureError()
        signed = f"{timestamp}.".encode() + payload
        expected = hmac.new(self._webhook_secret, signed, hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
            raise InvalidSignatureError()

        try:
            body: Any = json.loads(payload)
        except ValueError as exc:
            raise _invalid_payload() from exc
        if not isinstance(body, dict):
            raise _invalid_payload()
        event_id = body.get("id")
        raw_type = body.get("type")
        data = body.get("data")
        obj = data.get("object") if isinstance(data, dict) else None
        if (
            not isinstance(event_id, str)
            or not isinstance(raw_type, str)
            or not isinstance(obj, dict)
        ):
            raise _invalid_payload()

        event_type, reference, amount, currency, refund_reference = self._normalize(raw_type, obj)
        return PaymentEventData(
            id=event_id,
            type=event_type,
            reference=reference,
            raw=body,
            raw_type=raw_type,
            amount=amount,
            currency=currency,
            refund_reference=refund_reference,
        )

    @staticmethod
    def _currency(obj: dict[str, Any]) -> str | None:
        raw = obj.get("currency")
        if isinstance(raw, str) and raw.strip():
            return raw.strip().upper()
        return None

    def _normalize(
        self, raw_type: str, obj: dict[str, Any]
    ) -> tuple[PaymentEventType, str, Decimal | None, str | None, str | None]:
        currency = self._currency(obj)
        if raw_type in {
            "payment_intent.succeeded",
            "payment_intent.payment_failed",
            "payment_intent.canceled",
        }:
            reference = obj.get("id")
            if not isinstance(reference, str) or not reference:
                raise _invalid_payload("Payment intent id is missing")
            if raw_type == "payment_intent.succeeded":
                return (
                    PaymentEventType.SUCCEEDED,
                    reference,
                    _money_from_minor(obj.get("amount_received")),
                    currency,
                    None,
                )
            return PaymentEventType.FAILED, reference, None, currency, None

        if raw_type in {"refund.created", "refund.updated"}:
            reference = obj.get("payment_intent") or obj.get("charge") or obj.get("id")
            if not isinstance(reference, str) or not reference:
                raise _invalid_payload("Refund reference is missing")
            refund_id = obj.get("id")
            if not isinstance(refund_id, str) or not refund_id:
                raise _invalid_payload("Refund id is missing")
            status = str(obj.get("status") or "").lower()
            amount = _money_from_minor(obj.get("amount"))
            if status in {"failed", "canceled", "cancelled"}:
                return PaymentEventType.REFUND_FAILED, reference, amount, currency, refund_id
            return PaymentEventType.REFUNDED, reference, amount, currency, refund_id

        if raw_type == "charge.refunded":
            reference = obj.get("payment_intent") or obj.get("id")
            if not isinstance(reference, str) or not reference:
                raise _invalid_payload("Charge reference is missing")
            amount = _money_from_minor(obj.get("amount_refunded"))
            charge_amount = obj.get("amount")
            full_refund = (
                isinstance(charge_amount, int)
                and amount is not None
                and (Decimal(amount) * Decimal(100) >= Decimal(charge_amount))
            )
            if not full_refund:
                return PaymentEventType.IGNORED, reference, None, currency, None
            charge_id = obj.get("id")
            refund_reference = f"charge_{charge_id}" if isinstance(charge_id, str) else None
            return PaymentEventType.REFUNDED, reference, amount, currency, refund_reference

        reference = obj.get("payment_intent") or obj.get("id")
        if not isinstance(reference, str):
            reference = ""
        return PaymentEventType.IGNORED, reference, None, currency, None

    async def cancel_payment(self, *, reference: str) -> bool:
        payload = await self._request(
            "POST",
            f"/v1/payment_intents/{quote(reference, safe='')}/cancel",
        )
        return str(payload.get("status") or "").lower() in {"canceled", "cancelled"}

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        payload = await self._request(
            "POST",
            "/v1/refunds",
            data={
                "payment_intent": reference,
                "amount": str(_minor_units(amount)),
            },
            idempotency_key=idempotency_key,
        )
        refund_id = payload.get("id")
        if not isinstance(refund_id, str) or not refund_id:
            raise PaymentProviderError("Payment provider returned an incomplete refund")
        refund_amount = _money_from_minor(payload.get("amount"))
        raw_currency = payload.get("currency")
        refund_currency = (
            raw_currency.strip().upper()
            if isinstance(raw_currency, str) and raw_currency.strip()
            else None
        )
        return RefundResult(
            reference=refund_id,
            status=str(payload.get("status") or "pending"),
            amount=refund_amount if refund_amount is not None else amount.quantize(Decimal("0.01")),
            currency=refund_currency,
        )
