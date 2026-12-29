"""Two writers at the same moment must not lose or double usage (Task 84).

Each of them reads a batch and decides by it. The first one here has written and
not committed when the second begins; what the second read before that must not
count.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from conftest import POSTGRES_TEST_URL_ENV, _reset_postgres_schema, async_postgres_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tokemetry_core.models import Provenance, UsageEvent
from tokemetry_core.usage_v2 import (
    EventKind,
    Finality,
    LimitSnapshotV2,
    SourceRef,
    SourceType,
    UsageEventV2,
)
from tokemetry_server.api.schemas import MachineInfo
from tokemetry_server.config import Settings
from tokemetry_server.db import models
from tokemetry_server.db.migrate import upgrade_to_head
from tokemetry_server.db.session import create_engine, create_session_factory
from tokemetry_server.services.admin_deletion import (
    DeletionCriteria,
    DeletionDigestMismatchError,
    execute_deletion,
    preview_deletion,
)
from tokemetry_server.services.billing_mode import settle_overrides
from tokemetry_server.services.cost_worker import sweep_uncosted_costs
from tokemetry_server.services.ingest import IngestService
from tokemetry_server.services.ingest_v2 import IngestV2Service
from tokemetry_server.services.ingest_v2_meta import MetaIngestV2Service
from tokemetry_server.services.ledger_lock import lock_ledger
from tokemetry_server.services.repricing import reprice

_TS = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
_IDS = [f"e{n}" for n in range(5)]
Factory = async_sessionmaker[AsyncSession]
Work = Callable[[AsyncSession], Awaitable[object]]


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def factory(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Factory]:
    """Sessions as the server has them, on either database."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'turns.db'}"
    if request.param == "postgres":
        sync_url = os.environ.get(POSTGRES_TEST_URL_ENV)
        if not sync_url:
            pytest.skip(f"{POSTGRES_TEST_URL_ENV} not set")
        _reset_postgres_schema(sync_url)
        url = async_postgres_url(sync_url)
    settings = Settings(database_url=url)
    await asyncio.to_thread(upgrade_to_head, settings.sync_database_url)
    engine = create_engine(settings)
    yield create_session_factory(engine)
    await engine.dispose()


async def _at_once(factory: Factory, first: Work, second: Work) -> None:
    """Begin ``second`` while ``first`` is done but not committed."""

    async def run_second() -> None:
        async with factory() as session:
            await second(session)
            await session.commit()

    async with factory() as session:
        await first(session)
        await session.flush()
        waiting = asyncio.create_task(run_second())
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await session.commit()
    await waiting


async def _do(factory: Factory, work: Work) -> None:
    async with factory() as session:
        await work(session)
        await session.commit()


def _collector(output_tokens: int) -> Work:
    events = [
        UsageEvent(
            event_id=event_id, provider="anthropic", native_model="claude-sonnet-4-5",
            ts=_TS, machine="box", output_tokens=output_tokens,
        )
        for event_id in _IDS
    ]

    async def work(session: AsyncSession) -> object:
        service = IngestService(session, session.get_bind().dialect.name)
        return await service.ingest_events(MachineInfo(name="box"), events)

    return work


def _gateway(output_tokens: int) -> Work:
    events = [
        UsageEventV2(
            schema_version=2, event_id=event_id,
            event_kind=EventKind.ATTEMPT, finality=Finality.FINAL,
            sequence=0, provider="anthropic", native_model="claude-sonnet-4-5",
            ts_started=_TS, output_tokens=output_tokens,
            source=SourceRef(type=SourceType.GATEWAY, name="gw", version="1"),
        )
        for event_id in _IDS
    ]

    async def work(session: AsyncSession) -> object:
        return await IngestV2Service(session).ingest(events)

    return work


async def _sweep(session: AsyncSession) -> object:
    return await sweep_uncosted_costs(session, 100)


async def _outputs(factory: Factory) -> list[int]:
    async with factory() as session:
        return list(await session.scalars(sa.select(models.UsageEventV2.output_tokens)))


async def _active_costs(factory: Factory) -> list[tuple[str, Decimal | None]]:
    cost = models.ComputedCost
    async with factory() as session:
        rows = await session.execute(
            sa.select(cost.billing_mode, cost.amount).where(cost.active.is_(True))
        )
        return [(row[0], row[1]) for row in rows]


async def _price(session: AsyncSession) -> object:
    session.add(
        models.RateCard(
            provider="anthropic", native_model="claude-sonnet-4-5", unit_type="output_token",
            effective_from=date(2026, 1, 1), currency="USD", mode="realtime",
            unit_price=Decimal("0.01"), source="default", priority=0, override=False,
            created_at=_TS,
        )
    )
    return None


async def test_two_sources_report_new_events_at_once(factory: Factory) -> None:
    await _at_once(factory, _collector(50), _gateway(5))
    assert await _outputs(factory) == [50] * len(_IDS)


