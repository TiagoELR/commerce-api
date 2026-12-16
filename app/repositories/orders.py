"""Order and payment event persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.models.order import Order, PaymentEvent
from app.repositories.base import BaseRepository


class OrderRepository(BaseRepository[Order]):
    model = Order

    async def get_for_update(self, order_id: uuid.UUID) -> Order | None:
        return await self.session.scalar(
            select(Order).where(Order.id == order_id).with_for_update()
        )

    async def get_for_user(
        self, order_id: uuid.UUID, user_id: uuid.UUID, *, lock: bool = False
    ) -> Order | None:
        stmt = select(Order).where(Order.id == order_id, Order.user_id == user_id)
        if lock:
            stmt = stmt.with_for_update()
        return await self.session.scalar(stmt)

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

    async def get_by_payment_reference(self, reference: str, *, lock: bool = False) -> Order | None:
        stmt = select(Order).where(Order.payment_reference == reference)
        if lock:
            stmt = stmt.with_for_update()
        return await self.session.scalar(stmt)


class PaymentEventRepository(BaseRepository[PaymentEvent]):
    model = PaymentEvent

    async def add_if_absent(self, *, provider: str, event_id: str, payload: dict) -> bool:
        """Atomically record an event; False means it was already delivered.

        Uses INSERT ... ON CONFLICT DO NOTHING so concurrent duplicate webhooks
        wait for the in-flight transaction and then observe the conflict instead
        of raising an integrity error (and turning into a 500).
        """
        stmt = (
            insert(PaymentEvent)
            .values(
                id=uuid.uuid4(),
                provider=provider,
                event_id=event_id,
                payload=payload,
            )
            .on_conflict_do_nothing(index_elements=["provider", "event_id"])
            .returning(PaymentEvent.id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None
