"""FastAPI dependencies: UnitOfWork, current user, RBAC."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.observability import annotate_current_span
from app.core.redis import get_redis
from app.core.security import InvalidTokenError, decode_token
from app.db.session import get_session
from app.db.uow import UnitOfWork
from app.models.enums import UserRole
from app.models.user import User
from app.services.auth import ACCESS_DENYLIST_PREFIX

bearer_scheme = HTTPBearer(auto_error=False, scheme_name="BearerAuth")


async def get_uow(session: AsyncSession = Depends(get_session)) -> AsyncIterator[UnitOfWork]:
    uow = UnitOfWork(session)
    try:
        yield uow
    except Exception:
        await uow.rollback()
        raise
    else:
        # Safety net: services commit explicitly; no-op for read-only requests.
        await session.commit()


Uow = Annotated[UnitOfWork, Depends(get_uow)]


def _decode_bearer(credentials: HTTPAuthorizationCredentials | None) -> dict[str, Any]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise UnauthorizedError("NOT_AUTHENTICATED", "Missing bearer token")
    try:
        return decode_token(credentials.credentials, expected_type="access")
    except InvalidTokenError as exc:
        raise UnauthorizedError("INVALID_TOKEN", "Access token is invalid or expired") from exc


async def get_token_payload(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict[str, Any]:
    return _decode_bearer(credentials)


async def get_current_user(
    uow: Uow,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> User:
    payload = _decode_bearer(credentials)
    try:
        user_id = uuid.UUID(str(payload["sub"]))
        jti = str(payload["jti"])
    except (ValueError, KeyError) as exc:
        raise UnauthorizedError("INVALID_TOKEN", "Access token is invalid") from exc

    try:
        revoked = await get_redis().exists(f"{ACCESS_DENYLIST_PREFIX}{jti}")
    except (RedisError, RuntimeError):  # pragma: no cover - fail-open, short-lived tokens
        revoked = 0
    if revoked:
        raise UnauthorizedError("TOKEN_REVOKED", "Session has been revoked")

    user = await uow.users.get(user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("INVALID_TOKEN", "Access token is invalid")
    annotate_current_span(**{"enduser.id": str(user.id), "enduser.role": user.role.value})
    return user


def require_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    if user.role is not UserRole.ADMIN:
        raise ForbiddenError("ADMIN_REQUIRED", "Administrator role required")
    if get_settings().admin_mfa_required and not user.mfa_enabled:
        raise ForbiddenError(
            "MFA_REQUIRED",
            "Enable MFA on your account before using administrative endpoints",
        )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
CurrentAdmin = Annotated[User, Depends(require_admin)]
TokenPayload = Annotated[dict[str, Any], Depends(get_token_payload)]
