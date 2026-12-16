"""Liveness and readiness probes."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import text

from app.api.deps import Uow
from app.core.redis import get_redis
from app.schemas.common import HealthStatus
from app.version import __version__

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", response_model=HealthStatus)
async def liveness(response: Response) -> HealthStatus:
    response.headers["Cache-Control"] = "no-store"
    return HealthStatus(status="ok", checks={}, version=__version__, timestamp=datetime.now(UTC))


@router.get("/ready", response_model=HealthStatus)
async def readiness(response: Response, uow: Uow) -> HealthStatus | JSONResponse:
    checks: dict[str, str] = {}
    database_ok = True
    redis_ok = True

    try:
        await uow.session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "unavailable"
        database_ok = False

    try:
        await get_redis().ping()
        checks["redis"] = "ok"
    except (RedisError, RuntimeError):
        checks["redis"] = "unavailable"
        redis_ok = False

    payload = HealthStatus(
        status="ok" if database_ok and redis_ok else "degraded",
        checks=checks,
        version=__version__,
        timestamp=datetime.now(UTC),
    )
    response.headers["Cache-Control"] = "no-store"
    if not database_ok:
        # Only the database is a hard dependency; Redis degrades features (rate
        # limiting, token denylist) but the API stays available.
        return JSONResponse(
            content=payload.model_dump(mode="json"),
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )
    return payload
