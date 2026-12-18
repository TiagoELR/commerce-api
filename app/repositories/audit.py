"""Audit trail persistence."""

from __future__ import annotations

from sqlalchemy import func, select

from app.models.audit import AuditLog
from app.repositories.base import BaseRepository


class AuditLogRepository(BaseRepository[AuditLog]):
    model = AuditLog

    async def list_paginated(
        self,
        *,
        limit: int,
        offset: int,
        action: str | None = None,
        resource_type: str | None = None,
    ) -> tuple[list[AuditLog], int]:
        stmt = select(AuditLog)
        count_stmt = select(func.count()).select_from(AuditLog)
        if action:
            stmt = stmt.where(AuditLog.action == action)
            count_stmt = count_stmt.where(AuditLog.action == action)
        if resource_type:
            stmt = stmt.where(AuditLog.resource_type == resource_type)
            count_stmt = count_stmt.where(AuditLog.resource_type == resource_type)
        rows = list(
            (
                await self.session.scalars(
                    stmt.order_by(AuditLog.created_at.desc()).limit(limit).offset(offset)
                )
            ).all()
        )
        total = int(await self.session.scalar(count_stmt) or 0)
        return rows, total
