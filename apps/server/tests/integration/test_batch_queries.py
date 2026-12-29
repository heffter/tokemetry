"""A batch costs a few queries, not some for each event (Task 84).

On a small server the first upload of a computer with a long history took hours,
and pricing it kept the database locked for the uploads.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from conftest import make_v1_event
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.models import UsageEvent
from tokemetry_core.usage_v2 import SourceRef, SourceType, UsageEventV2
from tokemetry_server.api.schemas import MachineInfo
from tokemetry_server.db import models
from tokemetry_server.services.cost_v2 import CostEngineV2
from tokemetry_server.services.cost_worker import sweep_uncosted_costs
from tokemetry_server.services.ingest import IngestService
from tokemetry_server.services.ingest_v2 import IngestV2Service

_TS = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
_BATCH = 300


@contextmanager
def _statements(session: AsyncSession, *kinds: str) -> Iterator[list[str]]:
    """The statements of these kinds that run inside the block."""
    bind: Any = session.bind
    seen: list[str] = []

    def note(*args: Any) -> None:
        if args[2].lstrip().upper().startswith(kinds):
            seen.append(args[2])

    sa.event.listen(bind.sync_engine, "before_cursor_execute", note)
    yield seen
    sa.event.remove(bind.sync_engine, "before_cursor_execute", note)


def _events(output_tokens: int = 5) -> list[UsageEvent]:
    return [
        UsageEvent(
            event_id=f"e{n}", provider="anthropic", native_model="claude-sonnet-4-5",
            ts=_TS, machine="box", input_tokens=n, output_tokens=output_tokens,
        )
        for n in range(_BATCH)
    ]


async def _upload(session: AsyncSession, events: list[UsageEvent]) -> None:
    service = IngestService(session, session.get_bind().dialect.name)
    await service.ingest_events(MachineInfo(name="box"), events)
    await session.commit()


async def test_an_upload_is_looked_up_and_stored_at_once(async_session: AsyncSession) -> None:
    with _statements(async_session, "SELECT", "INSERT", "UPDATE", "DELETE") as seen:
        await _upload(async_session, _events())
    assert len(seen) < 40

    # The same events again, and then with more output.
    async_session.expunge_all()
    with _statements(async_session, "SELECT") as seen:
        await _upload(async_session, _events())
    assert len(seen) < 40
    await _upload(async_session, _events(output_tokens=9))
    count, output = (
        await async_session.execute(
            sa.select(sa.func.count(), sa.func.sum(models.UsageEventV2.output_tokens))
        )
    ).one()
    assert (count, output) == (_BATCH, 9 * _BATCH)


async def test_one_id_twice_in_a_batch_is_one_event(async_session: AsyncSession) -> None:
    """The second report must see the first, which is not in the database yet."""
    def report(sequence: int, finality: str, output_tokens: int) -> UsageEventV2:
        return UsageEventV2.model_validate(
            {
                "schema_version": 2, "event_id": "twice", "event_kind": "attempt",
                "finality": finality, "sequence": sequence, "provider": "openai",
                "native_model": "gpt-5", "ts_started": _TS, "output_tokens": output_tokens,
                "source": SourceRef(type=SourceType.SDK, name="s", version="1"),
            }
        )

    result = await IngestV2Service(async_session).ingest(
        [report(0, "snapshot", 1), report(1, "final", 7), report(1, "final", 7)]
    )
    await async_session.commit()

    assert (result.accepted, result.updated, result.duplicate) == (1, 1, 1)
    stored = (await async_session.scalars(sa.select(models.UsageEventV2))).one()
    assert (stored.finality, stored.output_tokens) == ("final", 7)
    assert await async_session.scalar(
        sa.select(sa.func.count()).select_from(models.UsageEventRevision)
    ) == 1


async def _priced_model(session: AsyncSession) -> None:
    session.add(
        models.RateCard(
            provider="anthropic", native_model="claude-sonnet-4-5", unit_type="output_token",
            effective_from=date(2026, 1, 1), currency="USD", mode="realtime",
            unit_price=Decimal("0.01"), source="default", priority=0, override=False,
            created_at=_TS,
        )
    )
    session.add_all(
        make_v1_event(
            provider="anthropic", event_id=f"e{n}", model="claude-sonnet-4-5", ts=_TS,
            output_tokens=n,
        )
        for n in range(_BATCH)
    )
    session.add(
        models.BillableUnit(
            provider="anthropic", event_id="e3", unit_type="web_search", quantity=Decimal(2)
        )
    )
    await session.commit()


async def test_pricing_reads_first_and_locks_late(async_session: AsyncSession) -> None:
    await _priced_model(async_session)
    with _statements(async_session, "SELECT", "INSERT INTO COMPUTED", "UPDATE", "DELETE") as seen:
        assert await sweep_uncosted_costs(async_session, _BATCH) == _BATCH
    await async_session.commit()

    kinds = [statement.split()[0].upper() for statement in seen]
    assert kinds.count("SELECT") < 30
    # The lock is the first write. The rates are known by then.
    locked = next(n for n, kind in enumerate(kinds) if kind != "SELECT")
    assert not [s for s in seen[locked:] if "unit_price" in s and s.startswith("SELECT")]
    assert kinds[locked:].count("SELECT") < 15

    rows = await async_session.scalars(sa.select(models.ComputedCost))
    costs = {row.event_id: row for row in rows}
    assert costs["e7"].amount == Decimal("0.07")
    # The units of an event reach that event, and no other.
    assert costs["e3"].cost_status == "partial"
    assert [e for e, row in costs.items() if row.cost_status == "partial"] == ["e3"]


async def test_an_older_cost_of_the_same_version_is_used_again(
    async_session: AsyncSession,
) -> None:
    """Its row is inactive, and a second one of that version is not allowed."""
    await _priced_model(async_session)
    await sweep_uncosted_costs(async_session, _BATCH)
    await async_session.execute(sa.update(models.ComputedCost).values(active=False, amount=99))
    await async_session.commit()
    async_session.expunge_all()

    assert await sweep_uncosted_costs(async_session, _BATCH) == _BATCH
    await async_session.commit()
    rows = list(await async_session.scalars(sa.select(models.ComputedCost)))
    assert len(rows) == _BATCH
    assert all(row.active for row in rows)
    assert Decimal(99) not in {row.amount for row in rows}


async def test_rows_read_ahead_do_not_leave_two_active_costs(async_session: AsyncSession) -> None:
    await _priced_model(async_session)
    await sweep_uncosted_costs(async_session, _BATCH)
    await async_session.commit()
    rows = list(await async_session.scalars(sa.select(models.UsageEventV2)))
    engine = CostEngineV2(async_session)
    await engine.preload(rows)
    for row in rows:
        await engine.compute_and_record_row(row, {}, "2")
    await async_session.commit()

    cost = models.ComputedCost
    active = sa.select(cost.pricing_version).where(cost.active.is_(True))
    assert list(await async_session.scalars(active)) == ["2"] * _BATCH
