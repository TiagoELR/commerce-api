"""Generic repository with the primitives shared by all aggregates."""

from __future__ import annotations

import uuid
from typing import Any, Generic, TypeVar, cast

from sqlalchemy import Result
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base

ModelT = TypeVar("ModelT", bound=Base)


def affected_rows(result: Result[Any]) -> int:
    """Row count for DELETE/UPDATE; the object is a CursorResult at runtime."""
    return int(cast(CursorResult[Any], result).rowcount or 0)


class BaseRepository(Generic[ModelT]):
    model: type[ModelT]

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, entity_id: uuid.UUID) -> ModelT | None:
        return await self.session.get(self.model, entity_id)

    def add(self, entity: ModelT) -> ModelT:
        self.session.add(entity)
        return entity

    async def delete(self, entity: ModelT) -> None:
        await self.session.delete(entity)

    async def flush(self) -> None:
        await self.session.flush()
