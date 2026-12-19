"""add auth hardening columns

Revision ID: d4a7c2e9b6f1
Revises: 7c4f1e2a9b3d
Create Date: 2026-12-19 18:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "d4a7c2e9b6f1"
down_revision: str | None = "7c4f1e2a9b3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("mfa_last_used_step", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column(
            "session_version",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "session_version")
    op.drop_column("users", "mfa_last_used_step")
