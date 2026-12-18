"""Payment provider webhooks (signature verified, idempotent)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.api.deps import Uow
from app.core.errors import AppError
from app.core.metrics import PAYMENT_WEBHOOKS
from app.core.rate_limit import webhook_limiter
from app.schemas.common import Message
from app.services import orders as order_service

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post(
    "/payments/{provider_name}",
    response_model=Message,
    dependencies=[Depends(webhook_limiter)],
)
async def payment_webhook(
    provider_name: str,
    request: Request,
    uow: Uow,
) -> Message:
    payload = await request.body()
    try:
        processed = await order_service.handle_payment_webhook(
            uow, provider_name, payload, request.headers
        )
    except AppError as exc:
        PAYMENT_WEBHOOKS.labels(provider=provider_name, result=exc.code.lower()).inc()
        raise
    return Message(detail="processed" if processed else "ignored (duplicate event)")
