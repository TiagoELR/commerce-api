"""Route deprecation metadata and automatic RFC 9745/8594/8288 headers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Any, TypeVar

from fastapi.routing import APIRoute
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

F = TypeVar("F", bound=Callable[..., Any])

DEPRECATION_ATTRIBUTE = "__deprecation__"


def _parse_datetime(value: datetime | str, field: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field} must be an ISO-8601 datetime") from exc
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _validate_uri_reference(value: str, field: str) -> str:
    if not value or any(
        character.isspace() or ord(character) < 0x20 or character in '<>"' for character in value
    ):
        raise ValueError(
            f"{field} must be a single URI reference without whitespace or control characters"
        )
    return value


@dataclass(frozen=True)
class DeprecationInfo:
    """Metadata used to build deprecation response headers for a route."""

    since: datetime
    sunset: datetime
    link: str
    successor: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.since, datetime) or not isinstance(self.sunset, datetime):
            raise TypeError("since and sunset must be datetime instances")
        since = _parse_datetime(self.since, "since")
        sunset = _parse_datetime(self.sunset, "sunset")
        if sunset <= since:
            raise ValueError("sunset must be after since")
        link = _validate_uri_reference(self.link, "link")
        successor = self.successor
        if successor is not None:
            successor = _validate_uri_reference(successor, "successor")
        object.__setattr__(self, "since", since)
        object.__setattr__(self, "sunset", sunset)
        object.__setattr__(self, "link", link)
        object.__setattr__(self, "successor", successor)


def deprecated_route(
    *,
    since: datetime | str,
    sunset: datetime | str,
    link: str,
    successor: str | None = None,
) -> Callable[[F], F]:
    """Attach deprecation metadata to an endpoint.

    Use together with ``deprecated=True`` on the FastAPI route decorator so the
    OpenAPI operation also advertises the deprecation. Application startup
    validates that both declarations stay in sync.
    """
    info = DeprecationInfo(
        since=_parse_datetime(since, "since"),
        sunset=_parse_datetime(sunset, "sunset"),
        link=link,
        successor=successor,
    )

    def decorator(endpoint: F) -> F:
        if getattr(endpoint, DEPRECATION_ATTRIBUTE, None) is not None:
            raise RuntimeError("endpoint already has deprecation metadata")
        setattr(endpoint, DEPRECATION_ATTRIBUTE, info)
        return endpoint

    return decorator


def deprecation_for_endpoint(endpoint: Any) -> DeprecationInfo | None:
    info = getattr(endpoint, DEPRECATION_ATTRIBUTE, None)
    return info if isinstance(info, DeprecationInfo) else None


def build_deprecation_headers(info: DeprecationInfo) -> dict[str, str]:
    """Render RFC 9745 ``Deprecation``, RFC 8594 ``Sunset`` and RFC 8288 ``Link``."""
    links = [f'<{info.link}>; rel="deprecation"']
    if info.successor is not None:
        links.append(f'<{info.successor}>; rel="successor-version"')
    return {
        "Deprecation": f"@{int(info.since.timestamp())}",
        "Sunset": format_datetime(info.sunset, usegmt=True),
        "Link": ", ".join(links),
    }


class DeprecationHeadersMiddleware:
    """Add deprecation headers to every response of annotated routes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_deprecation(message: Message) -> None:
            if message["type"] == "http.response.start":
                route = scope.get("route")
                info = deprecation_for_endpoint(getattr(route, "endpoint", None))
                if info is not None:
                    headers = MutableHeaders(scope=message)
                    for key, value in build_deprecation_headers(info).items():
                        headers[key] = value
            await send(message)

        await self.app(scope, receive, send_with_deprecation)


def validate_deprecated_routes(routes: Iterable[Any]) -> None:
    """Fail startup when ``@deprecated_route`` and ``deprecated=True`` diverge."""
    for route in routes:
        if not isinstance(route, APIRoute):
            continue
        info = deprecation_for_endpoint(route.endpoint)
        if info is None and route.deprecated:
            raise RuntimeError(
                f"Route {route.path} has deprecated=True without @deprecated_route metadata"
            )
        if info is not None and not route.deprecated:
            raise RuntimeError(
                f"Route {route.path} has @deprecated_route metadata; pass deprecated=True"
            )
