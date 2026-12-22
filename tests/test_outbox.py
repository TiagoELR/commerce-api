"""Transactional outbox: enqueue, delivery, retry/dead-letter and retention."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from app.core.config import get_settings
from app.db.session import SessionFactory
from app.models.api_key import ApiKey
from app.models.audit import AuditLog
from app.models.cart import Cart
from app.models.enums import CartStatus
from app.models.idempotency import IdempotencyKey
from app.models.order import PaymentEvent
from app.models.outbox import OutboxMessage
from app.models.user import (
    EmailVerificationToken,
    PasswordResetToken,
    RefreshToken,
    User,
)
from app.repositories.outbox import FAILED, PENDING, PROCESSING, SENT, OutboxRepository
from app.services import outbox as outbox_module
from app.services.maintenance import run_cleanup
from app.services.outbox import (
    TOPIC_RECOVERY,
    TOPIC_VERIFICATION,
    dispatch_batch,
)
from app.worker import run as worker_run
from tests.helpers import API, register


@pytest.fixture
def outbox_delivery(monkeypatch):
    """Switch e-mail delivery to the outbox for the duration of a test."""
    with monkeypatch.context() as patch:
        patch.setenv("EMAIL_DELIVERY", "outbox")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _messages() -> list[OutboxMessage]:
    async with SessionFactory() as session:
        return list((await session.scalars(select(OutboxMessage))).all())


class _FakeSpan:
    def __init__(self, name: str, *, context: object, attributes: dict[str, object] | None) -> None:
        self.name = name
        self.context = context
        self.attributes: dict[str, object] = dict(attributes or {})
        self.status: object | None = None

    def __enter__(self) -> _FakeSpan:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value

    def set_status(self, status: object) -> None:
        self.status = status


class _FakeTracer:
    def __init__(self) -> None:
        self.spans: list[_FakeSpan] = []

    def start_as_current_span(
        self,
        name: str,
        *,
        context: object = None,
        attributes: dict[str, object] | None = None,
    ) -> _FakeSpan:
        span = _FakeSpan(name, context=context, attributes=attributes)
        self.spans.append(span)
        return span


async def test_outbox_enqueue_and_dispatch_propagate_traceparent(
    outbox_delivery: None, monkeypatch
) -> None:
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    reconstructed = object()
    seen: list[str | None] = []
    tracer = _FakeTracer()

    def fake_context(value: str | None) -> object:
        seen.append(value)
        return reconstructed

    async def capture(to: str, token: str) -> None:
        return None

    monkeypatch.setattr("app.repositories.outbox.current_traceparent", lambda: traceparent)
    monkeypatch.setattr("app.services.outbox.trace_context_from_traceparent", fake_context)
    monkeypatch.setattr(outbox_module.trace, "get_tracer", lambda _name: tracer)
    monkeypatch.setattr("app.services.outbox.send_verification_email", capture)

    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        await repo.enqueue(
            topic=TOPIC_VERIFICATION,
            payload={"to": "trace@example.com", "token": "t0ken"},
        )
        await session.commit()

    assert await dispatch_batch() == 1

    [message] = await _messages()
    assert message.traceparent == traceparent
    assert seen == [traceparent]
    assert [span.name for span in tracer.spans] == ["outbox.dispatch_batch", "outbox.deliver"]
    batch, deliver = tracer.spans
    assert batch.context is None
    assert batch.attributes["outbox.claimed"] == 1
    assert batch.attributes["outbox.sent"] == 1
    assert batch.attributes["outbox.failed"] == 0
    assert deliver.context is reconstructed
    assert deliver.attributes["outbox.message_id"] == str(message.id)
    assert deliver.attributes["outbox.topic"] == TOPIC_VERIFICATION
    assert deliver.attributes["outbox.attempt"] == 1
    assert deliver.attributes["outbox.result"] == "sent"
    assert "outbox.duration_ms" in deliver.attributes


async def test_outbox_failed_delivery_marks_span_error(outbox_delivery: None, monkeypatch) -> None:
    tracer = _FakeTracer()
    monkeypatch.setattr(outbox_module.trace, "get_tracer", lambda _name: tracer)

    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        await repo.enqueue(
            topic=TOPIC_VERIFICATION,
            payload={"to": "missing-token@example.com"},
        )
        await session.commit()

    assert await dispatch_batch() == 1

    deliver = tracer.spans[1]
    assert deliver.attributes["outbox.result"] == "retry"
    assert deliver.attributes["outbox.error_type"] == "ValueError"
    assert deliver.status is not None


async def test_registration_enqueues_and_worker_delivers(
    client: AsyncClient, outbox_delivery: None, monkeypatch
) -> None:
    sent: dict[str, str] = {}

    async def capture(to: str, token: str) -> None:
        sent["to"] = to
        sent["token"] = token

    monkeypatch.setattr("app.services.outbox.send_verification_email", capture)

    await register(client)
    messages = await _messages()
    assert len(messages) == 1
    assert messages[0].topic == TOPIC_VERIFICATION
    assert messages[0].status == PENDING
    assert sent == {}  # nothing is sent inside the request

    assert await dispatch_batch() == 1

    messages = await _messages()
    assert messages[0].status == SENT
    assert messages[0].attempts == 1
    assert messages[0].processed_at is not None
    assert sent["to"] == "customer@example.com"

    response = await client.post(f"{API}/auth/verify-email", json={"token": sent["token"]})
    assert response.status_code == 200


async def test_outbox_retries_then_dead_letters(outbox_delivery: None, monkeypatch) -> None:
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        await repo.enqueue(
            topic=TOPIC_VERIFICATION,
            payload={"to": "retry@example.com", "token": "t0ken"},
        )
        await session.commit()
        message_id = (await session.scalars(select(OutboxMessage.id))).one()

    async def boom(_to: str, _token: str) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr("app.services.outbox.send_verification_email", boom)

    assert await dispatch_batch() == 1
    [message] = await _messages()
    assert message.status == PENDING
    assert message.attempts == 1
    assert message.available_at > datetime.now(UTC)
    assert "smtp down" in (message.last_error or "")

    # Make the message due again with a one-retry budget left.
    async with SessionFactory() as session:
        await session.execute(
            update(OutboxMessage)
            .where(OutboxMessage.id == message_id)
            .values(max_attempts=2, available_at=datetime.now(UTC))
        )
        await session.commit()

    assert await dispatch_batch() == 1
    [message] = await _messages()
    assert message.status == FAILED
    assert message.attempts == 2
    assert message.processed_at is not None

    # A dead-lettered message is never claimed again.
    assert await dispatch_batch() == 0


async def test_outbox_retries_incomplete_payload(outbox_delivery: None) -> None:
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        await repo.enqueue(
            topic=TOPIC_VERIFICATION,
            payload={"to": "missing-token@example.com"},
        )
        await session.commit()

    assert await dispatch_batch() == 1
    [message] = await _messages()
    assert message.status == PENDING
    assert message.attempts == 1
    assert "incomplete" in (message.last_error or "")
    assert message.processed_at is None


async def test_outbox_retries_unknown_topic(outbox_delivery: None) -> None:
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        await repo.enqueue(
            topic="email.unknown",
            payload={"to": "unknown@example.com", "token": "t0ken"},
        )
        await session.commit()

    assert await dispatch_batch() == 1
    [message] = await _messages()
    assert message.status == PENDING
    assert message.attempts == 1
    assert "unknown outbox topic" in (message.last_error or "")


async def test_password_reset_outbox_message_is_delivered(
    outbox_delivery: None, monkeypatch
) -> None:
    sent: dict[str, str] = {}

    async def capture(to: str, token: str) -> None:
        sent["to"] = to
        sent["token"] = token

    monkeypatch.setattr("app.services.outbox.send_password_reset_email", capture)
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        await repo.enqueue(
            topic=TOPIC_RECOVERY,
            payload={"to": "reset@example.com", "token": "reset-token"},
        )
        await session.commit()

    assert await dispatch_batch() == 1
    [message] = await _messages()
    assert message.status == SENT
    assert message.attempts == 1
    assert sent == {"to": "reset@example.com", "token": "reset-token"}


async def test_stale_processing_messages_are_requeued(outbox_delivery: None) -> None:
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        message = await repo.enqueue(
            topic=TOPIC_VERIFICATION,
            payload={"to": "stale@example.com", "token": "t"},
        )
        await session.commit()
        message.status = "processing"
        message.available_at = datetime.now(UTC) - timedelta(hours=1)
        await session.commit()
        message_id = message.id

    assert await dispatch_batch() == 1
    async with SessionFactory() as session:
        refreshed = await session.get(OutboxMessage, message_id)
    assert refreshed is not None
    assert refreshed.status == SENT


async def test_expired_lease_is_reclaimed_without_doubling_timeout(
    outbox_delivery: None,
) -> None:
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        message = await repo.enqueue(
            topic=TOPIC_VERIFICATION,
            payload={"to": "expired-lease@example.com", "token": "t"},
        )
        await session.commit()
        message.status = PROCESSING
        message.attempts = 1
        # Lease expired one second ago: the old cutoff subtracted the visibility
        # timeout again and would wait almost 2x the configured timeout.
        message.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        message_id = message.id

    assert await dispatch_batch() == 1
    async with SessionFactory() as session:
        refreshed = await session.get(OutboxMessage, message_id)
    assert refreshed is not None
    assert refreshed.status == SENT
    assert refreshed.attempts == 2


async def test_stale_processing_message_with_exhausted_attempts_dead_letters() -> None:
    async with SessionFactory() as session:
        repo = OutboxRepository(session)
        message = await repo.enqueue(
            topic=TOPIC_VERIFICATION,
            payload={"to": "poison@example.com", "token": "t"},
            max_attempts=2,
        )
        await session.commit()
        message.status = PROCESSING
        message.attempts = 2
        message.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        message_id = message.id

    assert await dispatch_batch() == 0
    async with SessionFactory() as session:
        stale = await session.get(OutboxMessage, message_id)
    assert stale is not None
    assert stale.status == FAILED
    assert stale.processed_at is not None
    assert stale.last_error == "worker lease expired after max attempts"
    assert await dispatch_batch() == 0


async def test_cleanup_prunes_old_rows(outbox_delivery: None) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=60)

    async with SessionFactory() as session:
        user = User(
            email="cleanup@example.com",
            hashed_password="x",
            full_name="Cleanup",
        )
        session.add(user)
        await session.flush()
        session.add_all(
            [
                EmailVerificationToken(
                    user_id=user.id,
                    token_hash="a" * 64,
                    expires_at=now - timedelta(days=30),
                ),
                PasswordResetToken(
                    user_id=user.id,
                    token_hash="b" * 64,
                    expires_at=now - timedelta(days=30),
                ),
                RefreshToken(
                    user_id=user.id,
                    token_hash="c" * 64,
                    family_id=uuid.uuid4(),
                    expires_at=now - timedelta(days=30),
                ),
                IdempotencyKey(
                    user_id=user.id,
                    key="old-key",
                    request_hash="d" * 64,
                    created_at=old,
                ),
                OutboxMessage(
                    topic=TOPIC_VERIFICATION,
                    payload={},
                    status=SENT,
                    created_at=old,
                ),
                OutboxMessage(
                    topic=TOPIC_VERIFICATION,
                    payload={},
                    status=PENDING,
                    created_at=old,
                ),
                PaymentEvent(
                    provider="fake",
                    event_id="evt_old",
                    payload={},
                    processed_at=now - timedelta(days=120),
                ),
                PaymentEvent(
                    provider="fake",
                    event_id="evt_fresh",
                    payload={},
                    processed_at=now - timedelta(days=1),
                ),
                AuditLog(
                    actor_id=user.id,
                    action="old.action",
                    resource_type="order",
                    details={},
                    created_at=now - timedelta(days=400),
                ),
                AuditLog(
                    actor_id=user.id,
                    action="fresh.action",
                    resource_type="order",
                    details={},
                    created_at=now - timedelta(days=1),
                ),
                ApiKey(
                    user_id=user.id,
                    name="expired",
                    prefix="cmk_test_expired",
                    key_hash="e" * 64,
                    scopes=[],
                    expires_at=now - timedelta(days=200),
                ),
                ApiKey(
                    user_id=user.id,
                    name="revoked",
                    prefix="cmk_test_revoked",
                    key_hash="f" * 64,
                    scopes=[],
                    expires_at=now + timedelta(days=90),
                    revoked_at=now - timedelta(days=200),
                ),
                ApiKey(
                    user_id=user.id,
                    name="fresh",
                    prefix="cmk_test_fresh",
                    key_hash="a" * 63 + "1",
                    scopes=[],
                    expires_at=now + timedelta(days=90),
                ),
                Cart(
                    user_id=user.id,
                    status=CartStatus.ACTIVE,
                    created_at=old,
                    updated_at=old,
                ),
            ]
        )
        await session.commit()

    summary = await run_cleanup(now=now)
    assert summary == {
        "email_verification_tokens": 1,
        "password_reset_tokens": 1,
        "refresh_tokens": 1,
        "payment_events": 1,
        "audit_logs": 1,
        "api_keys": 2,
        "idempotency_keys": 1,
        "outbox_messages": 1,
        "carts_abandoned": 1,
        "empty_carts_deleted": 1,
    }

    async with SessionFactory() as session:
        remaining_outbox = list((await session.scalars(select(OutboxMessage))).all())
        remaining_carts = list((await session.scalars(select(Cart))).all())
        remaining_events = list((await session.scalars(select(PaymentEvent))).all())
        remaining_audit = list((await session.scalars(select(AuditLog))).all())
        remaining_keys = list((await session.scalars(select(ApiKey))).all())
    assert [m.status for m in remaining_outbox] == [PENDING]
    assert remaining_carts == []
    assert [event.event_id for event in remaining_events] == ["evt_fresh"]
    assert [log.action for log in remaining_audit] == ["fresh.action"]
    assert [key.name for key in remaining_keys] == ["fresh"]


async def test_cleanup_keeps_fresh_rows() -> None:
    summary = await run_cleanup()
    assert summary == {
        "email_verification_tokens": 0,
        "password_reset_tokens": 0,
        "refresh_tokens": 0,
        "payment_events": 0,
        "audit_logs": 0,
        "api_keys": 0,
        "idempotency_keys": 0,
        "outbox_messages": 0,
        "carts_abandoned": 0,
        "empty_carts_deleted": 0,
    }


async def test_cleanup_deletes_in_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=60)
    monkeypatch.setattr(get_settings(), "cleanup_batch_size", 1)
    async with SessionFactory() as session:
        user = User(
            email="batched-cleanup@example.com",
            hashed_password="x",
            full_name="Batched Cleanup",
        )
        session.add(user)
        await session.flush()
        session.add_all(
            [
                IdempotencyKey(
                    user_id=user.id,
                    key=f"old-key-{index}",
                    request_hash=f"{index}" * 64,
                    created_at=old,
                )
                for index in range(3)
            ]
        )
        await session.commit()

    summary = await run_cleanup(now=now)
    assert summary["idempotency_keys"] == 3
    async with SessionFactory() as session:
        remaining = list((await session.scalars(select(IdempotencyKey))).all())
    assert remaining == []


async def test_worker_once_drains_and_exits(monkeypatch) -> None:
    calls: list[int] = []

    async def fake_dispatch() -> int:
        calls.append(1)
        return 0

    async def noop() -> None:
        return None

    monkeypatch.setattr("app.worker.dispatch_batch", fake_dispatch)
    monkeypatch.setattr("app.worker.dispose_engine", noop)

    await worker_run(once=True)
    assert calls == [1]


async def test_password_reset_uses_outbox(
    client: AsyncClient, outbox_delivery: None, monkeypatch
) -> None:
    async def unexpected(_to: str, _token: str) -> None:
        raise AssertionError("sync sender must not be used in outbox mode")

    monkeypatch.setattr("app.services.auth.send_password_reset_email", unexpected)

    await register(client)
    response = await client.post(
        f"{API}/auth/forgot-password", json={"email": "customer@example.com"}
    )
    assert response.status_code == 202

    topics = [m.topic for m in await _messages()]
    assert topics.count(TOPIC_RECOVERY) == 1
