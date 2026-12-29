"""Integration tests for the time-based analytics engines."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from conftest import make_v1_event
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_server.db import models
from tokemetry_server.services import analytics
from tokemetry_server.services.computed_costs import record_cost

_NOW = datetime(2026, 7, 9, 16, 30, 0, tzinfo=UTC)


async def _add_event(
    session: AsyncSession,
    event_id: str,
    ts: datetime,
    tokens: int,
    cost: Decimal | None = None,
) -> None:
    session.add(
        make_v1_event(
            provider="anthropic",
            event_id=event_id,
            ts=ts,
            model="claude-opus-4-5",
            machine="box-1",
            input_tokens=tokens,
            cost_usd=cost,
            provenance="local_estimate",
        )
    )


async def _add_snapshot(
    session: AsyncSession,
    ts: datetime,
    utilization: float,
    window_kind: str = "five_hour",
    resets_at: datetime | None = None,
    provider: str = "anthropic",
) -> None:
    session.add(
        models.LimitSnapshot(
            provider=provider,
            machine="box-1",
            ts=ts,
            window_kind=window_kind,
            utilization_pct=utilization,
            resets_at=resets_at,
            provenance="official",
        )
    )


async def test_current_limits_returns_latest(async_session: AsyncSession) -> None:
    await _add_snapshot(async_session, _NOW - timedelta(minutes=30), 10.0)
    await _add_snapshot(async_session, _NOW, 25.0)
    await _add_snapshot(async_session, _NOW, 5.0, window_kind="seven_day")
    await async_session.commit()

    limits = await analytics.current_limits(async_session)

    by_kind = {limit.window_kind: limit for limit in limits}
    assert float(by_kind["five_hour"].utilization_pct) == 25.0
    assert set(by_kind) == {"five_hour", "seven_day"}


async def test_current_limits_drops_windows_older_than_their_period(
    async_session: AsyncSession,
) -> None:
    # Anthropic stopped reporting five_hour: its last reading is 5 days old.
    await _add_snapshot(async_session, _NOW - timedelta(days=5), 37.0)
    await _add_snapshot(async_session, _NOW - timedelta(days=1), 41.0, window_kind="seven_day")
    await _add_snapshot(
        async_session, _NOW - timedelta(days=30), 9.0, window_kind="requests_per_minute"
    )
    await async_session.commit()

    kinds = {s.window_kind for s in await analytics.current_limits(async_session, _NOW)}
    # five_hour is past its 5 h period; seven_day is within 7 d; unknown kinds stay.
    assert kinds == {"seven_day", "requests_per_minute"}
    # A reading just inside the period is still current.
    await _add_snapshot(async_session, _NOW - timedelta(hours=4, minutes=59), 12.0)
    await async_session.commit()
    kinds = {s.window_kind for s in await analytics.current_limits(async_session, _NOW)}
    assert "five_hour" in kinds
    # Without now (history callers), nothing is filtered.
    assert len(await analytics.current_limits(async_session)) == 3


async def test_token_burn_rate(async_session: AsyncSession) -> None:
    await _add_event(async_session, "e1", _NOW - timedelta(minutes=10), 600)
    await _add_event(async_session, "e2", _NOW - timedelta(minutes=5), 600)
    await _add_event(async_session, "old", _NOW - timedelta(hours=3), 99999)
    await async_session.commit()

    rate = await analytics.token_burn_rate(async_session, now=_NOW, window_minutes=60)

    assert rate == 1200 / 60  # only the two recent events, over 60 minutes


async def test_blocks_anchored_to_reset(async_session: AsyncSession) -> None:
    anchor_reset = datetime(2026, 7, 9, 15, 0, 0, tzinfo=UTC)
    await _add_snapshot(async_session, _NOW, 50.0, resets_at=anchor_reset)
    # Two events in the same minute of block 0, one in the prior block.
    await _add_event(async_session, "a", datetime(2026, 7, 9, 16, 0, 0, tzinfo=UTC), 100)
    await _add_event(async_session, "b", datetime(2026, 7, 9, 16, 0, 30, tzinfo=UTC), 200)
    await _add_event(async_session, "c", datetime(2026, 7, 9, 14, 0, 0, tzinfo=UTC), 50)
    await async_session.commit()

    blocks = await analytics.blocks(
        async_session, _NOW - timedelta(hours=8), _NOW + timedelta(hours=1)
    )

    assert len(blocks) == 2
    latest = blocks[-1]
    assert latest.start == anchor_reset
    assert latest.total_tokens == 300
    assert latest.peak_tokens_per_min == 300  # both events in the same minute
    assert latest.end_utilization_pct == 50.0


async def _rising(
    session: AsyncSession, provider: str, window: str, now_pct: float, per_hour: float,
    resets_in_hours: float,
) -> None:
    """Readings of the last hour, one every ten minutes."""
    for minutes in range(60, -1, -10):
        await _add_snapshot(
            session, _NOW - timedelta(minutes=minutes), now_pct - per_hour * minutes / 60,
            window_kind=window, resets_at=_NOW + timedelta(hours=resets_in_hours),
            provider=provider,
        )


async def test_forecast_names_the_window_that_runs_out_first_of_any_provider(
    async_session: AsyncSession,
) -> None:
    await _rising(async_session, "anthropic", "five_hour", 70, 10, resets_in_hours=4)  # 3 h left
    await _rising(async_session, "openai", "primary", 80, 20, resets_in_hours=2)  # 1 h left
    await _rising(async_session, "zai", "prompt_5h", 90, 5, resets_in_hours=1)  # resets first
    # Refills every minute; running out of it says nothing about the plan.
    await _rising(async_session, "openai", "tokens_per_minute", 99, 50, resets_in_hours=9)
    await async_session.commit()

    forecasts = await analytics.forecast_exhaustions(async_session, _NOW)

    assert [(f.stream.provider, f.stream.window_kind) for f in forecasts] == [
        ("openai", "primary"), ("anthropic", "five_hour"),
    ]
    assert forecasts[0].predicted_exhaustion_at == _NOW + timedelta(hours=1)


async def test_forecast_needs_more_than_one_step_of_a_percentage(
    async_session: AsyncSession,
) -> None:
    reset = _NOW + timedelta(days=3)
    for minutes, pct in ((5, 40.0), (0, 41.0)):
        await _add_snapshot(
            async_session, _NOW - timedelta(minutes=minutes), pct, "seven_day", reset
        )
    await async_session.commit()
    assert await analytics.forecast_exhaustions(async_session, _NOW) == []


async def test_history_keeps_two_providers_with_the_same_window_apart(
    async_session: AsyncSession,
) -> None:
    await _add_snapshot(async_session, _NOW, 10.0, "primary", provider="openai")
    await _add_snapshot(async_session, _NOW, 90.0, "primary", provider="acme")
    await async_session.commit()

    start = _NOW - timedelta(hours=1)
    rows = await analytics.limits_history(async_session, "primary", start, _NOW, "openai")
    assert [float(r.utilization_pct) for r in rows] == [10.0]
    assert len(await analytics.limits_history(async_session, "primary", start, _NOW)) == 2


async def test_zai_reading_older_than_its_window_is_dropped(async_session: AsyncSession) -> None:
    old = _NOW - timedelta(hours=6)
    await _add_snapshot(async_session, old, 58.0, "prompt_5h", provider="zai")
    await async_session.commit()
    assert await analytics.current_limits(async_session, _NOW) == []


async def test_blocks_report_both_kinds_of_cost_and_no_stale_utilization(
    async_session: AsyncSession,
) -> None:
    await _add_snapshot(async_session, _NOW - timedelta(days=2), 37.0)
    for event_id in ("api", "plan"):
        await _add_event(async_session, event_id, _NOW, 100)
    await async_session.commit()
    await record_cost(
        async_session, "anthropic", "api", amount=Decimal("0.25"), cost_status="priced",
        pricing_version="v1",
    )
    await record_cost(
        async_session, "anthropic", "plan", amount=None, cost_status="priced",
        pricing_version="v1", billing_mode="subscription",
        subscription_equivalent_amount=Decimal("2"),
    )
    await async_session.commit()

    (block,) = await analytics.blocks(async_session, _NOW - timedelta(hours=1), _NOW)

    assert (block.actual_spend_usd, block.subscription_value_usd) == (
        Decimal("0.25"), Decimal("2"),
    )
    assert block.end_utilization_pct is None  # the reading is two days old
