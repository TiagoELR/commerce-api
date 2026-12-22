"""add traceparent to outbox messages

Revision ID: a9c4e7f2b6d1
Revises: e5b8c3f1a7d2
Create Date: 2026-12-22 18:30:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9c4e7f2b6d1"
down_revision: str | None = "e5b8c3f1a7d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "outbox_messages",
        sa.Column("traceparent", sa.String(length=55), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("outbox_messages", "traceparent")
