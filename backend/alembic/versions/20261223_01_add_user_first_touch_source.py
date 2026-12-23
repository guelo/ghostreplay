"""Add nullable users.first_touch_source.

NULL means the source is unknown. Existing accounts stay NULL: nothing recorded
where they came from, so there is nothing to backfill.

Revision ID: 20261223_01
Revises: 20261116_01
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "20261223_01"
down_revision = "20261116_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("first_touch_source", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "first_touch_source")