async def test_the_larger_count_stays_whoever_is_later(factory: Factory) -> None:
    await _do(factory, _gateway(1))
    await _at_once(factory, _collector(50), _gateway(5))
    assert await _outputs(factory) == [50] * len(_IDS)


async def test_a_sweep_during_a_repricing_does_not_double_costs(factory: Factory) -> None:
    await _do(factory, _price)
    await _do(factory, _collector(10))

    async def again(session: AsyncSession) -> object:
        return await reprice(session, None, _TS - timedelta(days=1), _TS + timedelta(days=1))

    await _at_once(factory, again, _sweep)
    assert await _active_costs(factory) == [("api_billed", Decimal("0.10"))] * len(_IDS)
    async with factory() as session:
        total = await session.scalar(sa.select(sa.func.sum(models.DailyRollup.output_tokens)))
    assert total == 10 * len(_IDS)


async def test_a_sweep_prices_what_an_upload_has_just_changed(factory: Factory) -> None:
    await _do(factory, _price)
    await _do(factory, _collector(10))
    await _at_once(factory, _collector(99), _sweep)
    assert await _active_costs(factory) == [("api_billed", Decimal("0.99"))] * len(_IDS)


async def test_a_plan_that_becomes_known_during_a_sweep_counts(factory: Factory) -> None:
    await _do(factory, _price)
    await _do(factory, _collector(10))

    async def limits(session: AsyncSession) -> object:
        snapshot = LimitSnapshotV2(
            schema_version=2,
            provider="anthropic", machine="box", ts=_TS,
            window_kind="five_hour", utilization_pct=3,
            provenance=Provenance.OFFICIAL,
            source=SourceRef(type=SourceType.COLLECTOR, name="collector", version="1"),
        )
        return await MetaIngestV2Service(
            session, session.get_bind().dialect.name
        ).ingest_limits([snapshot])

    await _at_once(factory, limits, _sweep)
    assert await _active_costs(factory) == [("subscription", None)] * len(_IDS)


async def test_a_retry_in_a_later_batch_joins_its_request(factory: Factory) -> None:
    """The stored attempt has another kind of time than the new one."""
    def attempt(event_id: str, minute: int) -> Work:
        event = UsageEventV2(
            schema_version=2, event_id=event_id,
            event_kind=EventKind.ATTEMPT, finality=Finality.FINAL,
            sequence=0, provider="openai", native_model="gpt-5", logical_request_id="L",
            ts_started=_TS + timedelta(minutes=minute), output_tokens=1, success=True,
            source=SourceRef(type=SourceType.GATEWAY, name="gw", version="1"),
        )

        async def work(session: AsyncSession) -> object:
            return await IngestV2Service(session).ingest([event])

        return work

    for number in (1, 0, 2):
        await _do(factory, attempt(f"a{number}", number))
    async with factory() as session:
        request = (await session.scalars(sa.select(models.LogicalRequest))).one()
    assert (request.attempt_count, request.winning_attempt_id) == (3, "a2")


async def test_a_computer_added_to_the_overrides_is_booked_again(factory: Factory) -> None:
    await _do(factory, _price)
    await _do(factory, _collector(10))
    await _do(factory, _sweep)
    assert await _active_costs(factory) == [("api_billed", Decimal("0.10"))] * len(_IDS)

    overrides = {"box": "subscription", "other": "subscription"}
    async with factory() as session:
        assert await settle_overrides(session, overrides) == len(_IDS)
        await sweep_uncosted_costs(session, 100, overrides)
        await session.commit()
    assert await _active_costs(factory) == [("subscription", None)] * len(_IDS)
    # The next start finds nothing to do, and without a setting nothing changes.
    async with factory() as session:
        assert await settle_overrides(session, overrides) == 0
        assert await settle_overrides(session, {}) == 0


async def test_a_price_that_changes_during_a_sweep_is_noticed(factory: Factory) -> None:
    """The rates are looked up before the lock, and one of them is closed then."""
    await _do(factory, _price)
    await _do(factory, _collector(10))

    async def close_and_replace(session: AsyncSession) -> object:
        await lock_ledger(session)
        card = models.RateCard
        return await session.execute(sa.update(card).values(effective_to=date(2026, 1, 2)))

    await _at_once(factory, close_and_replace, _sweep)
    assert await _active_costs(factory) == [("api_billed", None)] * len(_IDS)


async def test_a_deletion_does_not_take_what_was_not_shown(factory: Factory) -> None:
    await _do(factory, _gateway(1))
    criteria = DeletionCriteria(machine="box")
    async with factory() as session:
        shown = await preview_deletion(session, criteria)

    async def delete_shown(session: AsyncSession) -> object:
        return await execute_deletion(
            session, criteria, shown.digest, None, _TS, session.get_bind().dialect.name
        )

    with pytest.raises(DeletionDigestMismatchError):
        await _at_once(factory, _collector(50), delete_shown)
    assert await _outputs(factory) == [50] * len(_IDS)
