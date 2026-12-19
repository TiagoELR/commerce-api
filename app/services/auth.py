"""Authentication use cases: registration, login, rotation, recovery."""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from redis.exceptions import RedisError
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.errors import AppError, ConflictError, ForbiddenError, UnauthorizedError
from app.core.mfa import generate_totp_secret, provisioning_uri, verify_totp_step
from app.core.rate_limit import (
    check_login_lockout,
    clear_login_failures,
    record_login_failure,
)
from app.core.redis import get_redis
from app.core.security import (
    create_access_token,
    generate_opaque_token,
    hash_password,
    hash_token,
    password_needs_rehash,
    verify_password,
)
from app.db.uow import UnitOfWork
from app.models.enums import UserRole
from app.models.user import (
    EmailVerificationToken,
    PasswordResetToken,
    RefreshToken,
    User,
)
from app.schemas.auth import RegisterRequest, TokenPair
from app.services import audit as audit_service
from app.services import outbox as outbox_service
from app.services.email import send_password_reset_email, send_verification_email

logger = structlog.get_logger(__name__)

ACCESS_DENYLIST_PREFIX = "denylist:jti:"


def normalize_email(email: str) -> str:
    return email.strip().lower()


async def _issue_tokens(
    uow: UnitOfWork,
    user: User,
    *,
    family_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    settings = get_settings()
    raw_refresh, refresh_hash = generate_opaque_token()
    record = RefreshToken(
        user_id=user.id,
        token_hash=refresh_hash,
        family_id=family_id or uuid.uuid4(),
        expires_at=datetime.now(UTC) + timedelta(days=settings.refresh_token_ttl_days),
        ip_address=ip_address,
        user_agent=(user_agent or "")[:300] or None,
    )
    uow.refresh_tokens.add(record)
    access_token, _jti, _expires = create_access_token(
        subject=str(user.id),
        role=user.role.value,
        session_version=user.session_version,
    )
    return TokenPair(
        access_token=access_token,
        refresh_token=raw_refresh,
        expires_in=settings.access_token_ttl_minutes * 60,
    )


async def register_user(
    uow: UnitOfWork,
    data: RegisterRequest,
    *,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> User:
    email = normalize_email(data.email)
    if await uow.users.email_exists(email):
        raise ConflictError("EMAIL_ALREADY_REGISTERED", "E-mail is already registered")

    user = User(
        email=email,
        hashed_password=hash_password(data.password),
        full_name=data.full_name.strip(),
        role=UserRole.CUSTOMER,
        is_email_verified=False,
    )
    uow.users.add(user)
    await uow.flush()

    raw_token, token_hash = generate_opaque_token()
    uow.email_tokens.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(hours=get_settings().email_token_ttl_hours),
        )
    )
    use_outbox = get_settings().email_delivery == "outbox"
    if use_outbox:
        await outbox_service.enqueue_verification(uow, to=user.email, token=raw_token)
    await uow.commit()

    if not use_outbox:
        try:
            await send_verification_email(user.email, raw_token)
        except Exception:  # pragma: no cover - SMTP outages must not break signup
            logger.exception("verification_email_failed", user_id=str(user.id))
    return user


async def _verify_and_consume_totp(uow: UnitOfWork, user: User, code: str | None) -> bool:
    step = verify_totp_step(user.mfa_secret, code)
    if step is None:
        return False
    return await uow.users.consume_totp_step(user.id, step)


