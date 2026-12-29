"""Time-based analytics: current limits, burn rate, predictions, blocks.

These read from ``limit_snapshots`` (official utilization over time) and
``usage_events`` (token flow). Predictions extrapolate the recent slope of
official utilization rather than guessing an absolute token budget, so they
stay accurate for subscription plans whose limits are not published.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.normalization import SEED_PROVIDER_DESCRIPTORS

from tokemetry_server.db import models
from tokemetry_server.services.billing_mode import SUBSCRIPTION
from tokemetry_server.services.limit_forecast import LimitForecast, forecast_streams

#: Length of a usage block.
BLOCK_LENGTH = timedelta(hours=5)

#: Window kind whose resets anchor the 5-hour block grid.
_FIVE_HOUR = "five_hour"

#: Length of every window a known provider declares, by window kind.
_DECLARED_PERIOD = {
    window.kind: timedelta(seconds=window.period_seconds)
    for descriptor in SEED_PROVIDER_DESCRIPTORS
    for window in descriptor.windows
    if window.period_seconds is not None
}

#: Shorter windows (requests or tokens per minute) refill all the time: their
#: last reading is kept, and running out of one is not worth a forecast.
_SHORTEST_PLAN_WINDOW = timedelta(hours=1)

#: Reset period per window kind, used to advance a stale reset to the live
#: window, for example every 7 days for a weekly window.
_WINDOW_PERIOD = {
    kind: period for kind, period in _DECLARED_PERIOD.items() if period >= _SHORTEST_PLAN_WINDOW
}

#: Window kinds that are too short to warn about or to forecast.
SHORT_WINDOWS = frozenset(_DECLARED_PERIOD.keys() - _WINDOW_PERIOD.keys())


def _as_utc(value: datetime) -> datetime:
    """Ensure a DB datetime is timezone-aware (UTC)."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def roll_reset_forward(
    window_kind: str, resets_at: datetime | None, now: datetime
) -> tuple[datetime | None, bool]:
    """Advance a stale reset time to the current window.

    A collector snapshot can be hours old, leaving its ``resets_at`` in the
    past so a naive countdown reads "resets now". When the window's reset
    period is known, advance the reset in whole periods until it lands in the
    future and flag the result as derived so the UI can distinguish it from an
    officially reported reset. Unknown windows and future resets pass through
    unchanged.
    """
    if resets_at is None:
        return None, False
    aware = _as_utc(resets_at)
    period = _WINDOW_PERIOD.get(window_kind)
    if period is None or aware > now:
        return aware, False
    steps = int((now - aware) // period) + 1
    return aware + steps * period, True


def _now() -> datetime:
    """Current UTC time (indirected for tests)."""
    return datetime.now(UTC)


async def current_limits(
    session: AsyncSession, now: datetime | None = None
) -> list[models.LimitSnapshot]:
    """Return the most recent snapshot for each (provider, window_kind).

    With ``now``, a snapshot older than its own window period is dropped: it
    cannot describe the current window (it has reset at least once since), and
    rolling its reset forward would present an old utilization as live. This
    happens when a provider stops reporting a window, e.g. Anthropic's
    ``five_hour`` from 2026-12-12. Windows of unknown period are kept.
    """
    limit = models.LimitSnapshot
    latest = (
        select(
            limit.provider,
            limit.window_kind,
            func.max(limit.ts).label("mts"),
        )
        .group_by(limit.provider, limit.window_kind)
        .subquery()
    )
    statement = select(limit).join(
        latest,
        and_(
            limit.provider == latest.c.provider,
            limit.window_kind == latest.c.window_kind,
            limit.ts == latest.c.mts,
        ),
    )
    result = await session.execute(statement)
    snapshots = list(result.scalars())
    if now is None:
        return snapshots
    return [
        s
        for s in snapshots
        if (period := _WINDOW_PERIOD.get(s.window_kind)) is None or now - _as_utc(s.ts) <= period
    ]


async def limits_history(
    session: AsyncSession,
    window_kind: str,
    start: datetime,
    end: datetime,
    provider: str | None = None,
) -> list[models.LimitSnapshot]:
    """Return snapshots for one window kind in a time range, oldest first.

    Two providers can use the same window name; ``provider`` keeps them apart.
    """
    limit = models.LimitSnapshot
    statement = (
        select(limit)
        .where(limit.window_kind == window_kind, limit.ts >= start, limit.ts <= end)
        .order_by(limit.ts)
    )
    if provider is not None:
        statement = statement.where(limit.provider == provider)
    result = await session.execute(statement)
    return list(result.scalars())


async def token_burn_rate(
    session: AsyncSession, now: datetime | None = None, window_minutes: int = 60
) -> float:
    """Return tokens per minute over the trailing window."""
    reference = now if now is not None else _now()
    since = reference - timedelta(minutes=window_minutes)
    event = models.UsageEvent
    total = (
        event.input_tokens
        + event.output_tokens
        + event.cache_read_tokens
        + event.cache_write_short_tokens
        + event.cache_write_long_tokens
    )
    statement = select(func.coalesce(func.sum(total), 0)).where(event.ts >= since)
    result = await session.execute(statement)
    summed = int(result.scalar_one() or 0)
    return summed / window_minutes


async def forecast_exhaustions(
    session: AsyncSession, now: datetime, lookback_minutes: int = 90
) -> list[LimitForecast]:
    """Windows of any provider that will run out before they reset, soonest first.

    Extrapolates the recent readings of every limit stream. A stream needs
    enough readings (medium confidence), so that one rounding step of a weekly
    limit does not look like an emergency.
    """
    limit = models.LimitSnapshot
    statement = (
        select(limit)
        .where(
            limit.ts >= now - timedelta(minutes=lookback_minutes),
            limit.ts <= now,
            limit.window_kind.not_in(SHORT_WINDOWS),
        )
        .order_by(limit.ts)
    )
    snapshots = list((await session.execute(statement)).scalars())
    due = [
        (forecast.predicted_exhaustion_at, forecast)
        for forecast in forecast_streams(snapshots)
        if forecast.predicted_exhaustion_at is not None
        and forecast.predicted_exhaustion_at > now
        and not forecast.will_reset_first
        and forecast.confidence in ("medium", "high")
    ]
    return [forecast for _, forecast in sorted(due, key=lambda item: item[0])]


@dataclass(frozen=True)
class Block:
    """One reconstructed 5-hour usage block."""

    start: datetime
    end: datetime
    total_tokens: int
    cost_usd: Decimal | None
    peak_tokens_per_min: int
    end_utilization_pct: float | None
    #: API spend and subscription value from the computed costs, never added
    #: (D-007). ``cost_usd`` is the v1 figure, empty for v2 events.
    actual_spend_usd: Decimal | None = None
    subscription_value_usd: Decimal | None = None


async def _block_anchor(session: AsyncSession, fallback: datetime) -> datetime:
    """Return the block-grid anchor: a known five_hour reset, else fallback."""
    limit = models.LimitSnapshot
    statement = (
        select(limit.resets_at)
        .where(limit.window_kind == _FIVE_HOUR, limit.resets_at.is_not(None))
        .order_by(limit.ts.desc())
        .limit(1)
    )
    result = await session.execute(statement)
    reset = result.scalar_one_or_none()
    return _as_utc(reset) if reset is not None else fallback


async def blocks(session: AsyncSession, start: datetime, end: datetime) -> list[Block]:
    """Reconstruct 5-hour usage blocks over a time range.

    A block is five hours of usage of all providers together. Blocks are aligned
    to the most recent official ``five_hour`` reset time when a provider reports
    one, otherwise to the first event in range. Each block reports token/cost
    totals, the peak per-minute token burn, and, for the last one, the
    utilization of that ``five_hour`` limit while its reading is still current.
    """
    event = models.UsageEvent
    computed = models.ComputedCost
    total = (
        event.input_tokens
        + event.output_tokens
        + event.cache_read_tokens
        + event.cache_write_short_tokens
        + event.cache_write_long_tokens
    )
    rows = (
        await session.execute(
            select(
                event.ts, total, event.cost_usd, computed.billing_mode,
                computed.amount, computed.subscription_equivalent_amount,
            )
            .join(
                computed,
                and_(
                    computed.provider == event.provider,
                    computed.event_id == event.event_id,
                    computed.active.is_(True),
                ),
                isouter=True,
            )
            .where(event.ts >= start, event.ts <= end)
            .order_by(event.ts)
        )
    ).all()
    if not rows:
        return []

    anchor = await _block_anchor(session, _as_utc(rows[0][0]))
    buckets: dict[int, list[tuple[datetime, int, Decimal | None]]] = {}
    spend: dict[int, Decimal] = {}
    value: dict[int, Decimal] = {}
    for ts, tokens, cost, billing_mode, amount, equivalent in rows:
        aware = _as_utc(ts)
        index = int((aware - anchor) // BLOCK_LENGTH)
        buckets.setdefault(index, []).append((aware, int(tokens or 0), cost))
        if billing_mode == SUBSCRIPTION:
            if equivalent is not None:
                value[index] = value.get(index, Decimal("0")) + equivalent
        elif amount is not None:
            spend[index] = spend.get(index, Decimal("0")) + amount

    five_hour = await current_limits(session, end)
    end_utilization = next(
        (float(s.utilization_pct) for s in five_hour if s.window_kind == _FIVE_HOUR),
        None,
    )

    result: list[Block] = []
    for index in sorted(buckets):
        block_start = anchor + index * BLOCK_LENGTH
        block_end = block_start + BLOCK_LENGTH
        entries = buckets[index]
        total_tokens = sum(tokens for _, tokens, _ in entries)
        costs = [cost for _, _, cost in entries if cost is not None]
        cost_sum = sum(costs, Decimal("0")) if costs else None
        result.append(
            Block(
                start=block_start,
                end=block_end,
                total_tokens=total_tokens,
                cost_usd=cost_sum,
                peak_tokens_per_min=_peak_per_minute(entries),
                end_utilization_pct=(end_utilization if index == max(buckets) else None),
                actual_spend_usd=spend.get(index),
                subscription_value_usd=value.get(index),
            )
        )
    return result


def _peak_per_minute(entries: list[tuple[datetime, int, Decimal | None]]) -> int:
    """Return the largest single-minute token sum within a block."""
    per_minute: dict[datetime, int] = {}
    for ts, tokens, _ in entries:
        minute = ts.replace(second=0, microsecond=0)
        per_minute[minute] = per_minute.get(minute, 0) + tokens
    return max(per_minute.values(), default=0)
