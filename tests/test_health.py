"""Liveness and readiness probes, including degraded dependencies."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from redis.exceptions import RedisError

from app.api.deps import get_uow
from app.main import app
from app.version import __version__


class _BrokenSession:
    async def execute(self, *_args, **_kwargs):
        raise RuntimeError("database offline")


async def test_liveness_reports_ok_and_no_store(client: AsyncClient) -> None:
    response = await client.get("/health/live")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"] == {}
    assert body["version"] == __version__
    assert body["timestamp"]


async def test_readiness_ok_when_database_and_redis_are_up(client: AsyncClient) -> None:
    response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"] == {"database": "ok", "redis": "ok"}


@pytest.mark.parametrize(
    "error",
    [RedisError("redis down"), RuntimeError("redis not initialized")],
)
async def test_readiness_degrades_but_stays_available_without_redis(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    class _BrokenRedis:
        async def ping(self) -> bool:
            raise error

    monkeypatch.setattr("app.api.v1.health.get_redis", lambda: _BrokenRedis())

    response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"] == {"database": "ok", "redis": "unavailable"}


async def test_readiness_returns_503_when_database_is_down(client: AsyncClient) -> None:
    async def broken_uow():
        yield SimpleNamespace(session=_BrokenSession())

    app.dependency_overrides[get_uow] = broken_uow
    try:
        response = await client.get("/health/ready")
    finally:
        app.dependency_overrides.pop(get_uow, None)

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"] == {"database": "unavailable", "redis": "ok"}
