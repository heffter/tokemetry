"""usage_events_v2.source_ids: every source that reported a row (OQ-001)

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-11

When two sources report the same ``(provider, event_id)`` -- an LLM gateway and
the transcript collector both keyed by the provider request id -- the revision
engine merges them into one row (``services/source_merge.py``). ``source_ids``
records the id of every contributing source so the row's provenance is
auditable; ``source_id`` stays the source of the primary report.

Existing rows need no backfill: a NULL ``source_ids`` means the row was reported
by ``source_id`` alone, and every reader and the merge path treat it that way.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

#: Cross-dialect JSON column: JSONB on Postgres, JSON elsewhere (mirrors 0006).
_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Add the nullable ``usage_events_v2.source_ids`` JSON array column."""
    op.add_column("usage_events_v2", sa.Column("source_ids", _JSON, nullable=True))


def downgrade() -> None:
    """Drop the ``usage_events_v2.source_ids`` column."""
    op.drop_column("usage_events_v2", "source_ids")
