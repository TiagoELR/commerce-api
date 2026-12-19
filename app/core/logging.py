"""Structured logging configuration with sensitive-data redaction."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

from app.core.config import get_settings
from app.core.observability import add_trace_context

REDACTED = "[REDACTED]"  # noqa: S105 - literal marker, not a secret

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "current_password",
        "new_password",
        "hashed_password",
        "secret",
        "secret_key",
        "token",
        "access_token",
        "refresh_token",
        "token_hash",
        "authorization",
        "api_key",
        "apikey",
        "x-api-key",
        "cookie",
        "set-cookie",
        "credential",
        "credentials",
        "otp",
        "mfa_code",
        "mfa_secret",
        "body",
    }
)
_SENSITIVE_KEY_PARTS = ("password", "secret", "token", "authorization", "api_key", "api-key")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:token|secret|password|otp|code)=)[^&\s\"'#]+")
_KEY_PREFIX_RE = re.compile(r"\b(whsec_|cmk_(?:live|test)_)[A-Za-z0-9_\-]+")
_SECRET_PAIR_RE = re.compile(
    r"(?i)((?:token|password|secret|otp|api[_-]?key)\s*[:=]\s*['\"]?)([^\s,'\"}&]+)"
)


def _redact_string(value: str) -> str:
    value = _BEARER_RE.sub(r"\1 [REDACTED]", value)
    value = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", value)
    value = _KEY_PREFIX_RE.sub(lambda match: f"{match.group(1)}[REDACTED]", value)
    value = _SECRET_PAIR_RE.sub(r"\1[REDACTED]", value)
    return value


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_KEYS or any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def _sanitize_value(value: Any, *, key: str | None = None) -> Any:
    if key is not None and _is_sensitive_key(key):
        return None if value is None else REDACTED
    if isinstance(value, dict):
        return {
            str(item_key): _sanitize_value(item_value, key=str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(item) for item in value)
    if isinstance(value, str):
        return _redact_string(value)
    return value


def redact_sensitive_data(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> dict[str, Any]:
    """Structlog processor masking credentials, tokens and e-mail links in logs."""
    return {str(key): _sanitize_value(value, key=str(key)) for key, value in event_dict.items()}


def configure_logging() -> None:
    settings = get_settings()
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        add_trace_context,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_sensitive_data,
    ]
    renderer: structlog.types.Processor
    if settings.environment in {"production", "staging"}:
        # Structured JSON logs are consumed by Promtail/Loki and carry
        # trace_id/span_id for log-to-trace correlation.
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())

    structlog.configure(
        processors=[*shared_processors, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping().get(settings.log_level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(message)s",
        stream=sys.stdout,
        force=True,
    )
    for noisy in ("uvicorn.access", "sqlalchemy.engine.Engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
