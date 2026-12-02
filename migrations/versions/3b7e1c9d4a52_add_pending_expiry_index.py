"""add pending expiry index

Revision ID: 3b7e1c9d4a52
Revises: aa3da3fa3f5b
Create Date: 2026-12-02 10:12:44.508311
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "3b7e1c9d4a52"
down_revision: str | Sequence[str] | None = "aa3da3fa3f5b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        op.f("ix_orders_expires_at"),
        "orders",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_orders_expires_at"),
        table_name="orders",
        postgresql_where=sa.text("status = 'pending'"),
    )
