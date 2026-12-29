"""Asynchronous cost worker: price events out of the ingest path (FR-COST-009).

Ingest never computes cost, so ingest latency is independent of pricing
(NFR-PERF-005) and a cost failure never rejects usage (NFR-REL-007). This sweep
finds final attempt events in ``usage_events_v2`` that lack an active
``computed_costs`` row and prices them through :class:`CostEngineV2`, giving
eventual cost coverage after ingest bursts and after a worker restart. The
application runs it on a background loop (like the alert engine); it is also the
unit that a repricing job calls per event.

Costing also settles an event's billing mode, which is part of the rollup grain,
so the sweep recomputes the rollups of the days it priced. v2 ingest leaves new
events to it: this is where they reach the rollups.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC
from itertools import batched

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.projects import DEFAULT_ROOTS

from tokemetry_server.db import models
from tokemetry_server.services.cost_v2 import CostEngineV2
from tokemetry_server.services.ledger_lock import lock_ledger
from tokemetry_server.services.pricing_v2 import current_pricing_version
from tokemetry_server.services.rollups import refresh_rollups_for_days


async def billable_units_for(
    session: AsyncSession, provider: str, event_id: str
) -> dict[str, float]:
    """Load an event's non-token billable units as a quantity map."""
    rows = await session.execute(
        select(models.BillableUnit).where(
            models.BillableUnit.provider == provider,
            models.BillableUnit.event_id == event_id,
        )
    )
    return {unit.unit_type: float(unit.quantity) for unit in rows.scalars()}


async def _billable_units(
    session: AsyncSession, rows: Sequence[models.UsageEventV2]
) -> dict[tuple[str, str], dict[str, float]]:
    """The non-token billable units of a batch, by event."""
    unit = models.BillableUnit
    found: dict[tuple[str, str], dict[str, float]] = {}
    for chunk in batched(rows, 500):
        keys = [(row.provider, row.event_id) for row in chunk]
        for item in await session.scalars(
            select(unit).where(tuple_(unit.provider, unit.event_id).in_(keys))
        ):
            key = (item.provider, item.event_id)
            found.setdefault(key, {})[item.unit_type] = float(item.quantity)
    return found


async def sweep_uncosted_costs(
    session: AsyncSession,
    batch_size: int = 500,
    billing_mode_overrides: Mapping[str, str] | None = None,
    roots: Sequence[str] = DEFAULT_ROOTS,
) -> int:
    """Price up to ``batch_size`` final attempts lacking an active cost; return count.

    ``billing_mode_overrides`` are the account-level machine -> billing_mode
    overrides passed through to the cost engine (D-007). ``roots`` are the
    project root markers for the rollups of the priced days.
    """
    event = models.UsageEventV2
    cost = models.ComputedCost
    active_cost = (
        select(cost.id)
        .where(
            cost.provider == event.provider,
            cost.event_id == event.event_id,
            cost.active.is_(True),
        )
        .exists()
    )
    uncosted = select(event).where(
        event.event_kind == "attempt", event.finality == "final", ~active_cost
    )
    found = (await session.scalars(uncosted.limit(batch_size))).all()
    if not found:
        return 0

    engine = CostEngineV2(session, billing_mode_overrides=billing_mode_overrides)
    # The rates take the most queries. They are looked up before the lock, so
    # that uploads wait only for the short part after it (Task 84).
    await engine.warm(found, await _billable_units(session, found))
    keys = [(row.provider, row.event_id) for row in found]
    await lock_ledger(session)
    await engine.refresh()
    # Once more: an upload or a repricing may have come first.
    rows = [
        row
        for chunk in batched(keys, 500)
        for row in await session.scalars(
            uncosted.where(tuple_(event.provider, event.event_id).in_(chunk)),
            execution_options={"populate_existing": True},
        )
    ]
    version = await current_pricing_version(session)
    units = await _billable_units(session, rows)
    await engine.preload(rows)
    with session.no_autoflush:
        for row in rows:
            billable = units.get((row.provider, row.event_id), {})
            await engine.compute_and_record_row(row, billable, version)
    await session.flush()
    days = {
        (r.ts_started if r.ts_started.tzinfo else r.ts_started.replace(tzinfo=UTC)).date()
        for r in rows
    }
    await refresh_rollups_for_days(
        session, session.get_bind().dialect.name, days, roots, settled=True
    )
    # What was found, or a sweep that lost a race would look like the last one.
    return len(found)
