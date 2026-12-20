"""add retention, lookup indexes and unique payment reference

Revision ID: e5b8c3f1a7d2
Revises: d4a7c2e9b6f1
Create Date: 2026-12-19 20:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b8c3f1a7d2"
down_revision: str | None = "d4a7c2e9b6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index(op.f("ix_orders_payment_reference"), table_name="orders")
    op.create_index(
        "uq_orders_payment_reference",
        "orders",
        ["payment_reference"],
        unique=True,
        postgresql_where=sa.text("payment_reference IS NOT NULL"),
    )
    op.create_index(
        "ix_orders_created_at",
        "orders",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_orders_status_created_at",
        "orders",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_idempotency_keys_created_at",
        "idempotency_keys",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_email_verification_tokens_expires_at",
        "email_verification_tokens",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_password_reset_tokens_expires_at",
        "password_reset_tokens",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_refresh_tokens_expires_at",
        "refresh_tokens",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_outbox_messages_status_created_at",
        "outbox_messages",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_payment_events_processed_at",
        "payment_events",
        ["processed_at"],
        unique=False,
    )
    op.create_index(
        "ix_carts_status_updated_at",
        "carts",
        ["status", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_carts_status_created_at",
        "carts",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_refunds_order_status",
        "refunds",
        ["order_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_webhook_endpoints_events_gin",
        "webhook_endpoints",
        ["events"],
        unique=False,
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_endpoints_events_gin", table_name="webhook_endpoints")
    op.drop_index("ix_refunds_order_status", table_name="refunds")
    op.drop_index("ix_carts_status_created_at", table_name="carts")
    op.drop_index("ix_carts_status_updated_at", table_name="carts")
    op.drop_index("ix_payment_events_processed_at", table_name="payment_events")
    op.drop_index("ix_outbox_messages_status_created_at", table_name="outbox_messages")
    op.drop_index("ix_refresh_tokens_expires_at", table_name="refresh_tokens")
    op.drop_index("ix_password_reset_tokens_expires_at", table_name="password_reset_tokens")
    op.drop_index("ix_email_verification_tokens_expires_at", table_name="email_verification_tokens")
    op.drop_index("ix_idempotency_keys_created_at", table_name="idempotency_keys")
    op.drop_index("ix_orders_status_created_at", table_name="orders")
    op.drop_index("ix_orders_created_at", table_name="orders")
    op.drop_index("uq_orders_payment_reference", table_name="orders")
    op.create_index(
        op.f("ix_orders_payment_reference"),
        "orders",
        ["payment_reference"],
        unique=False,
    )
