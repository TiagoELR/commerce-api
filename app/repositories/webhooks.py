"""Webhook endpoint persistence."""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select

from app.models.webhook import WebhookEndpoint
from app.repositories.base import BaseRepository


class WebhookEndpointRepository(BaseRepository[WebhookEndpoint]):
    model = WebhookEndpoint

    async def get_for_user(
        self, endpoint_id: uuid.UUID, user_id: uuid.UUID
    ) -> WebhookEndpoint | None:
        return await self.session.scalar(
            select(WebhookEndpoint).where(
                WebhookEndpoint.id == endpoint_id,
                WebhookEndpoint.user_id == user_id,
            )
        )

    async def list_for_user(self, user_id: uuid.UUID) -> list[WebhookEndpoint]:
        rows = await self.session.scalars(
            select(WebhookEndpoint)
            .where(WebhookEndpoint.user_id == user_id)
            .order_by(WebhookEndpoint.created_at.desc(), WebhookEndpoint.id)
        )
        return list(rows.all())

    async def list_active_for_event(self, user_id: uuid.UUID, event: str) -> list[WebhookEndpoint]:
        rows = await self.session.scalars(
            select(WebhookEndpoint)
            .where(
                WebhookEndpoint.user_id == user_id,
                WebhookEndpoint.active.is_(True),
                WebhookEndpoint.events.contains([event]),
            )
            .order_by(WebhookEndpoint.created_at, WebhookEndpoint.id)
        )
        return list(rows.all())

    async def delete_all_for_user(self, user_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(WebhookEndpoint).where(WebhookEndpoint.user_id == user_id)
        )
