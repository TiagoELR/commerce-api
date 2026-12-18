"""Automatic Deprecation/Sunset/Link headers and route metadata contract tests."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.deprecation import (
    DeprecationHeadersMiddleware,
    DeprecationInfo,
    build_deprecation_headers,
    deprecated_route,
    validate_deprecated_routes,
)
from app.core.errors import NotFoundError, register_exception_handlers
from app.main import app as production_app

SINCE = "2026-12-18T00:00:00Z"
SUNSET = "2027-03-18T00:00:00Z"
LINK = "https://docs.example.com/migrate"
SUCCESSOR = "/api/v2/products"


def _deprecated_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(DeprecationHeadersMiddleware)
    register_exception_handlers(test_app)

    @test_app.get("/legacy", deprecated=True)
    @deprecated_route(since=SINCE, sunset=SUNSET, link=LINK, successor=SUCCESSOR)
    async def legacy() -> dict[str, str]:
        return {"status": "ok"}

    @test_app.get("/legacy/missing", deprecated=True)
    @deprecated_route(since=SINCE, sunset=SUNSET, link=LINK)
    async def legacy_missing() -> None:
        raise NotFoundError("LEGACY_NOT_FOUND", "Legacy resource not found")

    @test_app.get("/current")
    async def current() -> dict[str, str]:
        return {"status": "ok"}

    validate_deprecated_routes(test_app.routes)
    return test_app


async def test_deprecated_route_headers_on_success_and_problem_responses() -> None:
    test_app = _deprecated_app()
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        response = await client.get("/legacy")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert response.headers["deprecation"] == "@1797552000"
        assert response.headers["sunset"] == "Thu, 18 Mar 2027 00:00:00 GMT"
        assert (
            response.headers["link"]
            == f'<{LINK}>; rel="deprecation", <{SUCCESSOR}>; rel="successor-version"'
        )
        assert parsedate_to_datetime(response.headers["sunset"]) == datetime(
            2027, 3, 18, tzinfo=UTC
        )

        missing = await client.get("/legacy/missing")
        assert missing.status_code == 404
        assert missing.headers["content-type"] == "application/problem+json"
        assert missing.json()["code"] == "LEGACY_NOT_FOUND"
        assert missing.headers["deprecation"] == "@1797552000"
        assert missing.headers["sunset"] == "Thu, 18 Mar 2027 00:00:00 GMT"
        assert missing.headers["link"] == f'<{LINK}>; rel="deprecation"'

        current = await client.get("/current")
        assert current.status_code == 200
        for header in ("deprecation", "sunset", "link"):
            assert header not in current.headers


def test_deprecated_route_metadata_matches_openapi_contract() -> None:
    schema = _deprecated_app().openapi()
    assert schema["paths"]["/legacy"]["get"]["deprecated"] is True
    assert schema["paths"]["/legacy/missing"]["get"]["deprecated"] is True
    assert "deprecated" not in schema["paths"]["/current"]["get"]


def test_validate_deprecated_routes_rejects_divergent_declarations() -> None:
    missing_metadata = FastAPI()

    @missing_metadata.get("/old", deprecated=True)
    async def old_without_metadata() -> dict[str, str]:
        return {}

    with pytest.raises(RuntimeError, match="without @deprecated_route metadata"):
        validate_deprecated_routes(missing_metadata.routes)

    missing_flag = FastAPI()

    @missing_flag.get("/old")
    @deprecated_route(since=SINCE, sunset=SUNSET, link=LINK)
    async def old_without_flag() -> dict[str, str]:
        return {}

    with pytest.raises(RuntimeError, match="pass deprecated=True"):
        validate_deprecated_routes(missing_flag.routes)


def test_production_routes_satisfy_deprecation_contract() -> None:
    validate_deprecated_routes(production_app.routes)
    schema = production_app.openapi()
    deprecated_operations = [
        (path, method)
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
        if operation.get("deprecated") is True
    ]
    assert deprecated_operations == []


def test_deprecation_metadata_normalizes_utc_and_iso_strings() -> None:
    info = DeprecationInfo(
        since=datetime.fromisoformat("2026-12-18T00:00:00-03:00"),
        sunset=datetime(2027, 3, 18),
        link=LINK,
    )
    assert info.since == datetime(2026, 12, 18, 3, 0, tzinfo=UTC)
    assert info.sunset == datetime(2027, 3, 18, tzinfo=UTC)
    headers = build_deprecation_headers(info)
    assert headers["Deprecation"] == f"@{int(datetime(2026, 12, 18, 3, 0, tzinfo=UTC).timestamp())}"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"sunset": "2026-12-18T00:00:00Z"}, "sunset must be after since"),
        ({"sunset": "2026-01-01T00:00:00Z"}, "sunset must be after since"),
        ({"since": "not-a-date"}, "since must be an ISO-8601 datetime"),
        (
            {"link": "https://docs.example.com/migrate\r\nX-Injected: 1"},
            "link must be a single URI",
        ),
        ({"successor": "/api/v2/has space"}, "successor must be a single URI"),
        ({"link": "<https://docs.example.com>"}, "link must be a single URI"),
    ],
)
def test_deprecation_metadata_rejects_invalid_configuration(
    overrides: dict[str, str], message: str
) -> None:
    values: dict[str, str] = {
        "since": SINCE,
        "sunset": SUNSET,
        "link": LINK,
    }
    values.update(overrides)
    with pytest.raises(ValueError, match=message):
        deprecated_route(**values)  # type: ignore[arg-type]


async def test_cors_exposes_deprecation_headers(client: AsyncClient) -> None:
    response = await client.get("/health/live", headers={"Origin": "http://localhost:3000"})
    assert response.status_code == 200
    exposed = {
        header.strip().lower()
        for header in response.headers["access-control-expose-headers"].split(",")
    }
    assert {"deprecation", "sunset", "link"} <= exposed
