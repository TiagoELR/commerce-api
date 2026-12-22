"""Outgoing webhook endpoints: management, event enqueueing and signed delivery."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import structlog

from app.core.config import get_settings
from app.core.errors import AppError, NotFoundError
from app.core.observability import annotate_current_span
from app.db.session import SessionFactory
from app.db.uow import UnitOfWork
from app.models.enums import WebhookEventType
from app.models.outbox import OutboxMessage
from app.models.user import User
from app.models.webhook import WebhookEndpoint
from app.schemas.webhook import WebhookEndpointCreate, WebhookEndpointUpdate
from app.services import audit as audit_service
from app.services.outbox import TOPIC_WEBHOOK
from app.version import __version__

logger = structlog.get_logger(__name__)

SECRET_PREFIX = "whsec_"  # noqa: S105 - public prefix, not a secret value


class WebhookDeliveryError(RuntimeError):
    """Raised when an outgoing webhook delivery attempt fails."""


def _invalid_url(message: str) -> AppError:
    return AppError("INVALID_WEBHOOK_URL", message, status_code=400)


def _is_blocked_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def validate_webhook_url(url: str) -> str:
    """Validate scheme/host and block SSRF-prone local/private literals by default."""
    candidate = url.strip()
    if any(character.isspace() or ord(character) < 0x20 for character in candidate):
        raise _invalid_url("Webhook URL must not contain whitespace or control characters")
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError as exc:
        raise _invalid_url("Webhook URL is invalid") from exc
    if parsed.scheme not in {"http", "https"}:
        raise _invalid_url("Webhook URL must use http or https")
    settings = get_settings()
    if settings.is_production and parsed.scheme != "https":
        raise _invalid_url("Webhook URL must use https in production")
    if not parsed.hostname:
        raise _invalid_url("Webhook URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise _invalid_url("Webhook URL must not include credentials")
    if port is not None and not 1 <= port <= 65535:
        raise _invalid_url("Webhook URL port is invalid")
    if not settings.webhook_allow_private_networks:
        host = parsed.hostname.lower().rstrip(".")
        if host == "localhost" or host.endswith(".localhost"):
            raise _invalid_url("Webhook URL must not target localhost")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if _is_blocked_address(address):
                raise _invalid_url("Webhook URL must not target private or reserved addresses")
    return candidate


async def _resolve_host(host: str, port: int) -> list[str]:
    """Resolve a hostname to every address (monkeypatched in tests)."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for _family, _type, _proto, _canonname, sockaddr in infos:
        address = str(sockaddr[0])
        if address not in addresses:
            addresses.append(address)
    return addresses


@dataclass(frozen=True)
class WebhookTarget:
    """Validated URL pinned to one resolved IP while preserving Host/SNI."""

    original_url: str
    connect_url: str
    hostname: str
    host_header: str
    scheme: str
    ip: str


async def resolve_webhook_target(url: str) -> WebhookTarget:
    """Resolve DNS, reject private targets across every answer and pin one IP."""
    candidate = validate_webhook_url(url)
    parsed = urlsplit(candidate)
    hostname = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    settings = get_settings()
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            addresses = await _resolve_host(hostname, port)
        except OSError as exc:
            raise _invalid_url("Webhook URL host could not be resolved") from exc
    else:
        addresses = [str(literal)]
    if not addresses:
        raise _invalid_url("Webhook URL host could not be resolved")
    validated: list[str] = []
    for raw_address in addresses:
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise _invalid_url("Webhook URL host resolved to an invalid address") from exc
        if not settings.webhook_allow_private_networks and _is_blocked_address(address):
            raise _invalid_url("Webhook URL must not resolve to private or reserved addresses")
        validated.append(str(address))
    pinned = validated[0]
    pinned_host = f"[{pinned}]" if ":" in pinned else pinned
    explicit_port = f":{parsed.port}" if parsed.port is not None else ""
    connect_url = urlunsplit(
        (
            parsed.scheme,
            f"{pinned_host}{explicit_port}",
            parsed.path or "/",
            parsed.query,
            "",
        )
    )
    return WebhookTarget(
        original_url=candidate,
        connect_url=connect_url,
        hostname=hostname,
        host_header=parsed.netloc,
        scheme=parsed.scheme,
        ip=pinned,
    )


