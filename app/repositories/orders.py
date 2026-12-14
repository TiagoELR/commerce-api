"""Order and payment event persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from app.models.order import Order, PaymentEvent
from app.repositories.base import BaseRepository


class OrderRepository(BaseRepository[Order]):
    model = Order

    async def get_for_user(self, order_id: uuid.UUID, user_id: uuid.UUID) -> Order | None:
        return await self.session.scalar(
            select(Order).where(Order.id == order_id, Order.user_id == user_id)
        )

    async def list_for_user(
        self, user_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[list[Order], int]:
        base = select(Order).where(Order.user_id == user_id)
        total = await self.session.scalar(select(func.count()).select_from(base.subquery()))
        rows = await self.session.scalars(
            base.order_by(Order.created_at.desc()).limit(limit).offset(offset)
        )
        return list(rows), int(total or 0)

    async def list_all(
        self, *, limit: int, offset: int, status: str | None = None
    ) -> tuple[list[Order], int]:
        base = select(Order)
        if status:
            base = base.where(Order.status == status)
        total = await self.session.scalar(select(func.count()).select_from(base.subquery()))
        rows = await self.session.scalars(
            base.order_by(Order.created_at.desc()).limit(limit).offset(offset)
        )
        return list(rows), int(total or 0)

    async def get_by_payment_reference(self, reference: str) -> Order | None:
        return await self.session.scalar(select(Order).where(Order.payment_reference == reference))


class PaymentEventRepository(BaseRepository[PaymentEvent]):
    model = PaymentEvent

    async def exists(self, provider: str, event_id: str) -> bool:
        return (
            await self.session.scalar(
                select(PaymentEvent.id)
                .where(PaymentEvent.provider == provider, PaymentEvent.event_id == event_id)
                .limit(1)
            )
            is not None
        )
