"""Refund persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.models.refund import Refund
from app.repositories.base import BaseRepository


class RefundRepository(BaseRepository[Refund]):
    model = Refund

    async def list_for_order(self, order_id: uuid.UUID) -> list[Refund]:
        rows = await self.session.scalars(
            select(Refund).where(Refund.order_id == order_id).order_by(Refund.created_at, Refund.id)
        )
        return list(rows.all())

    async def get_by_provider_reference(self, provider: str, reference: str) -> Refund | None:
        return await self.session.scalar(
            select(Refund).where(
                Refund.provider == provider,
                Refund.reference == reference,
            )
        )
