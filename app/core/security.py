"""Password hashing and JWT primitives."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import get_settings

TokenType = Literal["access", "refresh"]

_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
)

# Used to equalize timing when the e-mail does not exist.
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing-equalization")


class InvalidTokenError(Exception):
    """Raised when a JWT is malformed, expired or has the wrong type."""


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, hashed_password: str | None) -> bool:
    candidate = hashed_password or _DUMMY_HASH
    try:
        _hasher.verify(candidate, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    return hashed_password is not None


def password_needs_rehash(hashed_password: str) -> bool:
    try:
        return _hasher.check_needs_rehash(hashed_password)
    except InvalidHashError:
        return True


def create_access_token(*, subject: str, role: str) -> tuple[str, str, datetime]:
    """Return (encoded JWT, jti, expires_at)."""
    settings = get_settings()
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=settings.access_token_ttl_minutes)
    jti = uuid.uuid4().hex
    kid, signing_key = settings.jwt_signing_key()
    payload: dict[str, Any] = {
        "sub": subject,
        "role": role,
        "type": "access",
        "jti": jti,
        "iat": now,
        "exp": expires_at,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
    }
    token = jwt.encode(
        payload,
        signing_key,
        algorithm=settings.jwt_algorithm,
        headers={"kid": kid},
    )
    return token, jti, expires_at


def decode_token(token: str, *, expected_type: TokenType) -> dict[str, Any]:
    settings = get_settings()
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise InvalidTokenError(str(exc)) from exc
    kid = header.get("kid")
    keyring = settings.jwt_keyring()
    if kid is None:
        # Tokens issued before key rotation have no kid header and use SECRET_KEY.
        verification_key = settings.secret_key.get_secret_value()
    else:
        candidate = keyring.get(str(kid))
        if candidate is None:
            raise InvalidTokenError("unknown signing key")
        verification_key = candidate
    try:
        payload = jwt.decode(
            token,
            verification_key,
            algorithms=[settings.jwt_algorithm],
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "jti", "type"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidTokenError(str(exc)) from exc
    if payload.get("type") != expected_type:
        raise InvalidTokenError(f"expected {expected_type} token")
    return payload


def generate_opaque_token() -> tuple[str, str]:
    """Return (raw token, sha256 hash) for refresh / e-mail / reset tokens."""
    raw = secrets.token_urlsafe(48)
    return raw, hash_token(raw)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