async def authenticate(
    uow: UnitOfWork,
    email: str,
    password: str,
    *,
    otp: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    normalized = normalize_email(email)
    await check_login_lockout(normalized)
    user = await uow.users.get_by_email(normalized)
    password_ok = verify_password(password, user.hashed_password if user else None)
    if user is None or not password_ok:
        await record_login_failure(normalized)
        raise UnauthorizedError("INVALID_CREDENTIALS", "Invalid e-mail or password")
    if not user.is_active:
        raise ForbiddenError("ACCOUNT_DISABLED", "Account is disabled")
    if not user.is_email_verified:
        raise ForbiddenError("EMAIL_NOT_VERIFIED", "Verify your e-mail before signing in")
    if user.mfa_enabled and not await _verify_and_consume_totp(uow, user, otp):
        await record_login_failure(normalized)
        raise UnauthorizedError("INVALID_MFA_CODE", "Invalid or missing MFA code")

    if password_needs_rehash(user.hashed_password):
        user.hashed_password = hash_password(password)
    user.last_login_at = datetime.now(UTC)
    tokens = await _issue_tokens(uow, user, ip_address=ip_address, user_agent=user_agent)
    await clear_login_failures(normalized)
    await uow.commit()
    return tokens


async def setup_mfa(
    uow: UnitOfWork, user: User, password: str, *, code: str | None = None
) -> tuple[str, str]:
    """Rotate/generate the TOTP secret; re-enrollment requires password + current code."""
    if not verify_password(password, user.hashed_password):
        raise UnauthorizedError("INVALID_CREDENTIALS", "Invalid password")
    if user.mfa_enabled:
        if not code or not await _verify_and_consume_totp(uow, user, code):
            raise AppError("INVALID_MFA_CODE", "Invalid MFA code", status_code=400)
    secret = generate_totp_secret()
    user.mfa_secret = secret
    user.mfa_enabled = False
    user.mfa_last_used_step = None
    # The SQL update above may have advanced the step in the database while the
    # in-memory value stayed stale; force the reset to persist with the new secret.
    flag_modified(user, "mfa_last_used_step")
    await uow.commit()
    return secret, provisioning_uri(secret, user.email, issuer=get_settings().app_name)


async def enable_mfa(uow: UnitOfWork, user: User, code: str) -> None:
    if not user.mfa_secret:
        raise ConflictError("MFA_NOT_CONFIGURED", "Start MFA setup before enabling it")
    if not await _verify_and_consume_totp(uow, user, code):
        raise AppError("INVALID_MFA_CODE", "Invalid MFA code", status_code=400)
    user.mfa_enabled = True
    await uow.commit()


async def disable_mfa(uow: UnitOfWork, user: User, password: str, code: str) -> None:
    if not user.mfa_enabled:
        raise ConflictError("MFA_NOT_ENABLED", "MFA is not enabled for this account")
    if not verify_password(password, user.hashed_password):
        raise UnauthorizedError("INVALID_CREDENTIALS", "Invalid password")
    if not await _verify_and_consume_totp(uow, user, code):
        raise AppError("INVALID_MFA_CODE", "Invalid MFA code", status_code=400)
    user.mfa_enabled = False
    user.mfa_secret = None
    user.mfa_last_used_step = None
    flag_modified(user, "mfa_last_used_step")
    await uow.commit()


async def delete_account(
    uow: UnitOfWork,
    user: User,
    password: str,
    *,
    ip_address: str | None = None,
) -> None:
    """Anonymize the account while keeping orders for fiscal/audit obligations."""
    if not verify_password(password, user.hashed_password):
        raise UnauthorizedError("INVALID_CREDENTIALS", "Invalid password")
    user.email = f"deleted+{user.id}@deleted.invalid"
    user.full_name = "Deleted account"
    user.hashed_password = hash_password(secrets.token_urlsafe(32))
    user.is_active = False
    user.is_email_verified = False
    user.mfa_enabled = False
    user.mfa_secret = None
    user.session_version += 1
    await uow.addresses.delete_for_user(user.id)
    await uow.carts.delete_for_user(user.id)
    await uow.refresh_tokens.revoke_all_for_user(user.id, "account_deleted")
    await uow.api_keys.revoke_all_for_user(user.id, "account_deleted")
    await uow.webhook_endpoints.delete_all_for_user(user.id)
    await uow.email_tokens.delete_all_for_user(user.id)
    await uow.password_reset_tokens.delete_all_for_user(user.id)
    audit_service.record(
        uow,
        actor_id=user.id,
        action="account.deleted",
        resource_type="user",
        resource_id=user.id,
        ip_address=ip_address,
    )
    await uow.commit()


async def rotate_refresh_token(
    uow: UnitOfWork,
    raw_refresh_token: str,
    *,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    record = await uow.refresh_tokens.get_by_hash(hash_token(raw_refresh_token), lock=True)
    if record is None:
        raise UnauthorizedError("INVALID_REFRESH_TOKEN", "Refresh token is invalid")

    now = datetime.now(UTC)
    if record.revoked_at is not None:
        await uow.refresh_tokens.revoke_family(record.family_id, "reuse_detected")
        await uow.commit()
        logger.warning(
            "refresh_token_reuse_detected",
            user_id=str(record.user_id),
            family_id=str(record.family_id),
        )
        raise UnauthorizedError("REFRESH_TOKEN_REUSED", "Token reuse detected; session revoked")
    if record.expires_at <= now:
        raise UnauthorizedError("REFRESH_TOKEN_EXPIRED", "Refresh token expired")

    user = await uow.users.get(record.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("INVALID_REFRESH_TOKEN", "Refresh token is invalid")

    record.revoked_at = now
    record.revoked_reason = "rotated"
    tokens = await _issue_tokens(
        uow,
        user,
        family_id=record.family_id,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await uow.commit()
    return tokens


async def revoke_session(
    uow: UnitOfWork,
    raw_refresh_token: str,
    *,
    user_id: uuid.UUID | None = None,
    access_jti: str | None = None,
    access_expires_at: datetime | None = None,
) -> None:
    record = await uow.refresh_tokens.get_by_hash(hash_token(raw_refresh_token))
    if record is not None and (user_id is None or record.user_id == user_id):
        await uow.refresh_tokens.revoke_family(record.family_id, "logout")
    await uow.commit()
    if access_jti and access_expires_at:
        ttl = int((access_expires_at - datetime.now(UTC)).total_seconds())
        if ttl > 0:
            try:
                await get_redis().set(f"{ACCESS_DENYLIST_PREFIX}{access_jti}", "1", ex=ttl)
            except (RedisError, RuntimeError):  # pragma: no cover
                logger.warning("access_denylist_unavailable")


async def verify_email(uow: UnitOfWork, raw_token: str) -> None:
    record = await uow.email_tokens.get_by_hash(hash_token(raw_token), lock=True)
    now = datetime.now(UTC)
    if record is None or record.used_at is not None or record.expires_at <= now:
        raise AppError(
            "INVALID_VERIFICATION_TOKEN",
            "Verification token is invalid or expired",
            status_code=400,
        )
    user = await uow.users.get(record.user_id)
    if user is None:
        raise AppError(
            "INVALID_VERIFICATION_TOKEN",
            "Verification token is invalid or expired",
            status_code=400,
        )
    user.is_email_verified = True
    await uow.email_tokens.invalidate_pending(user.id)
    record.used_at = now
    await uow.commit()


async def resend_verification(uow: UnitOfWork, email: str) -> None:
    """Issue a fresh verification token without leaking whether the account exists."""
    user = await uow.users.get_by_email(normalize_email(email))
    if user is None or not user.is_active or user.is_email_verified:
        return
    await uow.email_tokens.invalidate_pending(user.id)
    raw_token, token_hash = generate_opaque_token()
    uow.email_tokens.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(hours=get_settings().email_token_ttl_hours),
        )
    )
    use_outbox = get_settings().email_delivery == "outbox"
    if use_outbox:
        await outbox_service.enqueue_verification(uow, to=user.email, token=raw_token)
    await uow.commit()
    if not use_outbox:
        try:
            await send_verification_email(user.email, raw_token)
        except Exception:  # pragma: no cover - SMTP outage must not break the request
            logger.exception("verification_email_resend_failed", user_id=str(user.id))


async def request_password_reset(uow: UnitOfWork, email: str) -> None:
    user = await uow.users.get_by_email(normalize_email(email))
    if user is None or not user.is_active:
        return  # never leak account existence
    await uow.password_reset_tokens.invalidate_pending(user.id)
    raw_token, token_hash = generate_opaque_token()
    uow.password_reset_tokens.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC)
            + timedelta(minutes=get_settings().password_reset_ttl_minutes),
        )
    )
    use_outbox = get_settings().email_delivery == "outbox"
    if use_outbox:
        await outbox_service.enqueue_password_reset(uow, to=user.email, token=raw_token)
    await uow.commit()
    if not use_outbox:
        try:
            await send_password_reset_email(user.email, raw_token)
        except Exception:  # pragma: no cover
            logger.exception("password_reset_email_failed", user_id=str(user.id))


