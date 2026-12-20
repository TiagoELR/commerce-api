"""Retention jobs: prune stale credentials, carts, outbox and audit rows.

Run from a CronJob (`python -m app.cli cleanup`) or manually. Every statement is
idempotent, so overlapping runs are harmless. Large tables are deleted in
batches to keep transaction size and lock time bounded.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import SessionFactory
from app.models.api_key import ApiKey
from app.models.audit import AuditLog
from app.models.cart import Cart, CartItem
from app.models.enums import CartStatus
from app.models.idempotency import IdempotencyKey
from app.models.order import PaymentEvent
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


async def _delete_in_batches(
    session: AsyncSession,
    model: Any,
    *conditions: Any,
    batch_size: int,
) -> int:
    """Delete rows matching conditions in bounded batches, committing each one."""
    total = 0
    while True:
        ids = select(model.id).where(*conditions).order_by(model.id).limit(batch_size)
        result = await session.execute(delete(model).where(model.id.in_(ids)))
        await session.commit()
        deleted = affected_rows(result)
        total += deleted
        if deleted < batch_size:
            return total


async def purge_expired_credentials(now: datetime) -> dict[str, int]:
    """Delete expired e-mail/reset tokens and long-dead refresh tokens."""
    token_cutoff = _days_ago(TOKEN_RETENTION_DAYS, now)
    batch_size = get_settings().cleanup_batch_size
    async with SessionFactory() as session:
        verification_count = await _delete_in_batches(
            session,
            EmailVerificationToken,
            EmailVerificationToken.expires_at < token_cutoff,
            batch_size=batch_size,
        )
        reset_count = await _delete_in_batches(
            session,
            PasswordResetToken,
            PasswordResetToken.expires_at < token_cutoff,
            batch_size=batch_size,
        )
        refresh_count = await _delete_in_batches(
            session,
            RefreshToken,
            RefreshToken.expires_at < token_cutoff,
            batch_size=batch_size,
        )
    return {
        "email_verification_tokens": verification_count,
        "password_reset_tokens": reset_count,
        "refresh_tokens": refresh_count,
    }


async def purge_payment_events(now: datetime) -> int:
    cutoff = _days_ago(get_settings().cleanup_payment_events_days, now)
    async with SessionFactory() as session:
        return await _delete_in_batches(
            session,
            PaymentEvent,
            PaymentEvent.processed_at < cutoff,
            batch_size=get_settings().cleanup_batch_size,
        )


async def purge_audit_logs(now: datetime) -> int:
    cutoff = _days_ago(get_settings().cleanup_audit_logs_days, now)
    async with SessionFactory() as session:
        return await _delete_in_batches(
            session,
            AuditLog,
            AuditLog.created_at < cutoff,
            batch_size=get_settings().cleanup_batch_size,
        )


async def purge_api_keys(now: datetime) -> int:
    cutoff = _days_ago(get_settings().cleanup_api_keys_days, now)
    async with SessionFactory() as session:
        return await _delete_in_batches(
            session,
            ApiKey,
            or_(ApiKey.expires_at < cutoff, ApiKey.revoked_at < cutoff),
            batch_size=get_settings().cleanup_batch_size,
        )


async def purge_idempotency_keys(now: datetime) -> int:
    cutoff = _days_ago(get_settings().cleanup_idempotency_days, now)
    async with SessionFactory() as session:
        return await _delete_in_batches(
            session,
            IdempotencyKey,
            IdempotencyKey.created_at < cutoff,
            batch_size=get_settings().cleanup_batch_size,
        )


async def purge_outbox(now: datetime) -> int:
    """Delete delivered/dead messages; pending rows are never touched."""
    cutoff = _days_ago(get_settings().cleanup_outbox_days, now)
    async with SessionFactory() as session:
        return await _delete_in_batches(
            session,
            OutboxMessage,
            OutboxMessage.status.in_((SENT, FAILED)),
            OutboxMessage.created_at < cutoff,
            batch_size=get_settings().cleanup_batch_size,
        )


async def abandon_stale_carts(now: datetime) -> dict[str, int]:
    """Mark inactive carts as abandoned and drop empty ones past retention."""
    cutoff = _days_ago(get_settings().cleanup_cart_days, now)
    async with SessionFactory() as session:
        abandoned = await session.execute(
            update(Cart)
            .where(Cart.status == CartStatus.ACTIVE, Cart.updated_at < cutoff)
            .values(status=CartStatus.ABANDONED)
        )
        await session.commit()
        has_items = exists().where(CartItem.cart_id == Cart.id)
        deleted = await _delete_in_batches(
            session,
            Cart,
            Cart.status == CartStatus.ABANDONED,
            Cart.created_at < cutoff,
            ~has_items,
            batch_size=get_settings().cleanup_batch_size,
        )
    return {
        "carts_abandoned": affected_rows(abandoned),
        "empty_carts_deleted": deleted,
    }


async def run_cleanup(now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(UTC)
    summary: dict[str, int] = {}
    summary.update(await purge_expired_credentials(moment))
    summary["payment_events"] = await purge_payment_events(moment)
    summary["audit_logs"] = await purge_audit_logs(moment)
    summary["api_keys"] = await purge_api_keys(moment)
    summary["idempotency_keys"] = await purge_idempotency_keys(moment)
    summary["outbox_messages"] = await purge_outbox(moment)
    summary.update(await abandon_stale_carts(moment))
    logger.info("cleanup_finished", **summary)
    return summary
