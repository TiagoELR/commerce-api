"""Outgoing signed webhooks: CRUD, signing, retries, dead-letter and replay."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.outbox import OutboxMessage
from app.models.webhook import WebhookEndpoint
from app.services.outbox import TOPIC_WEBHOOK, dispatch_batch
from app.services.webhooks import validate_webhook_url
from tests.helpers import (
    API,
    PASSWORD,
    add_to_cart,
    admin_tokens,
    auth_headers,
    checkout,
    create_product,
    register_and_login,
)

ALL_EVENTS = [
    "order.created",
    "order.paid",
    "order.cancelled",
    "order.shipped",
    "order.delivered",
    "payment.succeeded",
    "payment.failed",
]
WEBHOOK_URL = "https://hooks.example.com/commerce"
PUBLIC_WEBHOOK_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def public_webhook_dns(monkeypatch):
    async def resolve(_host: str, _port: int) -> list[str]:
        return [PUBLIC_WEBHOOK_IP]

    monkeypatch.setattr("app.services.webhooks._resolve_host", resolve)


class MockWebhookServer:
    """Capture outgoing requests and queue HTTP responses or transport errors."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.responses: list[int | Exception] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item: int | Exception = self.responses.pop(0) if self.responses else 204
        if isinstance(item, Exception):
            raise item
        return httpx.Response(item, request=request)

    def install(self, monkeypatch) -> None:
        def factory(timeout: float) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(self.handle), timeout=timeout)

        monkeypatch.setattr("app.services.webhooks._build_http_client", factory)


