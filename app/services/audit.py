"""Audit trail use cases."""

from __future__ import annotations

import uuid
from typing import Any

from app.db.uow import UnitOfWork
from app.models.audit import AuditLog


def record(
    uow: UnitOfWork,
    *,
    actor_id: uuid.UUID | None,
    action: str,
    resource_type: str,
    resource_id: str | uuid.UUID | None = None,
    ip_address: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        ip_address=ip_address,
        details=details or {},
    )
    uow.audit.add(entry)
    return entry
