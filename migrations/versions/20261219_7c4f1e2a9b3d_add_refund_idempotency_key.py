"""add refund idempotency key

Revision ID: 7c4f1e2a9b3d
Revises: ba305ec18fd8
Create Date: 2026-12-19 15:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "7c4f1e2a9b3d"
down_revision: str | None = "ba305ec18fd8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("refunds", sa.Column("idempotency_key", sa.String(length=120), nullable=True))
    op.create_unique_constraint(
        "uq_refunds_order_idempotency", "refunds", ["order_id", "idempotency_key"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_refunds_order_idempotency", "refunds", type_="unique")
    op.drop_column("refunds", "idempotency_key")
