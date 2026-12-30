"""Subscriptions with their periods, and sources that can be put away (Task 85)

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-30

One price for all subscriptions and all times could not say what was paid.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Create ``subscriptions`` and add ``sources.archived``."""
    op.create_table(
        "subscriptions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("provider", sa.String(50), nullable=False, index=True),
        sa.Column("plan", sa.String(100), nullable=False),
        sa.Column("price_monthly_usd", sa.Numeric(10, 2), nullable=True),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.Column("machines", _JSON, nullable=True),
        sa.Column("account", sa.String(100), nullable=True),
        sa.Column("detected", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("dismissed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "plan_sightings",
        sa.Column("provider", sa.String(50), primary_key=True),
        sa.Column("machine", sa.String(200), primary_key=True),
        sa.Column("account", sa.String(100), primary_key=True),
        sa.Column("label", sa.String(100), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.add_column(
        "sources", sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false())
    )


def downgrade() -> None:
    """Drop them again."""
    op.drop_column("sources", "archived")
    op.drop_table("plan_sightings")
    op.drop_table("subscriptions")
