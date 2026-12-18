"""Transactional outbox: enqueue in the request transaction, deliver in a worker."""

from __future__ import annotations

import structlog

from app.core.config import get_settings
from app.core.metrics import OUTBOX_MESSAGES
from app.db.session import SessionFactory
from app.db.uow import UnitOfWork
from app.models.outbox import OutboxMessage
from app.repositories.outbox import FAILED, OutboxRepository
from app.services.email import send_password_reset_email, send_verification_email

logger = structlog.get_logger(__name__)

TOPIC_VERIFICATION = "email.verification"
TOPIC_RECOVERY = "email.password_reset"
TOPIC_WEBHOOK = "webhook.delivery"
RETRYABLE_TOPICS = frozenset({TOPIC_VERIFICATION, TOPIC_RECOVERY, TOPIC_WEBHOOK})


async def enqueue_verification(uow: UnitOfWork, *, to: str, token: str) -> None:
    await uow.outbox.enqueue(
        topic=TOPIC_VERIFICATION,
        payload={"to": to, "token": token},
        max_attempts=get_settings().outbox_max_attempts,
    )


async def enqueue_password_reset(uow: UnitOfWork, *, to: str, token: str) -> None:
    await uow.outbox.enqueue(
        topic=TOPIC_RECOVERY,
        payload={"to": to, "token": token},
        max_attempts=get_settings().outbox_max_attempts,
    )


async def _deliver(message: OutboxMessage) -> None:
    if message.topic == TOPIC_WEBHOOK:
        # Imported lazily to keep the webhook service free to import topic names.
        from app.services.webhooks import deliver_webhook

        await deliver_webhook(message)
        return
    to = str(message.payload.get("to", ""))
    token = str(message.payload.get("token", ""))
    if not to or not token:
        raise ValueError(f"outbox payload for {message.topic} is incomplete")
    if message.topic == TOPIC_VERIFICATION:
        await send_verification_email(to, token)
    elif message.topic == TOPIC_RECOVERY:
        await send_password_reset_email(to, token)
    else:
        raise ValueError(f"unknown outbox topic: {message.topic}")


def _retry_delay_seconds(attempts: int) -> int:
    return min(2**attempts, 300)


async def dispatch_batch() -> int:
    """Claim and deliver one batch. Returns the number of claimed messages."""
    settings = get_settings()
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        await repo.requeue_stale(
            visibility_timeout_seconds=settings.outbox_visibility_timeout_seconds
        )
        messages = await repo.claim_batch(
            limit=settings.outbox_batch_size,
            visibility_timeout_seconds=settings.outbox_visibility_timeout_seconds,
        )
        for message in messages:
            try:
                await _deliver(message)
            except Exception as exc:
                delay = _retry_delay_seconds(message.attempts)
                await repo.mark_failed(message, str(exc), retry_delay_seconds=delay)
                result = "failed" if message.status == FAILED else "retry"
                OUTBOX_MESSAGES.labels(topic=message.topic, result=result).inc()
                logger.warning(
                    "outbox_delivery_failed",
                    message_id=str(message.id),
                    topic=message.topic,
                    attempts=message.attempts,
                    result=result,
                    retry_in=delay,
                    error=str(exc),
                )
            else:
                await repo.mark_sent(message)
                OUTBOX_MESSAGES.labels(topic=message.topic, result="sent").inc()
                logger.info(
                    "outbox_delivered",
                    message_id=str(message.id),
                    topic=message.topic,
                    attempts=message.attempts,
                )
    return len(messages)
