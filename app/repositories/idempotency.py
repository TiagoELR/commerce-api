"""Idempotency and stock movement persistence."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from app.models.idempotency import IdempotencyKey, StockMovement
from app.repositories.base import BaseRepository


class IdempotencyRepository(BaseRepository[IdempotencyKey]):
    model = IdempotencyKey

    async def get_by_key(self, user_id: uuid.UUID, key: str) -> IdempotencyKey | None:
        return await self.session.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.user_id == user_id, IdempotencyKey.key == key
            )
        )

    async def add_if_absent(self, *, user_id: uuid.UUID, key: str, request_hash: str) -> bool:
        """Atomically claim an idempotency key; False means another request owns it."""
        stmt = (
            insert(IdempotencyKey)
            .values(
                id=uuid.uuid4(),
                user_id=user_id,
                key=key,
                request_hash=request_hash,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "key"])
            .returning(IdempotencyKey.id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def delete_stale_claim(
        self,
        *,
        user_id: uuid.UUID,
        key: str,
        older_than: datetime,
    ) -> bool:
        """Remove an unfinished claim older than the timeout; False if not stale."""
        stmt = (
            delete(IdempotencyKey)
            .where(
                IdempotencyKey.user_id == user_id,
                IdempotencyKey.key == key,
                IdempotencyKey.response_body.is_(None),
                IdempotencyKey.created_at < older_than,
            )
            .returning(IdempotencyKey.id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None


class StockMovementRepository(BaseRepository[StockMovement]):
    model = StockMovement
