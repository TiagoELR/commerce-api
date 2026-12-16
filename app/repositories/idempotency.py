"""Idempotency and stock movement persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import select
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


class StockMovementRepository(BaseRepository[StockMovement]):
    model = StockMovement
