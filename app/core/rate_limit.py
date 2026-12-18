"""Redis-backed fixed-window rate limiting.

Sensitive endpoints fail closed when Redis is unavailable; non-sensitive
endpoints and payment webhooks fail open to avoid turning a cache outage into
a full outage. Auth endpoints key on the client IP, while checkout is also
keyed on the authenticated user subject to prevent one user from rotating IPs.
"""

from __future__ import annotations

import structlog
from fastapi import Request
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.errors import RateLimitError, ServiceUnavailableError
from app.core.redis import get_redis
from app.core.security import InvalidTokenError, decode_token, hash_token

logger = structlog.get_logger(__name__)


def _bearer_subject(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        payload = decode_token(token, expected_type="access")
    except InvalidTokenError:
        return None
    subject = payload.get("sub")
    return str(subject) if subject else None


def _api_key_identifier(request: Request) -> str | None:
    raw_key = request.headers.get("x-api-key")
    if not raw_key:
        return None
    # Never put the raw key in Redis (or logs); hash it first.
    return f"api_key:{hash_token(raw_key)}"


class RateLimiter:
    def __init__(
        self,
        *,
        limit: int | None = None,
        window_seconds: int = 60,
        scope: str,
        limit_setting: str | None = None,
        window_setting: str | None = None,
        by_user: bool = False,
        by_api_key: bool = False,
        fail_open: bool = True,
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.scope = scope
        self.limit_setting = limit_setting
        self.window_setting = window_setting
        self.by_user = by_user
        self.by_api_key = by_api_key
        self.fail_open = fail_open

    def _limits(self) -> tuple[int, int]:
        settings = get_settings()
        limit = getattr(settings, self.limit_setting) if self.limit_setting else self.limit
        window = (
            getattr(settings, self.window_setting) if self.window_setting else self.window_seconds
        )
        if limit is None:  # pragma: no cover - defensive
            raise RuntimeError(f"rate limiter {self.scope} has no limit configured")
        return int(limit), int(window)

    def _identity(self, request: Request) -> str | None:
        if self.by_api_key:
            # Only enforce this limiter on API-key authenticated calls; JWT
            # traffic is covered by the general and per-user/checkout limiters.
            return _api_key_identifier(request)
        if self.by_user:
            subject = _bearer_subject(request)
            if subject is not None:
                return f"user:{subject}"
            api_key_identity = _api_key_identifier(request)
            if api_key_identity is not None:
                return api_key_identity
        client_ip = request.client.host if request.client else "unknown"
        return f"ip:{client_ip}"

    async def __call__(self, request: Request) -> None:
        if not get_settings().rate_limit_enabled:
            return
        identity = self._identity(request)
        if identity is None:
            return
        limit, window_seconds = self._limits()
        key = f"ratelimit:{self.scope}:{identity}"
        try:
            redis = get_redis()
            current = await redis.incr(key)
            if current == 1:
                await redis.expire(key, window_seconds)
            if current > limit:
                ttl = await redis.ttl(key)
                raise RateLimitError(retry_after=max(ttl, 1))
        except (RedisError, RuntimeError):
            logger.warning("rate_limit_backend_unavailable", scope=self.scope)
            if not self.fail_open:
                raise ServiceUnavailableError(
                    "RATE_LIMIT_UNAVAILABLE",
                    "Rate limit backend is temporarily unavailable",
                    headers={"Retry-After": "1"},
                ) from None


# General API throttle (per IP, fail-open).
general_limiter = RateLimiter(
    scope="general",
    limit_setting="rate_limit_general_limit",
    window_setting="rate_limit_general_window_seconds",
    fail_open=True,
)

# Sensitive endpoints fail closed if the Redis backend is unreachable.
login_limiter = RateLimiter(limit=10, window_seconds=60, scope="login", fail_open=False)
register_limiter = RateLimiter(limit=5, window_seconds=300, scope="register", fail_open=False)
recovery_limiter = RateLimiter(limit=5, window_seconds=300, scope="recovery", fail_open=False)
refresh_limiter = RateLimiter(limit=30, window_seconds=60, scope="refresh", fail_open=False)
mfa_limiter = RateLimiter(limit=10, window_seconds=60, scope="mfa", by_user=True, fail_open=False)

checkout_limiter = RateLimiter(
    scope="checkout",
    limit_setting="rate_limit_checkout_limit",
    window_setting="rate_limit_checkout_window_seconds",
    by_user=True,
    fail_open=False,
)

# Payment webhooks must keep working when Redis is down (DB dedupes events).
webhook_limiter = RateLimiter(
    scope="webhook",
    limit_setting="rate_limit_webhook_limit",
    window_setting="rate_limit_webhook_window_seconds",
    fail_open=True,
)

# B2B API keys are limited individually (keyed by the key hash, never raw).
api_key_limiter = RateLimiter(
    scope="api_key",
    limit_setting="rate_limit_api_key_limit",
    window_setting="rate_limit_api_key_window_seconds",
    by_api_key=True,
    fail_open=False,
)
