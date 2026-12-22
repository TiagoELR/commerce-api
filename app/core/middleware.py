"""Pure ASGI middleware: request context, body limits and security headers."""

from __future__ import annotations

import re
import time
import uuid
from typing import Any

import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings

logger = structlog.get_logger(__name__)

_REQUEST_ID_ALLOWED = re.compile(r"[^A-Za-z0-9._:-]")

HEALTH_CHECK_PATHS = frozenset({"/health/live", "/health/ready"})


class HealthExemptTrustedHostMiddleware(TrustedHostMiddleware):
    """TrustedHostMiddleware that lets kubelet probes use the pod IP as Host.

    Kubernetes HTTP probes connect directly to the pod IP, so their ``Host``
    header is not one of the public ``ALLOWED_HOSTS`` entries. Health probes
    are read-only and unauthenticated, so skipping host validation for them
    keeps manifests environment-independent without weakening API host checks.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in HEALTH_CHECK_PATHS:
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def _incoming_request_id(scope: Scope) -> str:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            raw = value.decode("latin-1").strip()
            sanitized = _REQUEST_ID_ALLOWED.sub("", raw)[:64]
            if sanitized:
                return sanitized
            break
    return uuid.uuid4().hex


class RequestContextMiddleware:
    """Bind request_id contextvars, propagate ``X-Request-ID`` and log access."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope)
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()
        status_code: int | None = None

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
            await send(message)

        client = scope.get("client")
        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.info(
                "http_request",
                request_id=request_id,
                method=scope.get("method"),
                path=scope.get("path"),
                status_code=status_code,
                duration_ms=duration_ms,
                client_ip=client[0] if client else None,
            )
            structlog.contextvars.clear_contextvars()


class _RequestBodyTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Reject oversized bodies (declared via Content-Length or streamed/chunked)."""

    def __init__(self, app: ASGIApp, *, max_body_bytes: int | None = None) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    def _limit(self) -> int:
        return (
            self.max_body_bytes
            if self.max_body_bytes is not None
            else get_settings().max_request_body_bytes
        )

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        state = scope.get("state") or {}
        body: dict[str, Any] = {
            "type": "https://errors.commerce.local/request_body_too_large",
            "title": "Request Entity Too Large",
            "status": 413,
            "detail": f"Request body exceeds the {limit} byte limit",
            "code": "REQUEST_BODY_TOO_LARGE",
            "instance": scope.get("path", ""),
            "request_id": state.get("request_id"),
        }
        response = JSONResponse(
            body,
            status_code=413,
            media_type="application/problem+json",
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._limit()
        headers = Headers(scope=scope)
        declared = headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    await self._reject(scope, receive, send, limit)
                    return
            except ValueError:
                pass

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body") or b""
                received += len(chunk)
                if received > limit:
                    raise _RequestBodyTooLarge
            return message

        async def send_tracking(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, send_tracking)
        except _RequestBodyTooLarge:
            if response_started:  # pragma: no cover - defensive
                raise
            await self._reject(scope, receive, send, limit)


class SecurityHeadersMiddleware:
    # Swagger UI ships its own inline bootstrap script and styles, so the docs
    # pages need a scoped relaxation while API responses keep the strict policy.
    DOCS_CSP = (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"
    )
    STRICT_CSP = "default-src 'none'; frame-ancestors 'none'"

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_docs = path == "/docs" or path.startswith("/static/swagger/")
        headers_to_add = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Cache-Control": "no-store",
            "Content-Security-Policy": self.DOCS_CSP if is_docs else self.STRICT_CSP,
        }
        if get_settings().is_production:
            headers_to_add["Strict-Transport-Security"] = (
                "max-age=63072000; includeSubDomains; preload"
            )

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for key, value in headers_to_add.items():
                    if key not in headers:
                        headers.append(key, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)
