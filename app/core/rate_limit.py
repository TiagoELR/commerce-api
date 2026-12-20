"""Redis-backed fixed-window rate limiting and account lockout.

Sensitive endpoints fail closed when Redis is unavailable; non-sensitive
endpoints and payment webhooks fail open to avoid turning a cache outage into
a full outage. Auth endpoints key on the client IP, while checkout is also
keyed on the authenticated user subject to prevent one user from rotating IPs.
Increment + expiry are atomic (Lua on Redis, MULTI fallback for emulators).
"""

from __future__ import annotations

import structlog
from fastapi import Request
from redis.exceptions import RedisError, ResponseError

from app.core.config import get_settings
from app.core.errors import RateLimitError, ServiceUnavailableError
from app.core.redis import get_redis
from app.core.security import InvalidTokenError, decode_token, hash_token

logger = structlog.get_logger(__name__)

LOGIN_FAILURE_PREFIX = "auth:login_failures:"

_INCR_WINDOW_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('TTL', KEYS[1])
return {current, ttl}
"""


def _rate_limit_unavailable() -> ServiceUnavailableError:
    return ServiceUnavailableError(
        "RATE_LIMIT_UNAVAILABLE",
        "Rate limit backend is temporarily unavailable",
        headers={"Retry-After": "1"},
    )


async def _increment_window(redis, key: str, window_seconds: int) -> tuple[int, int]:
    """Atomically increment a fixed-window counter and return (count, ttl)."""
    window = max(int(window_seconds), 1)
    try:
        result = await redis.eval(_INCR_WINDOW_SCRIPT, 1, key, window)
        return int(result[0]), max(int(result[1]), 1)
    except ResponseError as exc:
        # fakeredis does not implement EVAL without the optional Lua engine;
        # its MULTI/EXEC pipeline is still atomic and keeps tests meaningful.
        if "unknown command" not in str(exc).lower() or "eval" not in str(exc).lower():
            raise
    pipe = redis.pipeline(transaction=True)
    pipe.set(key, 0, ex=window, nx=True)
    pipe.incr(key)
    pipe.ttl(key)
    _created, current, ttl = await pipe.execute()
    return int(current), max(int(ttl), 1)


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
    # Not a Flask route: this is a Redis key, not an HTML response.
    # nosemgrep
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
            current, ttl = await _increment_window(redis, key, window_seconds)
            if current > limit:
                raise RateLimitError(retry_after=ttl)
        except (RedisError, RuntimeError):
            logger.warning("rate_limit_backend_unavailable", scope=self.scope)
            if not self.fail_open:
                raise _rate_limit_unavailable() from None


def _login_failure_key(email: str) -> str:
    # Keys are hashed so account e-mails never land in Redis dumps/backups.
    normalized = email.strip().lower()
    return f"{LOGIN_FAILURE_PREFIX}{hash_token(normalized)}"


async def check_login_lockout(email: str) -> None:
    """Fail closed and rate-limit an account after repeated failed logins."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    key = _login_failure_key(email)
    try:
        redis = get_redis()
        raw = await redis.get(key)
        failures = int(raw) if raw is not None else 0
        if failures >= settings.login_max_failed_attempts:
            ttl = await redis.ttl(key)
            raise RateLimitError(retry_after=max(int(ttl), 1))
    except RateLimitError:
        raise
    except (RedisError, RuntimeError, ValueError):
        logger.warning("login_lockout_backend_unavailable")
        raise _rate_limit_unavailable() from None


async def record_login_failure(email: str) -> None:
    """Increment the per-account failure counter (fail-closed backend)."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    key = _login_failure_key(email)
    try:
        await _increment_window(get_redis(), key, settings.login_lockout_seconds)
    except (RedisError, RuntimeError):
        logger.warning("login_lockout_backend_unavailable")
        raise _rate_limit_unavailable() from None


async def clear_login_failures(email: str) -> None:
    """Reset the failure counter after a successful login."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    key = _login_failure_key(email)
    try:
        await get_redis().delete(key)
    except (RedisError, RuntimeError):
        logger.warning("login_lockout_backend_unavailable")
        raise _rate_limit_unavailable() from None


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
