"""Refund persistence."""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import func, select

from app.models.enums import RefundStatus
from app.models.refund import Refund
from app.repositories.base import BaseRepository


class RefundRepository(BaseRepository[Refund]):
    model = Refund

    async def list_for_order(self, order_id: uuid.UUID) -> list[Refund]:
        rows = await self.session.scalars(
            select(Refund).where(Refund.order_id == order_id).order_by(Refund.created_at, Refund.id)
        )
        return list(rows.all())

    async def get_for_update(self, refund_id: uuid.UUID) -> Refund | None:
        return await self.session.scalar(
            select(Refund).where(Refund.id == refund_id).with_for_update()
        )

    async def get_by_provider_reference(self, provider: str, reference: str) -> Refund | None:
        return await self.session.scalar(
            select(Refund).where(
                Refund.provider == provider,
                Refund.reference == reference,
            )
        )

    async def get_by_order_idempotency(
        self, order_id: uuid.UUID, idempotency_key: str
    ) -> Refund | None:
        return await self.session.scalar(
            select(Refund).where(
                Refund.order_id == order_id,
                Refund.idempotency_key == idempotency_key,
            )
        )

    async def sum_pending_for_order(self, order_id: uuid.UUID) -> Decimal:
        value = await self.session.scalar(
            select(func.coalesce(func.sum(Refund.amount), 0)).where(
                Refund.order_id == order_id,
                Refund.status == RefundStatus.PENDING,
            )
        )
        return Decimal(str(value or 0)).quantize(Decimal("0.01"))

    async def find_pending_for_amount(self, order_id: uuid.UUID, amount: Decimal) -> Refund | None:
        return await self.session.scalar(
            select(Refund)
            .where(
                Refund.order_id == order_id,
                Refund.status == RefundStatus.PENDING,
                Refund.amount == amount,
            )
            .order_by(Refund.created_at, Refund.id)
            .limit(1)
        )