async def create_endpoint(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    url: str = WEBHOOK_URL,
    events: list[str] | None = None,
    name: str = "Fulfillment",
    active: bool = True,
) -> dict:
    response = await client.post(
        f"{API}/users/me/webhook-endpoints",
        headers=headers,
        json={
            "name": name,
            "url": url,
            "events": events or ALL_EVENTS,
            "active": active,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def webhook_messages() -> list[OutboxMessage]:
    from app.db.session import SessionFactory

    async with SessionFactory() as session:
        rows = await session.scalars(
            select(OutboxMessage)
            .where(OutboxMessage.topic == TOPIC_WEBHOOK)
            .order_by(OutboxMessage.created_at, OutboxMessage.id)
        )
        return list(rows.all())


async def load_message(db: AsyncSession, message_id: uuid.UUID) -> OutboxMessage:
    db.expire_all()
    record = await db.get(OutboxMessage, message_id)
    assert record is not None
    return record


def _signed_payment_event(event: dict) -> tuple[bytes, str]:
    payload = json.dumps(event).encode()
    signature = hmac.new(b"test-webhook-secret", payload, hashlib.sha256).hexdigest()
    return payload, signature


async def _post_payment_event(client: AsyncClient, event: dict) -> None:
    payload, signature = _signed_payment_event(event)
    response = await client.post(
        f"{API}/webhooks/payments/fake",
        content=payload,
        headers={"X-Webhook-Signature": signature, "Content-Type": "application/json"},
    )
    assert response.status_code == 200, response.text


def _verify_signature(request: httpx.Request, secret: str) -> None:
    timestamp = int(request.headers["x-webhook-timestamp"])
    expected = (
        "sha256="
        + hmac.new(
            secret.encode("utf-8"),
            f"{timestamp}.".encode() + request.content,
            hashlib.sha256,
        ).hexdigest()
    )
    assert request.headers["x-webhook-signature"] == expected


async def test_webhook_endpoint_crud_rotation_isolation_and_audit(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    tokens = await register_and_login(client, outbox, "webhooks@example.com")
    headers = auth_headers(tokens)
    me = await client.get(f"{API}/users/me", headers=headers)
    user_id = uuid.UUID(me.json()["id"])

    created = await create_endpoint(
        client, headers, events=["order.paid", "order.created", "order.paid"]
    )
    endpoint_id = uuid.UUID(created["id"])
    secret = created["secret"]
    assert secret.startswith("whsec_")
    assert created["name"] == "Fulfillment"
    assert created["url"] == WEBHOOK_URL
    assert created["events"] == ["order.created", "order.paid"]
    assert created["active"] is True

    record = await db.scalar(select(WebhookEndpoint).where(WebhookEndpoint.id == endpoint_id))
    assert record is not None
    assert record.user_id == user_id
    assert record.secret == secret

    listed = await client.get(f"{API}/users/me/webhook-endpoints", headers=headers)
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == str(endpoint_id)
    assert "secret" not in items[0]

    audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "webhook_endpoint.created",
            AuditLog.resource_id == str(endpoint_id),
        )
    )
    assert audit is not None
    assert audit.details["events"] == ["order.created", "order.paid"]
    assert secret not in str(audit.details)

    updated = await client.patch(
        f"{API}/users/me/webhook-endpoints/{endpoint_id}",
        headers=headers,
        json={
            "name": "Orders",
            "url": "https://orders.example.com/hook",
            "events": ["order.shipped", "order.paid"],
            "active": True,
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "Orders"
    assert updated.json()["url"] == "https://orders.example.com/hook"
    assert updated.json()["events"] == ["order.paid", "order.shipped"]
    assert "secret" not in updated.json()
    update_audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "webhook_endpoint.updated",
            AuditLog.resource_id == str(endpoint_id),
        )
    )
    assert update_audit is not None
    assert set(update_audit.details["fields"]) == {"name", "url", "events"}

    rotated = await client.post(
        f"{API}/users/me/webhook-endpoints/{endpoint_id}/rotate-secret", headers=headers
    )
    assert rotated.status_code == 200, rotated.text
    new_secret = rotated.json()["secret"]
    assert new_secret.startswith("whsec_")
    assert new_secret != secret
    await db.refresh(record)
    assert record.secret == new_secret
    rotate_audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "webhook_endpoint.secret_rotated",
            AuditLog.resource_id == str(endpoint_id),
        )
    )
    assert rotate_audit is not None
    assert new_secret not in str(rotate_audit.details)

    # Another user cannot see or mutate the endpoint.
    other = auth_headers(await register_and_login(client, outbox, "other@example.com"))
    assert (await client.get(f"{API}/users/me/webhook-endpoints", headers=other)).json() == []
    for method, path, body in (
        ("PATCH", f"/users/me/webhook-endpoints/{endpoint_id}", {"name": "Hijack"}),
        ("POST", f"/users/me/webhook-endpoints/{endpoint_id}/rotate-secret", None),
        ("DELETE", f"/users/me/webhook-endpoints/{endpoint_id}", None),
    ):
        response = await client.request(method, f"{API}{path}", headers=other, json=body)
        assert response.status_code == 404
        assert response.json()["code"] == "WEBHOOK_ENDPOINT_NOT_FOUND"

    # B2B API keys cannot manage webhook endpoints (JWT-only).
    key_response = await client.post(
        f"{API}/users/me/api-keys",
        headers=headers,
        json={"name": "B2B", "scopes": ["orders:read"]},
    )
    assert key_response.status_code == 201
    raw_key = key_response.json()["key"]
    denied = await client.get(f"{API}/users/me/webhook-endpoints", headers={"X-API-Key": raw_key})
    assert denied.status_code == 401
    assert denied.json()["code"] == "NOT_AUTHENTICATED"

    deleted = await client.delete(
        f"{API}/users/me/webhook-endpoints/{endpoint_id}", headers=headers
    )
    assert deleted.status_code == 204
    assert (await client.get(f"{API}/users/me/webhook-endpoints", headers=headers)).json() == []
    delete_audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "webhook_endpoint.deleted",
            AuditLog.resource_id == str(endpoint_id),
        )
    )
    assert delete_audit is not None
    assert (
        await client.delete(f"{API}/users/me/webhook-endpoints/{endpoint_id}", headers=headers)
    ).status_code == 404


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/hook",
        "http://localhost:8080/hook",
        "http://127.0.0.1/hook",
        "http://10.0.0.5/hook",
        "http://[::1]/hook",
        "https://user:pass@example.com/hook",
        "not a url",
    ],
)
async def test_webhook_url_validation(
    client: AsyncClient, outbox: dict[str, str], url: str
) -> None:
    headers = auth_headers(await register_and_login(client, outbox, "urls@example.com"))
    response = await client.post(
        f"{API}/users/me/webhook-endpoints",
        headers=headers,
        json={"name": "Bad", "url": url, "events": ["order.created"]},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_WEBHOOK_URL"


async def test_webhook_events_validation(client: AsyncClient, outbox: dict[str, str]) -> None:
    headers = auth_headers(await register_and_login(client, outbox, "events@example.com"))
    empty = await client.post(
        f"{API}/users/me/webhook-endpoints",
        headers=headers,
        json={"name": "Empty", "url": WEBHOOK_URL, "events": []},
    )
    assert empty.status_code == 422
    unknown = await client.post(
        f"{API}/users/me/webhook-endpoints",
        headers=headers,
        json={"name": "Unknown", "url": WEBHOOK_URL, "events": ["order.exploded"]},
    )
    assert unknown.status_code == 422


def test_webhook_url_can_opt_in_to_private_networks(monkeypatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("WEBHOOK_ALLOW_PRIVATE_NETWORKS", "true")
    get_settings.cache_clear()
    try:
        assert validate_webhook_url("http://127.0.0.1:9000/hook") == "http://127.0.0.1:9000/hook"
    finally:
        get_settings.cache_clear()


async def test_webhook_private_network_opt_in_allows_creation(
    client: AsyncClient, outbox: dict[str, str], monkeypatch
) -> None:
    from app.core.config import get_settings

    headers = auth_headers(await register_and_login(client, outbox, "private-optin@example.com"))
    monkeypatch.setenv("WEBHOOK_ALLOW_PRIVATE_NETWORKS", "true")
    get_settings.cache_clear()
    try:
        created = await create_endpoint(
            client, headers, url="http://127.0.0.1:9000/hook", events=["order.created"]
        )
        assert created["url"] == "http://127.0.0.1:9000/hook"
    finally:
        get_settings.cache_clear()


async def test_webhook_url_dns_resolution_blocks_private_and_unresolved(
    client: AsyncClient, outbox: dict[str, str], monkeypatch
) -> None:
    headers = auth_headers(await register_and_login(client, outbox, "dns@example.com"))

    async def mixed_answers(_host: str, _port: int) -> list[str]:
        return [PUBLIC_WEBHOOK_IP, "10.0.0.5"]

    monkeypatch.setattr("app.services.webhooks._resolve_host", mixed_answers)
    private = await client.post(
        f"{API}/users/me/webhook-endpoints",
        headers=headers,
        json={
            "name": "Rebind",
            "url": "https://rebind.example.com/hook",
            "events": ["order.created"],
        },
    )
    assert private.status_code == 400
    assert private.json()["code"] == "INVALID_WEBHOOK_URL"

    async def empty_answers(_host: str, _port: int) -> list[str]:
        return []

    monkeypatch.setattr("app.services.webhooks._resolve_host", empty_answers)
    unresolved = await client.post(
        f"{API}/users/me/webhook-endpoints",
        headers=headers,
        json={
            "name": "Empty",
            "url": "https://empty.example.com/hook",
            "events": ["order.created"],
        },
    )
    assert unresolved.status_code == 400
    assert unresolved.json()["code"] == "INVALID_WEBHOOK_URL"

    async def dns_failure(_host: str, _port: int) -> list[str]:
        raise OSError("dns unavailable")

    monkeypatch.setattr("app.services.webhooks._resolve_host", dns_failure)
    failed = await client.post(
        f"{API}/users/me/webhook-endpoints",
        headers=headers,
        json={
            "name": "Down",
            "url": "https://down.example.com/hook",
            "events": ["order.created"],
        },
    )
    assert failed.status_code == 400
    assert failed.json()["code"] == "INVALID_WEBHOOK_URL"


async def test_order_events_are_enqueued_and_signed_delivery(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, monkeypatch
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, name="Webhook Widget", sku="WH-1", stock=5)
    customer_tokens = await register_and_login(client, outbox, "buyer@example.com")
    customer = auth_headers(customer_tokens)
    endpoint = await create_endpoint(client, customer)
    secret = endpoint["secret"]

    await add_to_cart(client, customer, product["id"], 2)
    order = await checkout(client, customer)

    messages = await webhook_messages()
    assert len(messages) == 1
    message = messages[0]
    assert message.status == "pending"
    assert message.payload["endpoint_id"] == endpoint["id"]
    assert message.payload["event"] == "order.created"
    assert message.payload["data"]["number"] == order["number"]
    assert message.payload["data"]["total"] == "200.00"
    assert secret not in json.dumps(message.payload)

    server = MockWebhookServer()
    server.install(monkeypatch)
    assert await dispatch_batch() == 1
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.method == "POST"
    # Delivery connects to the pinned IP while preserving Host and TLS SNI.
    assert str(request.url) == f"https://{PUBLIC_WEBHOOK_IP}/commerce"
    assert request.headers["host"] == "hooks.example.com"
    assert request.extensions["sni_hostname"] == "hooks.example.com"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["x-webhook-event"] == "order.created"
    assert request.headers["x-webhook-id"] == message.payload["event_id"]
    _verify_signature(request, secret)
    body = json.loads(request.content)
    assert body["id"] == message.payload["event_id"]
    assert body["event"] == "order.created"
    assert body["api_version"] == "v1"
    assert body["data"]["number"] == order["number"]
    assert body["created_at"]

    stored = await load_message(db, message.id)
    assert stored.status == "sent"
    assert stored.attempts == 1
    assert stored.processed_at is not None


async def test_webhook_delivery_revalidates_dns_against_rebinding(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, monkeypatch
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, name="Rebind", sku="RB-1", stock=5)
    customer = auth_headers(await register_and_login(client, outbox, "rebind@example.com"))
    await create_endpoint(client, customer)
    await add_to_cart(client, customer, product["id"], 1)
    await checkout(client, customer)
    [message] = await webhook_messages()

    async def rebound(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.services.webhooks._resolve_host", rebound)
    server = MockWebhookServer()
    server.install(monkeypatch)

    assert await dispatch_batch() == 1
    assert server.requests == []
    stored = await load_message(db, message.id)
    assert stored.status == "pending"
    assert "webhook target rejected" in (stored.last_error or "")
    assert "127.0.0.1" not in (stored.last_error or "")


async def test_payment_cancel_and_status_events(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, monkeypatch
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, name="Events", sku="EV-1", stock=10)
    customer_tokens = await register_and_login(client, outbox, "lifecycle@example.com")
    customer = auth_headers(customer_tokens)
    await create_endpoint(client, customer)
    server = MockWebhookServer()
    server.install(monkeypatch)

    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)
    # Drain the order.created delivery first.
    assert await dispatch_batch() == 1
    assert server.requests[0].headers["x-webhook-event"] == "order.created"

    await _post_payment_event(
        client,
        {
            "id": "evt_paid_1",
            "type": "payment.succeeded",
            "data": {"reference": order["payment_reference"], "amount": order["total"]},
        },
    )
    pending = [m.payload["event"] for m in await webhook_messages() if m.status == "pending"]
    assert set(pending) == {"order.paid", "payment.succeeded"}
    assert await dispatch_batch() == 2
    assert {r.headers["x-webhook-event"] for r in server.requests[1:3]} == {
        "order.paid",
        "payment.succeeded",
    }

    shipped = await client.patch(
        f"{API}/admin/orders/{order['id']}/status", headers=admin, json={"status": "shipped"}
    )
    assert shipped.status_code == 200, shipped.text
    delivered = await client.patch(
        f"{API}/admin/orders/{order['id']}/status", headers=admin, json={"status": "delivered"}
    )
    assert delivered.status_code == 200, delivered.text
    assert await dispatch_batch() == 2
    assert {r.headers["x-webhook-event"] for r in server.requests[3:5]} == {
        "order.shipped",
        "order.delivered",
    }

    # Failed payment cancels the order and emits order.cancelled + payment.failed.
    await add_to_cart(client, customer, product["id"], 1)
    second = await checkout(client, customer)
    assert await dispatch_batch() == 1  # order.created
    await _post_payment_event(
        client,
        {
            "id": "evt_failed_1",
            "type": "payment.failed",
            "data": {"reference": second["payment_reference"], "amount": second["total"]},
        },
    )
    pending = [m.payload["event"] for m in await webhook_messages() if m.status == "pending"]
    assert set(pending) == {"order.cancelled", "payment.failed"}
    assert await dispatch_batch() == 2

    # Customer cancellation of a pending order also emits order.cancelled.
    await add_to_cart(client, customer, product["id"], 1)
    third = await checkout(client, customer)
    assert await dispatch_batch() == 1
    cancelled = await client.post(f"{API}/orders/{third['id']}/cancel", headers=customer)
    assert cancelled.status_code == 200, cancelled.text
    pending = [m for m in await webhook_messages() if m.status == "pending"]
    assert [m.payload["event"] for m in pending] == ["order.cancelled"]


async def test_webhook_retry_backoff_dead_letter_and_admin_replay(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, monkeypatch
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, name="Retry", sku="RT-1", stock=5)
    customer = auth_headers(await register_and_login(client, outbox, "retry@example.com"))
    await create_endpoint(client, customer)
    await add_to_cart(client, customer, product["id"], 1)
    await checkout(client, customer)

    [message] = await webhook_messages()
    server = MockWebhookServer()
    server.responses = [503, httpx.ConnectError("connection refused")]
    server.install(monkeypatch)

    message_id = message.id
    assert await dispatch_batch() == 1
    message = await load_message(db, message_id)
    assert message.status == "pending"
    assert message.attempts == 1
    assert message.available_at > datetime.now(UTC)
    assert "HTTP 503" in (message.last_error or "")

    await db.execute(
        update(OutboxMessage)
        .where(OutboxMessage.id == message_id)
        .values(max_attempts=2, available_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db.commit()

    assert await dispatch_batch() == 1
    message = await load_message(db, message_id)
    assert message.status == "failed"
    assert message.attempts == 2
    assert message.processed_at is not None
    assert "webhook request failed" in (message.last_error or "")

    # Dead-lettered messages are not claimed again.
    assert await dispatch_batch() == 0
    assert len(server.requests) == 2

    listed = await client.get(
        f"{API}/admin/outbox/dead-letters", headers=admin, params={"limit": 100}
    )
    assert listed.status_code == 200
    dead_ids = {item["id"] for item in listed.json()["items"]}
    assert str(message.id) in dead_ids

    retried = await client.post(
        f"{API}/admin/outbox/dead-letters/{message_id}/retry", headers=admin
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "pending"
    assert retried.json()["attempts"] == 0
    db.expire_all()
    audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "outbox.requeued",
            AuditLog.resource_id == str(message_id),
        )
    )
    assert audit is not None
    assert audit.details == {"topic": TOPIC_WEBHOOK}

    server.responses = [204]
    assert await dispatch_batch() == 1
    message = await load_message(db, message_id)
    assert message.status == "sent"
    assert message.attempts == 1
    assert len(server.requests) == 3


async def test_inactive_endpoint_receives_no_events(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, name="Inactive", sku="IN-1", stock=5)
    customer = auth_headers(await register_and_login(client, outbox, "inactive@example.com"))
    await create_endpoint(client, customer, active=False)
    await add_to_cart(client, customer, product["id"], 1)
    await checkout(client, customer)
    assert await webhook_messages() == []


async def test_failed_domain_mutations_emit_no_webhook_events(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, name="Atomic", sku="AT-1", stock=5)
    customer = auth_headers(await register_and_login(client, outbox, "atomic@example.com"))
    await create_endpoint(client, customer)

    empty = await client.post(
        f"{API}/orders",
        headers=customer,
        json={
            "shipping_address": {
                "recipient": "Test Customer",
                "line1": "Rua A, 1",
                "city": "Sao Paulo",
                "state": "SP",
                "postal_code": "01000-000",
                "country": "BR",
            }
        },
    )
    assert empty.status_code == 409
    assert await webhook_messages() == []

    await add_to_cart(client, customer, product["id"], 1)
    order = await checkout(client, customer)
    assert len(await webhook_messages()) == 1
    tampered = await client.post(
        f"{API}/webhooks/payments/fake",
        content=json.dumps(
            {
                "id": "evt_tampered",
                "type": "payment.succeeded",
                "data": {"reference": order["payment_reference"], "amount": order["total"]},
            }
        ).encode(),
        headers={"X-Webhook-Signature": "invalid", "Content-Type": "application/json"},
    )
    assert tampered.status_code == 401
    # Only the original order.created event exists; the rejected webhook added none.
    assert len(await webhook_messages()) == 1


async def test_account_deletion_removes_endpoints_and_skips_pending_delivery(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession, monkeypatch
) -> None:
    admin = auth_headers(await admin_tokens(client, outbox, db))
    product = await create_product(client, admin, name="Delete", sku="DL-1", stock=5)
    customer_tokens = await register_and_login(client, outbox, "delete-hook@example.com")
    customer = auth_headers(customer_tokens)
    endpoint = await create_endpoint(client, customer)
    await add_to_cart(client, customer, product["id"], 1)
    await checkout(client, customer)

    deleted = await client.request(
        "DELETE", f"{API}/users/me", headers=customer, json={"password": PASSWORD}
    )
    assert deleted.status_code == 204
    remaining = await db.scalar(
        select(WebhookEndpoint).where(WebhookEndpoint.id == uuid.UUID(endpoint["id"]))
    )
    assert remaining is None

    server = MockWebhookServer()
    server.install(monkeypatch)
    assert await dispatch_batch() == 1
    assert server.requests == []
    [message] = await webhook_messages()
    assert message.status == "sent"
