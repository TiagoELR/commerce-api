"""API key issuance, authentication, rotation and revocation."""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta

from app.core.config import get_settings
from app.core.errors import AppError, ConflictError, NotFoundError, UnauthorizedError
from app.core.security import hash_token
from app.db.uow import UnitOfWork
from app.models.api_key import ApiKey
from app.models.user import User
from app.schemas.api_key import ApiKeyCreate
from app.services import audit as audit_service

KEY_PREFIX_ROOT = "cmk"
_MAX_KEY_LENGTH = 200


def _generate_key() -> tuple[str, str, str]:
    """Return (raw key, public prefix, SHA-256 hash). The raw key is shown once."""
    environment = "live" if get_settings().environment == "production" else "test"
    prefix = f"{KEY_PREFIX_ROOT}_{environment}_{secrets.token_hex(5)}"
    raw = f"{prefix}_{secrets.token_urlsafe(32)}"
    return raw, prefix, hash_token(raw)


def _resolve_expiry(expires_at: datetime | None) -> datetime:
    settings = get_settings()
    now = datetime.now(UTC)
    if expires_at is None:
        return now + timedelta(days=settings.api_key_default_ttl_days)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= now:
        raise AppError(
            "INVALID_API_KEY_EXPIRY", "expires_at must be in the future", status_code=400
        )
    max_expiry = now + timedelta(days=settings.api_key_max_ttl_days)
    if expires_at > max_expiry:
        raise AppError(
            "INVALID_API_KEY_EXPIRY",
            f"expires_at must be within {settings.api_key_max_ttl_days} days",
            status_code=400,
        )
    return expires_at


async def _owned_key(uow: UnitOfWork, user: User, key_id: uuid.UUID) -> ApiKey:
    record = await uow.api_keys.get_for_user(key_id, user.id)
    if record is None:
        raise NotFoundError("API_KEY_NOT_FOUND", "API key not found")
    return record


async def create_api_key(
    uow: UnitOfWork,
    user: User,
    data: ApiKeyCreate,
    *,
    ip_address: str | None = None,
) -> tuple[ApiKey, str]:
    raw, prefix, key_hash = _generate_key()
    scopes = [scope.value for scope in data.scopes]
    record = ApiKey(
        user_id=user.id,
        name=data.name,
        prefix=prefix,
        key_hash=key_hash,
        scopes=scopes,
        expires_at=_resolve_expiry(data.expires_at),
    )
    uow.api_keys.add(record)
    await uow.flush()
    audit_service.record(
        uow,
        actor_id=user.id,
        action="api_key.created",
        resource_type="api_key",
        resource_id=record.id,
        ip_address=ip_address,
        details={
            "name": record.name,
            "prefix": record.prefix,
            "scopes": scopes,
            "expires_at": record.expires_at.isoformat(),
        },
    )
    await uow.commit()
    return record, raw


async def list_api_keys(uow: UnitOfWork, user: User) -> list[ApiKey]:
    return await uow.api_keys.list_for_user(user.id)


async def revoke_api_key(
    uow: UnitOfWork,
    user: User,
    key_id: uuid.UUID,
    *,
    ip_address: str | None = None,
) -> ApiKey:
    record = await _owned_key(uow, user, key_id)
    if record.revoked_at is not None:
        raise ConflictError("API_KEY_ALREADY_REVOKED", "API key is already revoked")
    record.revoked_at = datetime.now(UTC)
    record.revoked_reason = "revoked"
    audit_service.record(
        uow,
        actor_id=user.id,
        action="api_key.revoked",
        resource_type="api_key",
        resource_id=record.id,
        ip_address=ip_address,
        details={"name": record.name, "prefix": record.prefix},
    )
    await uow.commit()
    return record


async def rotate_api_key(
    uow: UnitOfWork,
    user: User,
    key_id: uuid.UUID,
    *,
    expires_at: datetime | None = None,
    ip_address: str | None = None,
) -> tuple[ApiKey, str]:
    """Revoke the old key and issue a replacement with the same name/scopes."""
    previous = await _owned_key(uow, user, key_id)
    if previous.revoked_at is not None:
        raise ConflictError("API_KEY_ALREADY_REVOKED", "API key is already revoked")

    raw, prefix, key_hash = _generate_key()
    now = datetime.now(UTC)
    previous.revoked_at = now
    previous.revoked_reason = "rotated"
    replacement = ApiKey(
        user_id=user.id,
        name=previous.name,
        prefix=prefix,
        key_hash=key_hash,
        scopes=list(previous.scopes),
        expires_at=_resolve_expiry(expires_at),
    )
    uow.api_keys.add(replacement)
    await uow.flush()
    audit_service.record(
        uow,
        actor_id=user.id,
        action="api_key.rotated",
        resource_type="api_key",
        resource_id=replacement.id,
        ip_address=ip_address,
        details={
            "name": replacement.name,
            "prefix": replacement.prefix,
            "previous_id": str(previous.id),
            "previous_prefix": previous.prefix,
            "scopes": list(replacement.scopes),
            "expires_at": replacement.expires_at.isoformat(),
        },
    )
    await uow.commit()
    return replacement, raw


async def authenticate_api_key(uow: UnitOfWork, raw_key: str) -> tuple[User, ApiKey]:
    if not raw_key or len(raw_key) > _MAX_KEY_LENGTH or not raw_key.startswith("cmk_"):
        raise UnauthorizedError("INVALID_API_KEY", "API key is invalid")
    record = await uow.api_keys.get_by_hash(hash_token(raw_key))
    if record is None:
        raise UnauthorizedError("INVALID_API_KEY", "API key is invalid")
    if record.revoked_at is not None:
        raise UnauthorizedError("API_KEY_REVOKED", "API key has been revoked")
    if record.expires_at <= datetime.now(UTC):
        raise UnauthorizedError("API_KEY_EXPIRED", "API key has expired")
    user = await uow.users.get(record.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("INVALID_API_KEY", "API key is invalid")
    now = datetime.now(UTC)
    # Throttle last_used_at writes to at most once per minute per key.
    if record.last_used_at is None or (now - record.last_used_at).total_seconds() >= 60:
        record.last_used_at = now
        await uow.commit()
    return user, record
