"""Address persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select, update

from app.models.user import Address
from app.repositories.base import BaseRepository


class AddressRepository(BaseRepository[Address]):
    model = Address

    async def list_for_user(self, user_id: uuid.UUID) -> list[Address]:
        rows = await self.session.scalars(
            select(Address)
            .where(Address.user_id == user_id)
            .order_by(Address.is_default.desc(), Address.created_at)
        )
        return list(rows)

    async def get_for_user(self, address_id: uuid.UUID, user_id: uuid.UUID) -> Address | None:
        return await self.session.scalar(
            select(Address).where(Address.id == address_id, Address.user_id == user_id)
        )

    async def clear_defaults(
        self, user_id: uuid.UUID, *, except_id: uuid.UUID | None = None
    ) -> None:
        stmt = update(Address).where(Address.user_id == user_id).values(is_default=False)
        if except_id is not None:
            stmt = stmt.where(Address.id != except_id)
        await self.session.execute(stmt)

    async def delete_for_user(self, user_id: uuid.UUID) -> None:
        await self.session.execute(delete(Address).where(Address.user_id == user_id))