async def validate_webhook_url_async(url: str) -> str:
    """Validate URL syntax and DNS answers (blocking private/rebound targets)."""
    target = await resolve_webhook_target(url)
    return target.original_url


def _generate_secret() -> str:
    return f"{SECRET_PREFIX}{secrets.token_urlsafe(32)}"


def _sorted_events(events: list[WebhookEventType]) -> list[str]:
    return [event.value for event in sorted(set(events), key=lambda item: item.value)]


async def _owned_endpoint(uow: UnitOfWork, user: User, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    record = await uow.webhook_endpoints.get_for_user(endpoint_id, user.id)
    if record is None:
        raise NotFoundError("WEBHOOK_ENDPOINT_NOT_FOUND", "Webhook endpoint not found")
    return record


async def create_webhook_endpoint(
    uow: UnitOfWork,
    user: User,
    data: WebhookEndpointCreate,
    *,
    ip_address: str | None = None,
) -> tuple[WebhookEndpoint, str]:
    url = await validate_webhook_url_async(data.url)
    secret = _generate_secret()
    events = _sorted_events(data.events)
    record = WebhookEndpoint(
        user_id=user.id,
        name=data.name,
        url=url,
        events=events,
        secret=secret,
        active=data.active,
    )
    uow.webhook_endpoints.add(record)
    await uow.flush()
    audit_service.record(
        uow,
        actor_id=user.id,
        action="webhook_endpoint.created",
        resource_type="webhook_endpoint",
        resource_id=record.id,
        ip_address=ip_address,
        details={
            "name": record.name,
            "url": record.url,
            "events": events,
            "active": record.active,
        },
    )
    await uow.commit()
    return record, secret


async def list_webhook_endpoints(uow: UnitOfWork, user: User) -> list[WebhookEndpoint]:
    return await uow.webhook_endpoints.list_for_user(user.id)


async def update_webhook_endpoint(
    uow: UnitOfWork,
    user: User,
    endpoint_id: uuid.UUID,
    data: WebhookEndpointUpdate,
    *,
    ip_address: str | None = None,
) -> WebhookEndpoint:
    record = await _owned_endpoint(uow, user, endpoint_id)
    changed: list[str] = []
    if data.name is not None and data.name != record.name:
        record.name = data.name
        changed.append("name")
    if data.url is not None:
        url = await validate_webhook_url_async(data.url)
        if url != record.url:
            record.url = url
            changed.append("url")
    if data.events is not None:
        events = _sorted_events(data.events)
        if events != list(record.events or []):
            record.events = events
            changed.append("events")
    if data.active is not None and data.active != record.active:
        record.active = data.active
        changed.append("active")
    if changed:
        # Assign explicitly so the updated_at value is known in Python after commit
        # (server-side onupdate expires the attribute and would trigger lazy I/O).
        record.updated_at = datetime.now(UTC)
        audit_service.record(
            uow,
            actor_id=user.id,
            action="webhook_endpoint.updated",
            resource_type="webhook_endpoint",
            resource_id=record.id,
            ip_address=ip_address,
            details={
                "fields": changed,
                "name": record.name,
                "url": record.url,
                "events": list(record.events or []),
                "active": record.active,
            },
        )
    await uow.commit()
    return record


async def delete_webhook_endpoint(
    uow: UnitOfWork,
    user: User,
    endpoint_id: uuid.UUID,
    *,
    ip_address: str | None = None,
) -> None:
    record = await _owned_endpoint(uow, user, endpoint_id)
    details = {
        "name": record.name,
        "url": record.url,
        "events": list(record.events or []),
    }
    await uow.webhook_endpoints.delete(record)
    audit_service.record(
        uow,
        actor_id=user.id,
        action="webhook_endpoint.deleted",
        resource_type="webhook_endpoint",
        resource_id=record.id,
        ip_address=ip_address,
        details=details,
    )
    await uow.commit()


async def rotate_webhook_secret(
    uow: UnitOfWork,
    user: User,
    endpoint_id: uuid.UUID,
    *,
    ip_address: str | None = None,
) -> tuple[WebhookEndpoint, str]:
    record = await _owned_endpoint(uow, user, endpoint_id)
    secret = _generate_secret()
    record.secret = secret
    record.updated_at = datetime.now(UTC)
    audit_service.record(
        uow,
        actor_id=user.id,
        action="webhook_endpoint.secret_rotated",
        resource_type="webhook_endpoint",
        resource_id=record.id,
        ip_address=ip_address,
        details={"name": record.name, "url": record.url},
    )
    await uow.commit()
    return record, secret


async def emit_event(
    uow: UnitOfWork,
    *,
    user_id: uuid.UUID,
    event: WebhookEventType,
    data: dict[str, Any],
) -> int:
    """Enqueue one outbox delivery per active endpoint subscribed to ``event``.

    Caller controls the transaction and commits (no commit here), so domain
    changes and outgoing events are atomic.
    """
    endpoints = await uow.webhook_endpoints.list_active_for_event(user_id, event.value)
    if not endpoints:
        return 0
    occurred_at = datetime.now(UTC)
    max_attempts = get_settings().webhook_max_attempts
    for endpoint in endpoints:
        await uow.outbox.enqueue(
            topic=TOPIC_WEBHOOK,
            payload={
                "endpoint_id": str(endpoint.id),
                "event_id": str(uuid.uuid4()),
                "event": event.value,
                "occurred_at": occurred_at.isoformat(),
                "data": data,
            },
            max_attempts=max_attempts,
        )
    return len(endpoints)


def sign_webhook_payload(secret: str, timestamp: int, body: bytes) -> str:
    """HMAC-SHA256 over ``<timestamp>.<raw body>`` in the ``sha256=`` format."""
    signed = f"{timestamp}.".encode() + body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _build_http_client(timeout: float) -> httpx.AsyncClient:
    # Redirects are not followed: target URLs are validated before sending.
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False)


