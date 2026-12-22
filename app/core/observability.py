"""OpenTelemetry tracing, Sentry and log correlation bootstrap."""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

import sentry_sdk
import structlog
from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import format_span_id, format_trace_id
from sentry_sdk.integrations.fastapi import FastApiIntegration

from app.core.config import Settings, get_settings
from app.db.session import engine
from app.version import __version__

logger = structlog.get_logger(__name__)

_instrumented = False
_sentry_initialized = False


def add_trace_context(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Attach the active trace/span to structlog events."""
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event_dict["trace_id"] = format_trace_id(context.trace_id)
        event_dict["span_id"] = format_span_id(context.span_id)
    return event_dict


def annotate_current_span(**attributes: Any) -> None:
    """Attach domain identifiers to the active span without creating traces."""
    span = trace.get_current_span()
    if not span.is_recording():
        return
    for key, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, (str, bool, int, float)):
            span.set_attribute(key, value)
        else:
            span.set_attribute(key, str(value))


def current_traceparent() -> str | None:
    """Return the W3C ``traceparent`` for the active span, if any."""
    if not trace.get_current_span().get_span_context().is_valid:
        return None
    carrier: dict[str, str] = {}
    inject(carrier)
    return carrier.get("traceparent")


def trace_context_from_traceparent(traceparent: str | None) -> Context | None:
    """Rebuild an OTel context from a stored ``traceparent`` header."""
    if not traceparent:
        return None
    context = extract({"traceparent": traceparent})
    if not trace.get_current_span(context).get_span_context().is_valid:
        return None
    return context


def worker_service_name(settings: Settings) -> str:
    """Distinct service.name for worker traces and Sentry events."""
    return f"{settings.otel_service_name}-worker"


def _otlp_endpoint(settings: Settings) -> str:
    endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/")
    if not endpoint.endswith("/v1/traces"):
        endpoint = f"{endpoint}/v1/traces"
    return endpoint


def _otlp_headers(raw: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for pair in raw.split(","):
        key, separator, value = pair.partition("=")
        if separator and key.strip():
            headers[key.strip()] = value.strip()
    return headers


def _init_sentry(settings: Settings) -> None:
    if settings.sentry_dsn is None:
        return
    dsn = settings.sentry_dsn.get_secret_value().strip()
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=settings.environment,
        release=f"{settings.app_name}@{__version__}",
        traces_sample_rate=settings.sentry_traces_sample_rate,
        data_collection={"user_info": False, "http_bodies": []},
        max_request_body_size="never",
        integrations=[FastApiIntegration()],
    )
    logger.info("sentry_initialized", environment=settings.environment)


def _init_tracing(settings: Settings, *, service_name: str | None = None) -> None:
    resource = Resource.create(
        {
            "service.name": service_name or settings.otel_service_name,
            "service.version": __version__,
            "deployment.environment": settings.environment,
        }
    )
    provider = TracerProvider(
        resource=resource,
        sampler=ParentBased(TraceIdRatioBased(settings.otel_traces_sample_ratio)),
    )
    provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(
                endpoint=_otlp_endpoint(settings),
                headers=_otlp_headers(settings.otel_exporter_otlp_headers),
                timeout=settings.otel_exporter_timeout_seconds,
            )
        )
    )
    trace.set_tracer_provider(provider)
    logger.info(
        "tracing_initialized",
        endpoint=_otlp_endpoint(settings),
        sample_ratio=settings.otel_traces_sample_ratio,
    )


def configure_observability(app: FastAPI | None = None, *, service_name: str | None = None) -> None:
    """Initialize Sentry and OpenTelemetry once per process.

    ``app`` is supplied by the API; workers call without it so SQLAlchemy,
    Redis and HTTPX client spans are exported without FastAPI instrumentation.
    """
    global _instrumented, _sentry_initialized
    settings = get_settings()
    if not _sentry_initialized:
        _init_sentry(settings)
        _sentry_initialized = True
    if not settings.otel_enabled:
        return

    if _instrumented:
        return
    _init_tracing(settings, service_name=service_name)
    provider = trace.get_tracer_provider()

    if app is not None:
        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=provider,
            excluded_urls="health/live,health/ready,metrics",
        )
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, tracer_provider=provider)
    RedisInstrumentor().instrument(tracer_provider=provider)
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    _instrumented = True


def shutdown_observability() -> None:
    """Flush queued spans/events before the process exits."""
    provider = trace.get_tracer_provider()
    if isinstance(provider, TracerProvider):
        try:
            provider.shutdown()
        except Exception:
            logger.exception("tracing_shutdown_failed")
    try:
        sentry_sdk.flush(timeout=2.0)
    except Exception:
        logger.exception("sentry_flush_failed")
