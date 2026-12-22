"""Observability bootstrap: OTLP helpers, Sentry, tracing guards and shutdown."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from sqlalchemy.exc import IntegrityError

from app.core import observability
from app.core.config import Settings
from app.core.errors import _safe_integrity_context
from app.core.logging import REDACTED, redact_sensitive_data


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"_env_file": None, "environment": "test"}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_log_redaction_masks_credentials_and_links() -> None:
    event: dict[str, Any] = {
        "event": "x",
        "password": "Str0ng-Password-123",
        "body": "https://shop/reset?token=super-secret&x=1",
        "authorization": "Bearer abc.def.ghi",
        "nested": {
            "token": "opaque-token",
            "message": (
                "Authorization: Bearer abc.def and whsec_secretvalue and "
                "https://shop/verify?token=linksecret&foo=1 password=hunter2"
            ),
            "items": ["cmk_test_1234567890_abcdef", "ok"],
        },
        "email": "buyer@example.com",
        "status_code": 401,
    }
    sanitized = redact_sensitive_data(None, "info", event)

    assert sanitized["password"] == REDACTED
    assert sanitized["body"] == REDACTED
    assert sanitized["authorization"] == REDACTED
    assert sanitized["nested"]["token"] == REDACTED
    assert sanitized["nested"]["items"][1] == "ok"
    assert sanitized["email"] == "buyer@example.com"
    assert sanitized["status_code"] == 401
    serialized = str(sanitized)
    for secret in (
        "Str0ng-Password-123",
        "super-secret",
        "abc.def",
        "opaque-token",
        "whsec_secretvalue",
        "linksecret",
        "hunter2",
        "cmk_test_1234567890_abcdef",
    ):
        assert secret not in serialized


def test_integrity_error_log_context_excludes_row_values() -> None:
    class FakeOrig(Exception):
        constraint_name = "users_email_key"
        sqlstate = "23505"

    exc = IntegrityError(
        "INSERT INTO users ...",
        {"email": "secret@example.com"},
        FakeOrig("duplicate key value violates unique constraint: secret@example.com"),
    )
    context = _safe_integrity_context(exc)
    assert context == {
        "exception_type": "FakeOrig",
        "constraint": "users_email_key",
        "sqlstate": "23505",
    }
    assert "secret@example.com" not in str(context)


def test_otlp_endpoint_normalization() -> None:
    assert (
        observability._otlp_endpoint(
            _settings(otel_exporter_otlp_endpoint="http://collector:4318/")
        )
        == "http://collector:4318/v1/traces"
    )
    assert (
        observability._otlp_endpoint(
            _settings(otel_exporter_otlp_endpoint="http://collector:4318/custom/v1/traces")
        )
        == "http://collector:4318/custom/v1/traces"
    )


def test_otlp_headers_parsing_skips_invalid_pairs() -> None:
    headers = observability._otlp_headers(
        " authorization = Bearer abc , x-api-key = k, invalid, =empty, foo=bar=baz "
    )
    assert headers == {
        "authorization": "Bearer abc",
        "x-api-key": "k",
        "foo": "bar=baz",
    }


def test_init_sentry_skips_missing_or_blank_dsn(monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(observability.sentry_sdk, "init", lambda **kw: calls.append(kw))

    observability._init_sentry(_settings())
    observability._init_sentry(_settings(sentry_dsn="   "))

    assert calls == []


def test_init_sentry_disables_pii_and_request_bodies(monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(observability.sentry_sdk, "init", lambda **kw: calls.append(kw))
    settings = _settings(
        environment="production",
        secret_key="p" * 40,
        allowed_hosts=["api.example.com"],
        cors_origins=["https://shop.example.com"],
        email_backend="smtp",
        smtp_host="smtp.example.com",
        email_delivery="outbox",
        rate_limit_enabled=True,
        admin_mfa_required=True,
        payment_provider="hyperswitch",
        payment_provider_options={
            "api_key": "snd_test_placeholder",
            "api_base": "https://hyperswitch.example.com",
        },
        payment_webhook_secret="w" * 40,
        sentry_dsn="https://key@sentry.example.com/1",
        sentry_traces_sample_rate=0.25,
    )

    observability._init_sentry(settings)

    [call] = calls
    assert call["dsn"] == "https://key@sentry.example.com/1"
    assert call["environment"] == "production"
    assert call["traces_sample_rate"] == 0.25
    assert call["data_collection"] == {"user_info": False, "http_bodies": []}
    assert call["max_request_body_size"] == "never"
    assert call["release"].startswith("commerce-api@")


def test_init_tracing_wires_exporter_and_provider(monkeypatch) -> None:
    recorded: dict[str, Any] = {}

    class FakeExporter:
        def __init__(self, **kwargs: object) -> None:
            recorded["exporter"] = kwargs

    class FakeProcessor:
        def __init__(self, exporter: object) -> None:
            recorded["processor_exporter"] = exporter

    class FakeProvider:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs
            recorded["provider"] = self
            self.processors: list[object] = []

        def add_span_processor(self, processor: object) -> None:
            self.processors.append(processor)
            recorded["processors"] = self.processors

    monkeypatch.setattr(observability, "TracerProvider", FakeProvider)
    monkeypatch.setattr(observability, "BatchSpanProcessor", FakeProcessor)
    monkeypatch.setattr(observability, "OTLPSpanExporter", FakeExporter)
    monkeypatch.setattr(
        observability.trace,
        "set_tracer_provider",
        lambda provider: recorded.update(provider=provider),
    )

    observability._init_tracing(
        _settings(
            otel_service_name="checkout-api",
            otel_exporter_otlp_endpoint="http://collector:4318",
            otel_exporter_otlp_headers="authorization=Bearer token",
            otel_traces_sample_ratio=0.5,
            otel_exporter_timeout_seconds=3.0,
        )
    )

    assert recorded["exporter"] == {
        "endpoint": "http://collector:4318/v1/traces",
        "headers": {"authorization": "Bearer token"},
        "timeout": 3.0,
    }
    assert len(recorded["processors"]) == 1
    provider = recorded["provider"]
    assert provider.kwargs["resource"].attributes["service.name"] == "checkout-api"
    assert provider.kwargs["resource"].attributes["deployment.environment"] == "test"


def test_configure_observability_initializes_sentry_once_without_otel(monkeypatch) -> None:
    sentry_calls: list[Settings] = []
    monkeypatch.setattr(observability, "_instrumented", False)
    monkeypatch.setattr(observability, "_sentry_initialized", False)
    monkeypatch.setattr(observability, "get_settings", lambda: _settings(otel_enabled=False))
    monkeypatch.setattr(
        observability, "_init_sentry", lambda settings: sentry_calls.append(settings)
    )
    monkeypatch.setattr(
        observability,
        "_init_tracing",
        lambda _settings: (_ for _ in ()).throw(AssertionError("tracing should be skipped")),
    )

    app = FastAPI()
    observability.configure_observability(app)
    observability.configure_observability(app)

    assert len(sentry_calls) == 1
    assert observability._instrumented is False


def test_configure_observability_instruments_once_when_enabled(monkeypatch) -> None:
    calls: dict[str, Any] = {}
    provider = object()
    settings = _settings(otel_enabled=True)
    monkeypatch.setattr(observability, "_instrumented", False)
    monkeypatch.setattr(observability, "_sentry_initialized", True)
    monkeypatch.setattr(observability, "get_settings", lambda: settings)
    monkeypatch.setattr(
        observability,
        "_init_tracing",
        lambda _settings, *, service_name=None: calls.setdefault("trace", True),
    )
    monkeypatch.setattr(observability.trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(
        observability.FastAPIInstrumentor,
        "instrument_app",
        lambda app, **kw: calls.update(fastapi=kw),
    )

    class FakeFactory:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.args = args
            self.kwargs = kwargs

        def instrument(self, **kwargs: object) -> None:
            calls.setdefault("instrumentors", []).append(kwargs)

    monkeypatch.setattr(observability, "SQLAlchemyInstrumentor", FakeFactory)
    monkeypatch.setattr(observability, "RedisInstrumentor", FakeFactory)
    monkeypatch.setattr(observability, "HTTPXClientInstrumentor", FakeFactory)

    app = FastAPI()
    observability.configure_observability(app)
    observability.configure_observability(app)

    assert calls["trace"] is True
    assert calls["fastapi"]["tracer_provider"] is provider
    assert calls["fastapi"]["excluded_urls"] == "health/live,health/ready,metrics"
    assert len(calls["instrumentors"]) == 3
    assert all(item["tracer_provider"] is provider for item in calls["instrumentors"])
    assert observability._instrumented is True


def test_init_tracing_uses_service_name_override(monkeypatch) -> None:
    recorded: dict[str, Any] = {}

    class FakeProvider:
        def __init__(self, **kwargs: object) -> None:
            recorded.update(kwargs)

        def add_span_processor(self, processor: object) -> None:
            recorded["processor"] = processor

    monkeypatch.setattr(observability, "TracerProvider", FakeProvider)
    monkeypatch.setattr(observability, "BatchSpanProcessor", lambda exporter: object())
    monkeypatch.setattr(observability, "OTLPSpanExporter", lambda **kwargs: object())
    monkeypatch.setattr(observability.trace, "set_tracer_provider", lambda provider: None)

    observability._init_tracing(_settings(), service_name="commerce-api-worker")

    assert recorded["resource"].attributes["service.name"] == "commerce-api-worker"


def test_current_traceparent_returns_none_without_active_span(monkeypatch) -> None:
    class FakeSpan:
        def get_span_context(self) -> Any:
            return SimpleNamespace(is_valid=False)

    injected: list[dict[str, str]] = []
    monkeypatch.setattr(observability.trace, "get_current_span", lambda: FakeSpan())
    monkeypatch.setattr(observability, "inject", lambda carrier: injected.append(carrier))

    assert observability.current_traceparent() is None
    assert injected == []


def test_current_traceparent_injects_active_context(monkeypatch) -> None:
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    class FakeSpan:
        def get_span_context(self) -> Any:
            return SimpleNamespace(is_valid=True)

    def fake_inject(carrier: dict[str, str]) -> None:
        carrier["traceparent"] = traceparent

    monkeypatch.setattr(observability.trace, "get_current_span", lambda: FakeSpan())
    monkeypatch.setattr(observability, "inject", fake_inject)

    assert observability.current_traceparent() == traceparent


def test_trace_context_from_traceparent_round_trips_valid_header() -> None:
    assert observability.trace_context_from_traceparent(None) is None
    assert observability.trace_context_from_traceparent("not-a-header") is None
    context = observability.trace_context_from_traceparent(
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    )
    assert context is not None
    assert observability.trace.get_current_span(context).get_span_context().is_valid


def test_worker_service_name_appends_suffix() -> None:
    assert (
        observability.worker_service_name(_settings(otel_service_name="checkout-api"))
        == "checkout-api-worker"
    )


def test_configure_observability_without_app_skips_fastapi(monkeypatch) -> None:
    calls: dict[str, Any] = {}
    provider = object()
    settings = _settings(otel_enabled=True)
    monkeypatch.setattr(observability, "_instrumented", False)
    monkeypatch.setattr(observability, "_sentry_initialized", True)
    monkeypatch.setattr(observability, "get_settings", lambda: settings)
    monkeypatch.setattr(
        observability,
        "_init_tracing",
        lambda _settings, *, service_name=None: calls.update(service_name=service_name),
    )
    monkeypatch.setattr(observability.trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(
        observability.FastAPIInstrumentor,
        "instrument_app",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("FastAPI should not be instrumented")
        ),
    )

    class FakeFactory:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def instrument(self, **kwargs: object) -> None:
            calls.setdefault("instrumentors", []).append(kwargs)

    monkeypatch.setattr(observability, "SQLAlchemyInstrumentor", FakeFactory)
    monkeypatch.setattr(observability, "RedisInstrumentor", FakeFactory)
    monkeypatch.setattr(observability, "HTTPXClientInstrumentor", FakeFactory)

    observability.configure_observability(service_name="commerce-api-worker")

    assert calls["service_name"] == "commerce-api-worker"
    assert len(calls["instrumentors"]) == 3
    assert all(item["tracer_provider"] is provider for item in calls["instrumentors"])
    assert observability._instrumented is True


def test_shutdown_observability_flushes_provider_and_sentry(monkeypatch) -> None:
    class FakeProvider:
        def __init__(self) -> None:
            self.shutdown_called = False

        def shutdown(self) -> None:
            self.shutdown_called = True

    provider = FakeProvider()
    flushed: list[float] = []
    monkeypatch.setattr(observability, "TracerProvider", FakeProvider)
    monkeypatch.setattr(observability.trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(observability.sentry_sdk, "flush", lambda timeout: flushed.append(timeout))

    observability.shutdown_observability()

    assert provider.shutdown_called is True
    assert flushed == [2.0]


def test_shutdown_observability_skips_foreign_provider(monkeypatch) -> None:
    provider = object()
    flushed: list[float] = []
    monkeypatch.setattr(observability, "TracerProvider", type("ExpectedProvider", (), {}))
    monkeypatch.setattr(observability.trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(observability.sentry_sdk, "flush", lambda timeout: flushed.append(timeout))

    observability.shutdown_observability()

    assert flushed == [2.0]


def test_shutdown_observability_isolates_flush_failures(monkeypatch) -> None:
    class BrokenProvider:
        def shutdown(self) -> None:
            raise RuntimeError("tracer shutdown failed")

    flushed: list[float] = []

    def broken_flush(timeout: float) -> None:
        flushed.append(timeout)
        raise RuntimeError("sentry flush failed")

    monkeypatch.setattr(observability, "TracerProvider", BrokenProvider)
    monkeypatch.setattr(observability.trace, "get_tracer_provider", lambda: BrokenProvider())
    monkeypatch.setattr(observability.sentry_sdk, "flush", broken_flush)

    observability.shutdown_observability()

    assert flushed == [2.0]


async def test_lifespan_isolates_shutdown_failures(monkeypatch) -> None:
    import importlib

    main_module = importlib.import_module("app.main")
    calls: list[str] = []

    async def fake_init_redis() -> None:
        calls.append("redis_init")

    def broken_observability() -> None:
        calls.append("observability")
        raise RuntimeError("observability failed")

    async def broken_close_redis() -> None:
        calls.append("redis_close")
        raise RuntimeError("redis close failed")

    async def broken_dispose() -> None:
        calls.append("engine_dispose")
        raise RuntimeError("engine dispose failed")

    monkeypatch.setattr(main_module, "configure_logging", lambda: None)
    monkeypatch.setattr(main_module, "init_redis", fake_init_redis)
    monkeypatch.setattr(main_module, "shutdown_observability", broken_observability)
    monkeypatch.setattr(main_module, "close_redis", broken_close_redis)
    monkeypatch.setattr(main_module, "dispose_engine", broken_dispose)

    async with main_module.lifespan(main_module.app):
        calls.append("serving")

    assert calls == ["redis_init", "serving", "observability", "redis_close", "engine_dispose"]
