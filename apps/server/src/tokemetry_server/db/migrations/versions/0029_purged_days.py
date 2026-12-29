"""purged_days: which days have lost their raw events to retention (Task 80)

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-29

Rollups of such a day cannot be computed again. The day has to be recorded: a
cutoff derived from the current policy is wrong once the policy was changed, and
a day that failed its verification keeps its events although it is older.

Days purged before this migration are recognized by having derived rollups but
no final attempt events.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    purged = op.create_table(
        "purged_days",
        sa.Column("day", sa.Date(), nullable=False),
        sa.PrimaryKeyConstraint("day", name="pk_purged_days"),
    )
    bind = op.get_bind()
    status = sa.table(
        "retention_status", sa.column("category"), sa.column("total_deleted")
    )
    deleted = bind.execute(
        sa.select(status.c.total_deleted).where(status.c.category == "raw_events")
    ).scalar()
    if not deleted:
        return
    rollups = sa.table(
        "daily_rollups", sa.column("day", sa.Date()), sa.column("provenance")
    )
    events = sa.table(
        "usage_events_v2",
        sa.column("ts_started", sa.DateTime(timezone=True)),
        sa.column("event_kind"),
        sa.column("finality"),
    )
    with_events: set[date] = set()
    for started in bind.execute(
        sa.select(events.c.ts_started)
        .where(events.c.event_kind == "attempt", events.c.finality == "final")
        .distinct()
    ).scalars():
        aware: datetime = started if started.tzinfo else started.replace(tzinfo=UTC)
        with_events.add(aware.astimezone(UTC).date())
    days = set(
        bind.execute(
            sa.select(rollups.c.day).where(rollups.c.provenance == "derived").distinct()
        ).scalars()
    )
    lost = sorted(days - with_events)
    if lost:
        op.bulk_insert(purged, [{"day": day} for day in lost])


def downgrade() -> None:
    op.drop_table("purged_days")
