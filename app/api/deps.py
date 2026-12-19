"""FastAPI dependencies: UnitOfWork, current user, API keys and RBAC."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.observability import annotate_current_span
from app.core.redis import get_redis
from app.core.security import InvalidTokenError, decode_token
from app.db.session import get_session
from app.db.uow import UnitOfWork
from app.models.api_key import ApiKey
from app.models.enums import ApiScope, UserRole
from app.models.user import User
from app.services import api_keys as api_key_service
from app.services.auth import ACCESS_DENYLIST_PREFIX

bearer_scheme = HTTPBearer(auto_error=False, scheme_name="BearerAuth")
api_key_scheme = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    scheme_name="ApiKeyAuth",
    description="B2B API key. Only accepted on scoped cart/address/order/payment endpoints.",
)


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


async def _resolve_bearer_user(
    uow: UnitOfWork, credentials: HTTPAuthorizationCredentials | None
) -> User:
    payload = _decode_bearer(credentials)
    try:
        user_id = uuid.UUID(str(payload["sub"]))
        jti = str(payload["jti"])
        session_version = int(payload["sv"])
    except (ValueError, KeyError, TypeError) as exc:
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
    if session_version != user.session_version:
        raise UnauthorizedError("TOKEN_REVOKED", "Session has been revoked")
    annotate_current_span(**{"enduser.id": str(user.id), "enduser.role": user.role.value})
    return user


@dataclass(frozen=True)
class AuthContext:
    """Resolved authenticated principal (bearer JWT or scoped API key)."""

    user: User
    api_key: ApiKey | None = None


async def get_token_payload(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict[str, Any]:
    return _decode_bearer(credentials)


async def get_current_user(
    uow: Uow,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> User:
    return await _resolve_bearer_user(uow, credentials)


async def get_auth_context(
    uow: Uow,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    api_key_header: str | None = Depends(api_key_scheme),
) -> AuthContext:
    # Bearer takes precedence when both headers are sent.
    if credentials is not None:
        return AuthContext(user=await _resolve_bearer_user(uow, credentials))
    if api_key_header is not None:
        user, record = await api_key_service.authenticate_api_key(uow, api_key_header)
        annotate_current_span(
            **{
                "enduser.id": str(user.id),
                "enduser.role": user.role.value,
                "api_key.id": str(record.id),
                "api_key.prefix": record.prefix,
                "auth.method": "api_key",
            }
        )
        return AuthContext(user=user, api_key=record)
    raise UnauthorizedError("NOT_AUTHENTICATED", "Missing bearer token or API key")


def require_scope(scope: ApiScope) -> Callable[..., Awaitable[User]]:
    """Allow JWT sessions or API keys carrying ``scope``; return the owning user."""

    async def _require_scoped_user(
        context: Annotated[AuthContext, Depends(get_auth_context)],
    ) -> User:
        if context.api_key is not None and scope.value not in context.api_key.scopes:
            raise ForbiddenError(
                "INSUFFICIENT_SCOPE",
                f"API key lacks the required scope '{scope.value}'",
            )
        return context.user

    return _require_scoped_user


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
