"""Rename the source of collector usage to ``collector`` (Task 80)

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-29

The server files everything the v1 ingest receives under one source per
computer. Its name was ``claude-code-collector``, also for the usage of other
tools. The rows are renamed instead of starting new ones: the ledger refers to
them by id, so history, billing mode, revocation, health and the state of the
stale-source alerts stay where they are.

Daily totals and the filters of alert rules hold the name itself. The totals are
renamed too and not computed again, because days whose events were purged cannot
be. Token allowlists are left alone; the server accepts both names there.

A server that already has a source of the new name for the same computer, or
totals under it, gets the two joined.

On Postgres the reference from ``sources.machine`` to ``machines`` goes away. Only
the v1 ingest registers machines, so a v2 report of a computer that had sent
nothing through v1 failed there. SQLite never enforced it.
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

_OLD = "claude-code-collector"
_NEW = "collector"
_MACHINE_FK = "fk_sources_machine_machines"
_JSON = sa.JSON(none_as_null=True).with_variant(
    postgresql.JSONB(none_as_null=True), "postgresql"
)
_TIME = sa.DateTime(timezone=True)

_SOURCES = sa.table(
    "sources",
    sa.column("id", sa.Integer()),
    sa.column("type", sa.String()),
    sa.column("name", sa.String()),
    sa.column("instance_id", sa.String()),
    sa.column("revoked", sa.Boolean()),
    sa.column("first_seen", _TIME),
    sa.column("last_seen", _TIME),
    sa.column("last_successful_ingest", _TIME),
)
_RULES = sa.table("alert_rules", sa.column("id", sa.Integer()), sa.column("config", _JSON))
_EVENTS = sa.table(
    "usage_events_v2",
    sa.column("provider", sa.String()),
    sa.column("event_id", sa.String()),
    sa.column("source_id", sa.Integer()),
    sa.column("source_ids", _JSON),
)

_GRAIN = ("day", "provider", "model", "machine", "project", "environment",
          "billing_mode", "provenance")
#: Totals that are never NULL, and money, where NULL means "no price known".
_COUNTS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_short_tokens",
           "cache_write_long_tokens", "reasoning_tokens", "total_tokens",
           "unpriced_event_count")
_MONEY = ("cost_usd", "cost_priced_usd", "cost_partial_usd", "cost_estimated_usd",
          "subscription_value_usd")
_ROLLUPS = sa.table(
    "daily_rollups",
    sa.column("id", sa.Integer()),
    sa.column("source", sa.String()),
    *(sa.column(name) for name in _GRAIN),
    *(sa.column(name, sa.BigInteger()) for name in _COUNTS),
    *(sa.column(name, sa.Numeric(20, 10)) for name in _MONEY),
)


def _join_sources(kept: sa.RowMapping, other: sa.RowMapping) -> None:
    """Move everything that refers to ``other`` to ``kept``, and drop ``other``."""
    bind = op.get_bind()
    for name in ("usage_events_v2", "limit_snapshots", "ingest_batches"):
        table = sa.table(name, sa.column("source_id", sa.Integer()))
        bind.execute(
            table.update()
            .where(table.c.source_id == other["id"])
            .values(source_id=kept["id"])
        )
    merged = bind.execute(
        sa.select(_EVENTS.c.provider, _EVENTS.c.event_id, _EVENTS.c.source_ids).where(
            _EVENTS.c.source_ids.is_not(None)
        )
    ).all()
    for provider, event_id, ids in merged:
        if other["id"] in (ids or []):
            moved = [kept["id"] if value == other["id"] else value for value in ids]
            bind.execute(
                _EVENTS.update()
                .where(_EVENTS.c.provider == provider, _EVENTS.c.event_id == event_id)
                .values(source_ids=list(dict.fromkeys(moved)))
            )

    def pick(choose: Any, column: str) -> Any:
        return choose((row[column] for row in (kept, other) if row[column]), default=None)

    bind.execute(_SOURCES.delete().where(_SOURCES.c.id == other["id"]))
    bind.execute(
        _SOURCES.update()
        .where(_SOURCES.c.id == kept["id"])
        .values(
            revoked=bool(kept["revoked"] or other["revoked"]),
            first_seen=pick(min, "first_seen"),
            last_seen=pick(max, "last_seen"),
            last_successful_ingest=pick(max, "last_successful_ingest"),
        )
    )


def _rename_sources(old: str, new: str) -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.select(_SOURCES).where(
            _SOURCES.c.type == "collector", _SOURCES.c.name.in_([old, new])
        )
    ).mappings().all()
    taken = {row["instance_id"]: row for row in rows if row["name"] == new}
    for row in rows:
        if row["name"] == old and row["instance_id"] in taken:
            _join_sources(row, taken[row["instance_id"]])
    bind.execute(
        _SOURCES.update()
        .where(_SOURCES.c.type == "collector", _SOURCES.c.name == old)
        .values(name=new)
    )


def _rename_rollups(old: str, new: str) -> None:
    bind = op.get_bind()
    before, after = _ROLLUPS.alias("before"), _ROLLUPS.alias("after")
    pairs = bind.execute(
        sa.select(before, after.c.id.label("target")).join(
            after, sa.and_(*(before.c[name] == after.c[name] for name in _GRAIN))
        ).where(before.c.source == old, after.c.source == new)
    ).mappings().all()
    for row in pairs:
        added = {name: _ROLLUPS.c[name] + row[name] for name in _COUNTS}
        added |= {
            name: sa.func.coalesce(_ROLLUPS.c[name], 0) + row[name]
            for name in _MONEY
            if row[name] is not None
        }
        bind.execute(_ROLLUPS.update().where(_ROLLUPS.c.id == row["target"]).values(added))
        bind.execute(_ROLLUPS.delete().where(_ROLLUPS.c.id == row["id"]))
    bind.execute(_ROLLUPS.update().where(_ROLLUPS.c.source == old).values(source=new))


def _rename_filters(old: str, new: str) -> None:
    bind = op.get_bind()
    for rule_id, config in bind.execute(sa.select(_RULES.c.id, _RULES.c.config)).all():
        filters = config.get("filters") if isinstance(config, dict) else None
        if not isinstance(filters, dict):
            continue
        names = filters.get("source")
        if not isinstance(names, list) or old not in names:
            continue
        renamed = list(dict.fromkeys(new if name == old else name for name in names))
        bind.execute(
            _RULES.update()
            .where(_RULES.c.id == rule_id)
            .values(config={**config, "filters": {**filters, "source": renamed}})
        )


def _rename(old: str, new: str) -> None:
    _rename_sources(old, new)
    _rename_rollups(old, new)
    _rename_filters(old, new)


def upgrade() -> None:
    _rename(_OLD, _NEW)
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint(_MACHINE_FK, "sources", type_="foreignkey")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # Not checked for the rows that are there: some name no known machine.
        op.create_foreign_key(
            _MACHINE_FK, "sources", "machines", ["machine"], ["id"],
            postgresql_not_valid=True,
        )
    _rename(_NEW, _OLD)
