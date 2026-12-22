"""Account deletion, audit trail and outbox dead-letter administration."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.outbox import OutboxMessage
from app.models.user import Address, RefreshToken, User
from tests.helpers import (
    API,
    PASSWORD,
    add_to_cart,
    admin_tokens,
    auth_headers,
    create_product,
    register_and_login,
    shipping_address,
)


async def test_account_deletion_anonymizes_and_revokes(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    email = "delete-me@example.com"
    tokens = await register_and_login(client, outbox, email)
    headers = auth_headers(tokens)
    me = await client.get(f"{API}/users/me", headers=headers)
    user_id = uuid.UUID(me.json()["id"])

    address = await client.post(
        f"{API}/addresses", headers=headers, json={**shipping_address(), "label": "Home"}
    )
    assert address.status_code == 201, address.text
    product = await create_product_simple(client, outbox, db)
    await add_to_cart(client, headers, product["id"])

    wrong = await client.request(
        "DELETE", f"{API}/users/me", headers=headers, json={"password": "wrong-password"}
    )
    assert wrong.status_code == 401

    deleted = await client.request(
        "DELETE", f"{API}/users/me", headers=headers, json={"password": PASSWORD}
    )
    assert deleted.status_code == 204

    user = await db.scalar(select(User).where(User.id == user_id))
    assert user is not None
    assert user.email.startswith("deleted+")
    assert user.full_name == "Deleted account"
    assert user.is_active is False
    assert user.mfa_enabled is False

    assert (await db.scalars(select(Address).where(Address.user_id == user.id))).all() == []
    refresh = await db.scalar(select(RefreshToken).where(RefreshToken.user_id == user.id))
    assert refresh is not None and refresh.revoked_at is not None

    log = await db.scalar(
        select(AuditLog).where(AuditLog.actor_id == user.id, AuditLog.action == "account.deleted")
    )
    assert log is not None

    relogin = await client.post(f"{API}/auth/login", json={"email": email, "password": PASSWORD})
    assert relogin.status_code == 401
    me = await client.get(f"{API}/users/me", headers=headers)
    assert me.status_code == 401


async def create_product_simple(client: AsyncClient, outbox, db) -> dict:
    admin = await admin_tokens(client, outbox, db)
    product = await create_product(
        client, auth_headers(admin), name="Delete Test", sku="DEL-1", stock=5
    )
    return product


async def test_admin_mutations_are_audited(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = await admin_tokens(client, outbox, db)
    headers = auth_headers(admin)
    product = await create_product(client, headers, name="Audited", sku="AUD-1")
    await client.patch(f"{API}/admin/products/{product['id']}", headers=headers, json={"stock": 99})
    await client.delete(f"{API}/admin/products/{product['id']}", headers=headers)

    logs = await client.get(
        f"{API}/admin/audit-logs", headers=headers, params={"resource_type": "product"}
    )
    assert logs.status_code == 200, logs.text
    actions = {item["action"] for item in logs.json()["items"]}
    assert {"product.created", "product.updated", "product.deactivated"} <= actions

    filtered = await client.get(
        f"{API}/admin/audit-logs",
        headers=headers,
        params={"action": "product.created", "resource_type": "product"},
    )
    assert filtered.json()["total"] == 1

    customer = await register_and_login(client, outbox, "not-admin@example.com")
    forbidden = await client.get(f"{API}/admin/audit-logs", headers=auth_headers(customer))
    assert forbidden.status_code == 403


async def test_admin_outbox_dead_letter_listing_and_retry(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = await admin_tokens(client, outbox, db)
    headers = auth_headers(admin)
    dead = OutboxMessage(
        topic="email.verification",
        payload={"to": "dead@example.com", "token": "x" * 32},
        status="failed",
        attempts=5,
        max_attempts=5,
        last_error="SMTP down",
        traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        available_at=datetime.now(UTC),
    )
    db.add(dead)
    await db.commit()

    listed = await client.get(f"{API}/admin/outbox/dead-letters", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == str(dead.id)
    assert (
        listed.json()["items"][0]["traceparent"]
        == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    )

    retried = await client.post(f"{API}/admin/outbox/dead-letters/{dead.id}/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "pending"
    assert retried.json()["attempts"] == 0

    again = await client.post(f"{API}/admin/outbox/dead-letters/{dead.id}/retry", headers=headers)
    assert again.status_code == 409
    assert again.json()["code"] == "OUTBOX_MESSAGE_NOT_FAILED"

    missing = await client.post(
        f"{API}/admin/outbox/dead-letters/{uuid.uuid4()}/retry", headers=headers
    )
    assert missing.status_code == 404

    unknown = OutboxMessage(
        topic="unknown.topic",
        payload={},
        status="failed",
        attempts=1,
        max_attempts=1,
        available_at=datetime.now(UTC),
    )
    db.add(unknown)
    await db.commit()
    bad_topic = await client.post(
        f"{API}/admin/outbox/dead-letters/{unknown.id}/retry", headers=headers
    )
    assert bad_topic.status_code == 400
    assert bad_topic.json()["code"] == "UNKNOWN_OUTBOX_TOPIC"


async def test_admin_outbox_retry_locks_row_and_audits_atomically(
    client: AsyncClient, outbox: dict[str, str], db: AsyncSession
) -> None:
    admin = await admin_tokens(client, outbox, db)
    headers = auth_headers(admin)
    dead = OutboxMessage(
        topic="email.verification",
        payload={"to": "race-dead@example.com", "token": "x" * 32},
        status="failed",
        attempts=5,
        max_attempts=5,
        last_error="SMTP down",
        available_at=datetime.now(UTC),
    )
    db.add(dead)
    await db.commit()
    dead_id = dead.id

    responses = await asyncio.gather(
        client.post(f"{API}/admin/outbox/dead-letters/{dead_id}/retry", headers=headers),
        client.post(f"{API}/admin/outbox/dead-letters/{dead_id}/retry", headers=headers),
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    rejected = next(r for r in responses if r.status_code == 409)
    assert rejected.json()["code"] == "OUTBOX_MESSAGE_NOT_FAILED"

    db.expire_all()
    audits = await db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action == "outbox.requeued",
            AuditLog.resource_id == str(dead_id),
        )
    )
    assert audits == 1
