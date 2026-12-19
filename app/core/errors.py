"""Typed application errors rendered as RFC 9457 problem+json."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

logger = structlog.get_logger(__name__)


class AppError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        title: str | None = None,
        headers: dict[str, str] | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.title = title or code.replace("_", " ").title()
        self.headers = headers or {}
        self.errors = errors


class UnauthorizedError(AppError):
    def __init__(
        self, code: str = "UNAUTHORIZED", message: str = "Authentication required"
    ) -> None:
        super().__init__(
            code,
            message,
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )


class ForbiddenError(AppError):
    def __init__(self, code: str = "FORBIDDEN", message: str = "Access denied") -> None:
        super().__init__(code, message, status_code=403)


class NotFoundError(AppError):
    def __init__(self, code: str = "NOT_FOUND", message: str = "Resource not found") -> None:
        super().__init__(code, message, status_code=404)


class ConflictError(AppError):
    def __init__(self, code: str, message: str, **kwargs: Any) -> None:
        super().__init__(code, message, status_code=409, **kwargs)


class RateLimitError(AppError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(
            "RATE_LIMITED",
            "Too many requests, try again later",
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )


class ServiceUnavailableError(AppError):
    def __init__(
        self,
        code: str = "SERVICE_UNAVAILABLE",
        message: str = "Service is temporarily unavailable",
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(code, message, status_code=503, headers=headers)


class InvalidSignatureError(AppError):
    def __init__(self) -> None:
        super().__init__("INVALID_SIGNATURE", "Webhook signature is invalid", status_code=401)


class PaymentProviderError(AppError):
    """Upstream provider failed or is unreachable (safe to retry webhooks)."""

    def __init__(self, message: str = "Payment provider is unavailable") -> None:
        super().__init__("PAYMENT_PROVIDER_ERROR", message, status_code=502)


class UnsupportedPaymentOperation(AppError):
    def __init__(self, operation: str) -> None:
        super().__init__(
            "UNSUPPORTED_PAYMENT_OPERATION",
            f"The configured payment provider does not support {operation}",
            status_code=501,
        )


def _problem(
    request: Request,
    *,
    status: int,
    title: str,
    detail: str,
    code: str,
    errors: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"https://errors.commerce.local/{code.lower()}",
        "title": title,
        "status": status,
        "detail": detail,
        "code": code,
        "instance": request.url.path,
        "request_id": getattr(request.state, "request_id", None),
    }
    if errors:
        body["errors"] = errors
    return JSONResponse(
        body,
        status_code=status,
        media_type="application/problem+json",
        headers=headers,
    )


def _safe_integrity_context(exc: IntegrityError) -> dict[str, str | None]:
    """Extract only driver metadata: SQLAlchemy messages may embed row values."""
    orig = getattr(exc, "orig", None)
    constraint = getattr(orig, "constraint_name", None)
    sqlstate = getattr(orig, "sqlstate", None)
    return {
        "exception_type": type(orig).__name__ if orig is not None else type(exc).__name__,
        "constraint": str(constraint) if constraint else None,
        "sqlstate": str(sqlstate) if sqlstate else None,
    }


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        return _problem(
            request,
            status=exc.status_code,
            title=exc.title,
            detail=exc.message,
            code=exc.code,
            errors=exc.errors,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "loc": list(error.get("loc", [])),
                "msg": error.get("msg", ""),
                "type": error.get("type", ""),
            }
            for error in exc.errors()
        ]
        return _problem(
            request,
            status=422,
            title="Validation Error",
            detail="Request payload is invalid",
            code="VALIDATION_ERROR",
            errors=errors,
        )

    @app.exception_handler(IntegrityError)
    async def _integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
        logger.warning(
            "integrity_error",
            path=request.url.path,
            **_safe_integrity_context(exc),
        )
        return _problem(
            request,
            status=409,
            title="Conflict",
            detail="The request conflicts with the current state of the resource",
            code="CONFLICT",
        )

    @app.exception_handler(SQLAlchemyError)
    async def _database_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        logger.exception("database_error", path=request.url.path)
        return _problem(
            request,
            status=503,
            title="Service Unavailable",
            detail="Database is temporarily unavailable",
            code="DATABASE_UNAVAILABLE",
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled_exception", path=request.url.path)
        return _problem(
            request,
            status=500,
            title="Internal Server Error",
            detail="An unexpected error occurred",
            code="INTERNAL_ERROR",
        )
