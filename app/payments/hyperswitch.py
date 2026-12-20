"""Hyperswitch payment provider adapter using the HTTP API directly.

Hyperswitch is an Apache-2.0, self-hostable payments platform
(https://github.com/juspay/hyperswitch). The adapter depends only on ``httpx``
(already part of the stack), so no proprietary SDK is required. Configure it
with:

    PAYMENT_PROVIDER=hyperswitch
    PAYMENT_WEBHOOK_SECRET=<payment_response_hash_key>
    PAYMENT_PROVIDER_OPTIONS={"api_key":"snd_...","api_base":"https://hyperswitch.example.com"}

``api_key`` belongs in a Secret (or external secret manager); never commit it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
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


def _required_string(obj: dict[str, Any], key: str, message: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _invalid_payload(message)
    return value


def _build_http_client(api_base: str, api_key: str, timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=api_base.rstrip("/"),
        timeout=httpx.Timeout(timeout),
        headers={
            "api-key": api_key,
            "Accept": "application/json",
        },
        follow_redirects=False,
    )


class HyperswitchPaymentProvider(PaymentProvider):
    """Minimal Hyperswitch Payments/Refunds adapter.

    Events expected from Hyperswitch:
    - ``payment_succeeded`` -> ``SUCCEEDED``
    - ``payment_failed`` / ``payment_cancelled`` / ``payment_expired`` -> ``FAILED``
    - ``refund_succeeded`` -> ``REFUNDED``
    - ``refund_failed`` -> ``REFUND_FAILED``
    - demais eventos -> ``IGNORED``

    Configure the outgoing webhook to ``POST /api/v1/webhooks/payments/hyperswitch``
    and set ``payment_response_hash_key`` on the business profile to the same
    value as ``PAYMENT_WEBHOOK_SECRET``.
    """

    name = "hyperswitch"
    capabilities = PaymentCapabilities(
        supports_refund=True,
        supports_partial_refund=True,
        supports_pix=True,
        webhook_signature_header="X-Webhook-Signature-512",
    )

    def __init__(
        self,
        *,
        api_key: str,
        webhook_secret: str,
        api_base: str,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not api_key.strip() or not api_base.strip():
            raise AppError(
                "PAYMENT_PROVIDER_NOT_CONFIGURED",
                "Hyperswitch provider requires api_key and api_base in PAYMENT_PROVIDER_OPTIONS",
                status_code=503,
            )
        if timeout_seconds <= 0:
            raise ValueError("timeout must be positive")
        self._api_key = api_key.strip()
        self._webhook_secret = webhook_secret.encode("utf-8")
        self._api_base = api_base.strip()
        self._timeout_seconds = timeout_seconds

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            async with _build_http_client(
                self._api_base, self._api_key, self._timeout_seconds
            ) as client:
                response = await client.request(method, path, json=json_body)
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
            "/payments",
            json_body={
                "amount": _minor_units(amount),
                "currency": currency.upper(),
                "capture_method": "automatic",
                "confirm": False,
                "customer": {"email": customer_email},
                "description": f"Order {order_number}",
                "metadata": {"order_number": order_number},
            },
        )
        reference = payload.get("payment_id")
        client_secret = payload.get("client_secret")
        if not isinstance(reference, str) or not reference:
            raise PaymentProviderError("Payment provider returned an incomplete payment intent")
        if not isinstance(client_secret, str) or not client_secret:
            raise PaymentProviderError("Payment provider returned an incomplete payment intent")
        redirect_url: str | None = None
        next_action = payload.get("next_action")
        if isinstance(next_action, dict):
            redirect = next_action.get("redirect_to_url")
            if isinstance(redirect, str) and redirect:
                redirect_url = redirect
        return PaymentIntent(
            reference=reference,
            client_secret=client_secret,
            status=str(payload.get("status") or "unknown"),
            redirect_url=redirect_url,
        )

    async def cancel_payment(self, *, reference: str) -> bool:
        payload = await self._request(
            "POST",
            f"/payments/{quote(reference, safe='')}/cancel",
            json_body={"cancellation_reason": "requested_by_customer"},
        )
        return str(payload.get("status") or "").lower() == "cancelled"

    async def refund(
        self,
        *,
        reference: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> RefundResult:
        body: dict[str, Any] = {
            "payment_id": reference,
            "amount": _minor_units(amount),
            "refund_type": "instant",
        }
        if reason:
            body["reason"] = reason
        if idempotency_key:
            # Hyperswitch uses refund_id for refund idempotency; derive a
            # stable, URL/JSON-safe id from the local idempotency key.
            digest = hashlib.sha256(f"{reference}:{idempotency_key}".encode()).hexdigest()
            body["refund_id"] = f"rf_{digest[:24]}"
        payload = await self._request("POST", "/refunds", json_body=body)
        refund_id = payload.get("refund_id")
        status = payload.get("status")
        raw_amount = payload.get("amount")
        if not isinstance(refund_id, str) or not refund_id:
            raise PaymentProviderError("Payment provider returned an incomplete refund")
        if not isinstance(status, str) or not status:
            raise PaymentProviderError("Payment provider returned an incomplete refund")
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, int) or raw_amount <= 0:
            raise PaymentProviderError("Payment provider returned an incomplete refund")
        raw_currency = payload.get("currency")
        currency_value = (
            raw_currency.strip().upper()
            if isinstance(raw_currency, str) and raw_currency.strip()
            else None
        )
        return RefundResult(
            reference=refund_id,
            status=status.lower(),
            amount=(Decimal(raw_amount) / Decimal(100)).quantize(Decimal("0.01")),
            currency=currency_value,
        )

    def parse_webhook(self, payload: bytes, headers: Mapping[str, str]) -> PaymentEventData:
        signature_header = _header(headers, self.capabilities.webhook_signature_header)
        if not signature_header:
            raise InvalidSignatureError()
        expected = hmac.new(self._webhook_secret, payload, hashlib.sha512).hexdigest()
        candidate = signature_header.strip().lower()
        if not candidate or not hmac.compare_digest(expected, candidate):
            raise InvalidSignatureError()

        try:
            body: Any = json.loads(payload)
        except ValueError as exc:
            raise _invalid_payload() from exc
        if not isinstance(body, dict):
            raise _invalid_payload()
        event_id = body.get("event_id")
        raw_type = body.get("event_type")
        content = body.get("content")
        if not isinstance(event_id, str) or not event_id:
            raise _invalid_payload("Event id is missing")
        if not isinstance(raw_type, str) or not raw_type:
            raise _invalid_payload("Event type is missing")
        if not isinstance(content, dict):
            raise _invalid_payload("Webhook content is malformed")
        content_type = content.get("type")
        if not isinstance(content_type, str) or not content_type:
            raise _invalid_payload("Webhook content type is missing")
        obj = content.get("object")
        if not isinstance(obj, dict):
            raise _invalid_payload("Webhook content object is malformed")

        event_type, reference, amount, currency, refund_reference = self._normalize(
            raw_type, content_type, obj
        )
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
        self, raw_type: str, content_type: str, obj: dict[str, Any]
    ) -> tuple[PaymentEventType, str, Decimal | None, str | None, str | None]:
        currency = self._currency(obj)
        if raw_type == "payment_succeeded":
            if content_type != "payment_details":
                raise _invalid_payload("Payment webhook content type is invalid")
            reference = _required_string(obj, "payment_id", "Payment id is missing")
            raw_amount = obj.get("amount_received")
            if raw_amount is None:
                raw_amount = obj.get("amount")
            return (
                PaymentEventType.SUCCEEDED,
                reference,
                _money_from_minor(raw_amount),
                currency,
                None,
            )
        if raw_type in {"payment_failed", "payment_cancelled", "payment_expired"}:
            if content_type != "payment_details":
                raise _invalid_payload("Payment webhook content type is invalid")
            reference = _required_string(obj, "payment_id", "Payment id is missing")
            return PaymentEventType.FAILED, reference, None, currency, None
        if raw_type in {"refund_succeeded", "refund_failed"}:
            if content_type != "refund_details":
                raise _invalid_payload("Refund webhook content type is invalid")
            reference = _required_string(obj, "payment_id", "Payment id is missing")
            refund_id = _required_string(obj, "refund_id", "Refund id is missing")
            amount = _money_from_minor(obj.get("amount"))
            event_type = (
                PaymentEventType.REFUNDED
                if raw_type == "refund_succeeded"
                else PaymentEventType.REFUND_FAILED
            )
            return event_type, reference, amount, currency, refund_id

        # Unrelated events (disputes, payouts, mandates, ...) or informational
        # payment/refund lifecycle updates are acknowledged and ignored.
        fallback = obj.get("payment_id") or obj.get("refund_id") or ""
        reference = fallback if isinstance(fallback, str) else ""
        return PaymentEventType.IGNORED, reference, None, None, None
