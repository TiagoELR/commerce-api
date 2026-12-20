"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from prometheus_fastapi_instrumentator import Instrumentator

from app.api.v1.health import router as health_router
from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.deprecation import DeprecationHeadersMiddleware, validate_deprecated_routes
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.metrics import register_db_pool_metrics, set_api_info
from app.core.middleware import (
    BodySizeLimitMiddleware,
    HealthExemptTrustedHostMiddleware,
    RequestContextMiddleware,
    SecurityHeadersMiddleware,
)
from app.core.observability import configure_observability, shutdown_observability
from app.core.redis import close_redis, init_redis
from app.db.session import dispose_engine, engine
from app.version import __version__

STATIC_DIR = Path(__file__).parent / "static"
SWAGGER_DIR = STATIC_DIR / "swagger"

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    await init_redis()
    try:
        yield
    finally:
        try:
            shutdown_observability()
        except Exception:
            logger.exception("observability_shutdown_failed")
        try:
            await close_redis()
        except Exception:
            logger.exception("redis_close_failed")
        try:
            await dispose_engine()
        except Exception:
            logger.exception("engine_dispose_failed")


def create_app() -> FastAPI:
    settings = get_settings()
    docs_enabled = settings.docs_enabled and not settings.is_production
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description="E-commerce REST API",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
        swagger_ui_parameters={"persistAuthorization": True},
    )

    # Starlette applies middleware in reverse registration order: the last
    # registered wraps outermost. RequestContext stays outermost so every
    # response (including early 413/429/5xx) carries X-Request-ID and is logged.
    app.add_middleware(DeprecationHeadersMiddleware)
    app.add_middleware(BodySizeLimitMiddleware, max_body_bytes=settings.max_request_body_bytes)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        HealthExemptTrustedHostMiddleware,
        allowed_hosts=settings.allowed_hosts,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "X-Request-ID",
            "X-API-Key",
        ],
        expose_headers=["X-Request-ID", "Deprecation", "Sunset", "Link"],
        max_age=600,
    )
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.api_v1_prefix)

    if docs_enabled:
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/docs", include_in_schema=False)
        async def swagger_ui() -> HTMLResponse:
            return get_swagger_ui_html(
                openapi_url=app.openapi_url or "/openapi.json",
                title=f"{settings.app_name} - Swagger UI",
                swagger_js_url="/static/swagger/swagger-ui-bundle.js",
                swagger_css_url="/static/swagger/swagger-ui.css",
                swagger_favicon_url="/static/swagger/favicon.png",
                swagger_ui_parameters={"persistAuthorization": True},
            )

    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, str | None]:
        return {
            "name": settings.app_name,
            "version": __version__,
            "environment": settings.environment,
            "docs": "/docs" if docs_enabled else None,
            "health": "/health/ready",
        }

    Instrumentator(excluded_handlers=["/metrics", "/health/live", "/health/ready"]).instrument(
        app
    ).expose(app, endpoint="/metrics", include_in_schema=False)

    validate_deprecated_routes(app.routes)
    set_api_info(__version__, settings.environment)
    register_db_pool_metrics(engine.pool)
    configure_observability(app)

    return app


app = create_app()
