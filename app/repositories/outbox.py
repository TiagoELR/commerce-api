"""Outbox persistence: claim pending messages and record outcomes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update

from app.models.outbox import OutboxMessage
from app.repositories.base import BaseRepository, affected_rows

PENDING = "pending"
PROCESSING = "processing"
SENT = "sent"
FAILED = "failed"


class OutboxRepository(BaseRepository[OutboxMessage]):
    model = OutboxMessage

    async def enqueue(
        self,
        *,
        topic: str,
        payload: dict[str, object],
        max_attempts: int = 5,
    ) -> OutboxMessage:
        message = OutboxMessage(
            topic=topic,
            payload=payload,
            status=PENDING,
            max_attempts=max_attempts,
        )
        self.add(message)
        return message

    async def claim_batch(
        self, *, limit: int, visibility_timeout_seconds: int
    ) -> list[OutboxMessage]:
        """Claim due messages with SKIP LOCKED so multiple workers can run."""
        now = datetime.now(UTC)
        stmt = (
            select(OutboxMessage)
            .where(
                OutboxMessage.status == PENDING,
                OutboxMessage.available_at <= now,
            )
            .order_by(OutboxMessage.available_at, OutboxMessage.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        messages = list((await self.session.scalars(stmt)).all())
        for message in messages:
            message.status = PROCESSING
            message.attempts += 1
            message.available_at = now + timedelta(seconds=visibility_timeout_seconds)
        await self.session.commit()
        return messages

    async def requeue_stale(self, *, visibility_timeout_seconds: int) -> int:
        """Return messages abandoned by a crashed worker to the pending queue."""
        cutoff = datetime.now(UTC) - timedelta(seconds=visibility_timeout_seconds)
        result = await self.session.execute(
            update(OutboxMessage)
            .where(
                OutboxMessage.status == PROCESSING,
                OutboxMessage.available_at <= cutoff,
            )
            .values(status=PENDING, available_at=datetime.now(UTC))
        )
        await self.session.commit()
        return affected_rows(result)

    async def mark_sent(self, message: OutboxMessage) -> None:
        message.status = SENT
        message.processed_at = datetime.now(UTC)
        message.last_error = None
        await self.session.commit()

    async def mark_failed(
        self, message: OutboxMessage, error: str, *, retry_delay_seconds: int
    ) -> None:
        message.last_error = error[:1000]
        if message.attempts >= message.max_attempts:
            message.status = FAILED
            message.processed_at = datetime.now(UTC)
        else:
            message.status = PENDING
            message.available_at = datetime.now(UTC) + timedelta(seconds=retry_delay_seconds)
        await self.session.commit()

    async def status_counts(self) -> dict[str, int]:
        """Return the number of messages per status for backlog metrics."""
        stmt = select(OutboxMessage.status, func.count()).group_by(OutboxMessage.status)
        rows = (await self.session.execute(stmt)).all()
        return {str(status): int(count) for status, count in rows}

    async def list_failed(self, *, limit: int, offset: int) -> tuple[list[OutboxMessage], int]:
        stmt = select(OutboxMessage).where(OutboxMessage.status == FAILED)
        rows = list(
            (
                await self.session.scalars(
                    stmt.order_by(OutboxMessage.created_at.desc()).limit(limit).offset(offset)
                )
            ).all()
        )
        count_stmt = (
            select(func.count()).select_from(OutboxMessage).where(OutboxMessage.status == FAILED)
        )
        total = int(await self.session.scalar(count_stmt) or 0)
        return rows, total

    async def requeue(self, message: OutboxMessage) -> OutboxMessage:
        message.status = PENDING
        message.attempts = 0
        message.available_at = datetime.now(UTC)
        message.processed_at = None
        message.last_error = None
        await self.session.commit()
        return message