async def reset_password(uow: UnitOfWork, raw_token: str, new_password: str) -> None:
    record = await uow.password_reset_tokens.get_by_hash(hash_token(raw_token), lock=True)
    now = datetime.now(UTC)
    if record is None or record.used_at is not None or record.expires_at <= now:
        raise AppError("INVALID_RESET_TOKEN", "Reset token is invalid or expired", status_code=400)
    user = await uow.users.get(record.user_id)
    if user is None or not user.is_active:
        raise AppError("INVALID_RESET_TOKEN", "Reset token is invalid or expired", status_code=400)
    user.hashed_password = hash_password(new_password)
    user.session_version += 1
    record.used_at = now
    await uow.password_reset_tokens.invalidate_pending(user.id)
    await uow.refresh_tokens.revoke_all_for_user(user.id, "password_reset")
    await uow.commit()


async def change_password(
    uow: UnitOfWork, user: User, current_password: str, new_password: str
) -> None:
    if not verify_password(current_password, user.hashed_password):
        raise UnauthorizedError("INVALID_CURRENT_PASSWORD", "Current password is incorrect")
    user.hashed_password = hash_password(new_password)
    user.session_version += 1
    await uow.password_reset_tokens.invalidate_pending(user.id)
    await uow.refresh_tokens.revoke_all_for_user(user.id, "password_change")
    await uow.commit()
