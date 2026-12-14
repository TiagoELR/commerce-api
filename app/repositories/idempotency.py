"""Idempotency and stock movement persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import select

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


class StockMovementRepository(BaseRepository[StockMovement]):
    model = StockMovement
