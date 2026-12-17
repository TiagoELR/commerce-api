"""Redis-backed fixed-window rate limiting (fail-open on Redis outage)."""

from __future__ import annotations

import structlog
from fastapi import Request
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.errors import RateLimitError
from app.core.redis import get_redis

logger = structlog.get_logger(__name__)


class RateLimiter:
    def __init__(self, *, limit: int, window_seconds: int, scope: str) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.scope = scope

    async def __call__(self, request: Request) -> None:
        if not get_settings().rate_limit_enabled:
            return
        client_ip = request.client.host if request.client else "unknown"
        key = f"ratelimit:{self.scope}:{client_ip}"
        try:
            redis = get_redis()
            current = await redis.incr(key)
            if current == 1:
                await redis.expire(key, self.window_seconds)
            if current > self.limit:
                ttl = await redis.ttl(key)
                raise RateLimitError(retry_after=max(ttl, 1))
        except (RedisError, RuntimeError):
            logger.warning("rate_limit_backend_unavailable", scope=self.scope)


login_limiter = RateLimiter(limit=10, window_seconds=60, scope="login")
register_limiter = RateLimiter(limit=5, window_seconds=300, scope="register")
recovery_limiter = RateLimiter(limit=5, window_seconds=300, scope="recovery")
refresh_limiter = RateLimiter(limit=30, window_seconds=60, scope="refresh")
