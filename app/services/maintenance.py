"""Retention jobs: prune stale credentials, idempotency keys, carts and outbox rows.

Run from a CronJob (`python -m app.cli cleanup`) or manually. Every statement is
idempotent, so overlapping runs are harmless.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import delete, exists, update

from app.core.config import get_settings
from app.db.session import SessionFactory
from app.models.cart import Cart, CartItem
from app.models.enums import CartStatus
from app.models.idempotency import IdempotencyKey
from app.models.outbox import OutboxMessage
from app.models.user import (
    EmailVerificationToken,
    PasswordResetToken,
    RefreshToken,
)
from app.repositories.base import affected_rows
from app.repositories.outbox import FAILED, SENT

logger = structlog.get_logger(__name__)

# Tokens are kept a little past expiry for audit; anything older is pruned.
TOKEN_RETENTION_DAYS = 7


def _days_ago(days: int, now: datetime) -> datetime:
    return now - timedelta(days=days)


async def purge_expired_credentials(now: datetime) -> dict[str, int]:
    """Delete expired e-mail/reset tokens and long-dead refresh tokens."""
    token_cutoff = _days_ago(TOKEN_RETENTION_DAYS, now)
    async with SessionFactory() as session:
        verification = await session.execute(
            delete(EmailVerificationToken).where(EmailVerificationToken.expires_at < token_cutoff)
        )
        reset = await session.execute(
            delete(PasswordResetToken).where(PasswordResetToken.expires_at < token_cutoff)
        )
        refresh = await session.execute(
            delete(RefreshToken).where(RefreshToken.expires_at < token_cutoff)
        )
        await session.commit()
    return {
        "email_verification_tokens": affected_rows(verification),
        "password_reset_tokens": affected_rows(reset),
        "refresh_tokens": affected_rows(refresh),
    }


async def purge_idempotency_keys(now: datetime) -> int:
    cutoff = _days_ago(get_settings().cleanup_idempotency_days, now)
    async with SessionFactory() as session:
        result = await session.execute(
            delete(IdempotencyKey).where(IdempotencyKey.created_at < cutoff)
        )
        await session.commit()
    return affected_rows(result)


async def purge_outbox(now: datetime) -> int:
    """Delete delivered/dead messages; pending rows are never touched."""
    cutoff = _days_ago(get_settings().cleanup_outbox_days, now)
    async with SessionFactory() as session:
        result = await session.execute(
            delete(OutboxMessage).where(
                OutboxMessage.status.in_((SENT, FAILED)),
                OutboxMessage.created_at < cutoff,
            )
        )
        await session.commit()
    return affected_rows(result)


async def abandon_stale_carts(now: datetime) -> dict[str, int]:
    """Mark inactive carts as abandoned and drop empty ones past retention."""
    cutoff = _days_ago(get_settings().cleanup_cart_days, now)
    async with SessionFactory() as session:
        abandoned = await session.execute(
            update(Cart)
            .where(Cart.status == CartStatus.ACTIVE, Cart.updated_at < cutoff)
            .values(status=CartStatus.ABANDONED)
        )
        has_items = exists().where(CartItem.cart_id == Cart.id)
        deleted = await session.execute(
            delete(Cart).where(
                Cart.status == CartStatus.ABANDONED,
                Cart.created_at < cutoff,
                ~has_items,
            )
        )
        await session.commit()
    return {
        "carts_abandoned": affected_rows(abandoned),
        "empty_carts_deleted": affected_rows(deleted),
    }


async def run_cleanup(now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(UTC)
    summary: dict[str, int] = {}
    summary.update(await purge_expired_credentials(moment))
    summary["idempotency_keys"] = await purge_idempotency_keys(moment)
    summary["outbox_messages"] = await purge_outbox(moment)
    summary.update(await abandon_stale_carts(moment))
    logger.info("cleanup_finished", **summary)
    return summary