async def _load_delivery_target(endpoint_id: str) -> tuple[str, str] | None:
    try:
        parsed_id = uuid.UUID(endpoint_id)
    except ValueError:
        return None
    async with SessionFactory() as session:
        endpoint = await session.get(WebhookEndpoint, parsed_id)
        if endpoint is None or not endpoint.active:
            return None
        return endpoint.url, endpoint.secret


async def deliver_webhook(message: OutboxMessage) -> str:
    """Deliver one signed webhook message.

    Returns ``"sent"`` on success or ``"skipped"`` when the endpoint is no
    longer active; raises on retryable failures.
    """
    payload = message.payload or {}
    endpoint_id = str(payload.get("endpoint_id", ""))
    event = str(payload.get("event", ""))
    event_id = str(payload.get("event_id", ""))
    if not endpoint_id or not event or not event_id:
        raise ValueError(f"outbox payload for {message.topic} is incomplete")
    annotate_current_span(**{"webhook.event": event, "webhook.endpoint_id": endpoint_id})

    target = await _load_delivery_target(endpoint_id)
    if target is None:
        logger.info(
            "webhook_delivery_skipped",
            message_id=str(message.id),
            endpoint_id=endpoint_id,
            reason="endpoint_inactive_or_missing",
        )
        return "skipped"
    url, secret = target

    envelope = {
        "id": event_id,
        "event": event,
        "created_at": str(payload.get("occurred_at", "")),
        "api_version": "v1",
        "data": payload.get("data") or {},
    }
    body = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    timestamp = int(time.time())
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"commerce-api-webhook/{__version__}",
        "X-Webhook-Id": event_id,
        "X-Webhook-Event": event,
        "X-Webhook-Timestamp": str(timestamp),
        "X-Webhook-Signature": sign_webhook_payload(secret, timestamp, body),
    }
    timeout = get_settings().webhook_timeout_seconds
    try:
        pinned = await resolve_webhook_target(url)
    except AppError as exc:
        raise WebhookDeliveryError(f"webhook target rejected: {exc.code}") from exc
    delivery_headers = {**headers, "Host": pinned.host_header}
    extensions = {"sni_hostname": pinned.hostname} if pinned.scheme == "https" else None
    try:
        async with _build_http_client(timeout) as client:
            response = await client.post(
                pinned.connect_url,
                content=body,
                headers=delivery_headers,
                extensions=extensions,
            )
    except httpx.HTTPError as exc:
        raise WebhookDeliveryError(f"webhook request failed: {exc}") from exc
    if not 200 <= response.status_code < 300:
        raise WebhookDeliveryError(f"webhook endpoint returned HTTP {response.status_code}")
    return "sent"
