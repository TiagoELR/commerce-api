"""Payment provider webhooks (signature verified, idempotent)."""

from __future__ import annotations

from fastapi import APIRouter, Header, Request

from app.api.deps import Uow
from app.core.errors import AppError
from app.core.metrics import PAYMENT_WEBHOOKS
from app.schemas.common import Message
from app.services import orders as order_service

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/payments/{provider_name}", response_model=Message)
async def payment_webhook(
    provider_name: str,
    request: Request,
    uow: Uow,
    signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
) -> Message:
    payload = await request.body()
    try:
        processed = await order_service.handle_payment_webhook(
            uow, provider_name, payload, signature
        )
    except AppError as exc:
        PAYMENT_WEBHOOKS.labels(provider=provider_name, result=exc.code.lower()).inc()
        raise
    return Message(detail="processed" if processed else "ignored (duplicate event)")
