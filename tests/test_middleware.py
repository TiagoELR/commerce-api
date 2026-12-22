"""Pure ASGI middleware: request IDs, security headers and body-size limits."""

from __future__ import annotations

import json
from collections.abc import MutableMapping
from typing import Any

from httpx import AsyncClient

from app.core.middleware import BodySizeLimitMiddleware, HealthExemptTrustedHostMiddleware
from tests.helpers import API


def _scope(
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    path: str = "/upload",
) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
        "state": {"request_id": "req-1"},
    }


def _response(messages: list[dict[str, Any]]) -> tuple[int, dict[str, str], bytes]:
    start = next(message for message in messages if message["type"] == "http.response.start")
    headers = {key.decode(): value.decode() for key, value in start["headers"]}
    body = b"".join(
        message.get("body", b"") for message in messages if message["type"] == "http.response.body"
    )
    return start["status"], headers, body


async def test_body_limit_rejects_declared_content_length() -> None:
    inner_called = False

    async def inner(scope, receive, send) -> None:
        nonlocal inner_called
        inner_called = True

    middleware = BodySizeLimitMiddleware(inner, max_body_bytes=5)
    messages: list[dict[str, Any]] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    scope = _scope(headers=[(b"content-length", b"10")])
    await middleware(scope, receive, send)  # type: ignore[arg-type]

    status, headers, body = _response(messages)
    assert status == 413
    assert headers["content-type"].startswith("application/problem+json")
    assert json.loads(body)["code"] == "REQUEST_BODY_TOO_LARGE"
    assert json.loads(body)["request_id"] == "req-1"
    assert inner_called is False


async def test_body_limit_rejects_streamed_chunked_body() -> None:
    chunks = [b"12345", b"67890"]
    index = 0

    async def inner(scope, receive, send) -> None:
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> dict:
        nonlocal index
        if index < len(chunks):
            chunk = chunks[index]
            index += 1
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": index < len(chunks),
            }
        return {"type": "http.disconnect"}

    messages: list[dict[str, Any]] = []

    async def send(message: dict) -> None:
        messages.append(message)

    middleware = BodySizeLimitMiddleware(inner, max_body_bytes=8)
    await middleware(_scope(), receive, send)  # type: ignore[arg-type]

    status, headers, body = _response(messages)
    assert status == 413
    assert headers["content-type"].startswith("application/problem+json")
    assert json.loads(body)["code"] == "REQUEST_BODY_TOO_LARGE"


async def test_request_body_limit_integration_and_headers(client: AsyncClient) -> None:
    limit = 1_048_576
    response = await client.post(
        f"{API}/auth/login",
        content=b"x" * (limit + 1),
        headers={"content-type": "application/json", "X-Request-ID": "oversize-1"},
    )
    assert response.status_code == 413
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.headers["x-request-id"] == "oversize-1"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    assert (
        response.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
    )
    payload = response.json()
    assert payload["code"] == "REQUEST_BODY_TOO_LARGE"
    assert payload["request_id"] == "oversize-1"


async def test_health_probes_bypass_host_allowlist_but_api_does_not() -> None:
    calls: list[str] = []

    async def inner(scope, receive, send) -> None:
        calls.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def run(path: str, host: str) -> int:
        messages: list[dict[str, Any]] = []

        async def send(message: MutableMapping[str, Any]) -> None:
            messages.append(dict(message))

        middleware = HealthExemptTrustedHostMiddleware(inner, allowed_hosts=["api.example.com"])
        await middleware(_scope(path=path, headers=[(b"host", host.encode())]), receive, send)
        return _response(messages)[0]

    # Kubelet probes use the pod IP as Host, not the public ALLOWED_HOSTS entry.
    assert await run("/health/live", "10.0.0.7:8000") == 200
    assert await run("/health/ready", "10.0.0.7:8000") == 200
    assert await run("/api/v1/orders", "10.0.0.7:8000") == 400
    assert await run("/api/v1/orders", "api.example.com") == 200
    assert calls == ["/health/live", "/health/ready", "/api/v1/orders"]


async def test_request_id_is_propagated_and_sanitized(client: AsyncClient) -> None:
    preserved = await client.get("/health/live", headers={"X-Request-ID": "trace_abc-123"})
    assert preserved.status_code == 200
    assert preserved.headers["x-request-id"] == "trace_abc-123"

    sanitized = await client.get("/health/live", headers={"X-Request-ID": "bad/id with spaces"})
    assert sanitized.status_code == 200
    assert sanitized.headers["x-request-id"] == "badidwithspaces"
