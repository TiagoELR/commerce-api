"""Cart persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select

from app.models.cart import Cart
from app.models.enums import CartStatus
from app.repositories.base import BaseRepository


class CartRepository(BaseRepository[Cart]):
    model = Cart

    async def get_active_for_user(self, user_id: uuid.UUID, *, lock: bool = False) -> Cart | None:
        stmt = select(Cart).where(Cart.user_id == user_id, Cart.status == CartStatus.ACTIVE)
        if lock:
            stmt = stmt.with_for_update()
        return await self.session.scalar(stmt)

    async def delete_for_user(self, user_id: uuid.UUID) -> None:
        await self.session.execute(delete(Cart).where(Cart.user_id == user_id))
