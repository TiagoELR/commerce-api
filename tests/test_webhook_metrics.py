"""Webhook delivery metrics: outcomes, latency and outbox backlog gauges."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
from httpx import AsyncClient
from prometheus_client import generate_latest
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import update

from app.db.session import SessionFactory
from app.models.outbox import OutboxMessage
from app.repositories.outbox import OutboxRepository
from app.services.outbox import TOPIC_WEBHOOK, dispatch_batch
from tests.helpers import auth_headers, register_and_login
from tests.test_webhooks import MockWebhookServer, create_endpoint


def _sample(name: str, **labels: str) -> float:
    """Read a Prometheus sample, returning 0 when the series does not exist yet."""
    for family in text_string_to_metric_families(generate_latest().decode()):
        for sample in family.samples:
            if sample.name == name and all(sample.labels.get(k) == v for k, v in labels.items()):
                return sample.value
    return 0.0


async def _enqueue_webhook(
    endpoint_id: str,
    event: str = "order.created",
    *,
    max_attempts: int = 5,
    delay_seconds: int = 0,
) -> uuid.UUID:
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        message = await repo.enqueue(
            topic=TOPIC_WEBHOOK,
            payload={
                "endpoint_id": endpoint_id,
                "event_id": str(uuid.uuid4()),
                "event": event,
                "occurred_at": datetime.now(UTC).isoformat(),
                "data": {"number": "ORD-METRICS", "total": "100.00"},
            },
            max_attempts=max_attempts,
        )
        await session.flush()
        message_id = message.id
        if delay_seconds:
            message.available_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)
        await session.commit()
    return message_id


async def test_webhook_delivery_metrics_record_success_and_backlog(
    client: AsyncClient, outbox: dict[str, str], monkeypatch
) -> None:
    tokens = await register_and_login(client, outbox, "metrics@example.com")
    endpoint = await create_endpoint(client, auth_headers(tokens))
    await _enqueue_webhook(endpoint["id"], "order.created")
    # A future message keeps the backlog gauge non-zero after the batch.
    await _enqueue_webhook(endpoint["id"], "order.paid", delay_seconds=3600)

    server = MockWebhookServer()
    server.install(monkeypatch)
    sent_before = _sample("commerce_webhook_deliveries_total", event="order.created", result="sent")
    duration_before = _sample(
        "commerce_webhook_delivery_duration_seconds_count", event="order.created"
    )

    assert await dispatch_batch() == 1

    assert len(server.requests) == 1
    assert _sample("commerce_webhook_deliveries_total", event="order.created", result="sent") == (
        sent_before + 1
    )
    assert _sample("commerce_webhook_delivery_duration_seconds_count", event="order.created") == (
        duration_before + 1
    )
    assert _sample("commerce_outbox_backlog", status="pending") == 1
    assert _sample("commerce_outbox_backlog", status="failed") == 0


async def test_webhook_delivery_metrics_record_retry_and_dead_letter(
    client: AsyncClient, outbox: dict[str, str], db, monkeypatch
) -> None:
    tokens = await register_and_login(client, outbox, "metrics-retry@example.com")
    endpoint = await create_endpoint(client, auth_headers(tokens))
    message_id = await _enqueue_webhook(endpoint["id"], "order.paid", max_attempts=2)

    server = MockWebhookServer()
    server.responses = [503, httpx.ConnectError("connection refused")]
    server.install(monkeypatch)
    retry_before = _sample("commerce_webhook_deliveries_total", event="order.paid", result="retry")

    assert await dispatch_batch() == 1
    assert _sample("commerce_webhook_deliveries_total", event="order.paid", result="retry") == (
        retry_before + 1
    )
    assert _sample("commerce_outbox_backlog", status="pending") == 1

    # Make the message due again; the second failure exhausts the retry budget.
    await db.execute(
        update(OutboxMessage)
        .where(OutboxMessage.id == message_id)
        .values(available_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db.commit()
    failed_before = _sample(
        "commerce_webhook_deliveries_total", event="order.paid", result="failed"
    )

    assert await dispatch_batch() == 1
    assert _sample("commerce_webhook_deliveries_total", event="order.paid", result="failed") == (
        failed_before + 1
    )
    assert _sample("commerce_outbox_backlog", status="failed") == 1
    assert _sample("commerce_outbox_backlog", status="pending") == 0


async def test_webhook_delivery_metrics_record_skipped_inactive_endpoint(
    client: AsyncClient, outbox: dict[str, str], monkeypatch
) -> None:
    tokens = await register_and_login(client, outbox, "metrics-skip@example.com")
    endpoint = await create_endpoint(client, auth_headers(tokens), active=False)
    await _enqueue_webhook(endpoint["id"], "order.cancelled")

    server = MockWebhookServer()
    server.install(monkeypatch)
    skipped_before = _sample(
        "commerce_webhook_deliveries_total", event="order.cancelled", result="skipped"
    )

    assert await dispatch_batch() == 1

    assert server.requests == []
    assert _sample(
        "commerce_webhook_deliveries_total", event="order.cancelled", result="skipped"
    ) == (skipped_before + 1)
    assert _sample("commerce_outbox_backlog", status="pending") == 0
