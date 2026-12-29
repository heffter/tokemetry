"""Keep the rate cards current without anybody doing anything.

A new server starts with the price list that ships with it
(:func:`load_shipped_prices`), and :func:`apply_price_list` brings in the public
list every day after that. A changed price applies from the day it was seen, so
past usage keeps the price of its day; every update leaves an audit entry.

Unlike an import by hand nobody looks at the changes first. Therefore:

- a price that the owner entered is never replaced;
- a price that changes beyond belief is held back and reported, not applied;
- the list is only a source of numbers: nothing else of it is used.

Usage that had no price waits for one: when cards were added, the costs of the
unpriced events that these cards can serve are dropped, and the cost worker
prices these events again.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from loguru import logger
from sqlalchemy import and_, delete, func, insert, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tokemetry_core.normalization import normalize_provider
from tokemetry_core.pricing.sources.rate_card import RateCardRow
from tokemetry_core.pricing.sources.snapshot import load_snapshot
from tokemetry_core.pricing.table import base_model_id

from tokemetry_server.db import models
from tokemetry_server.services import audit
from tokemetry_server.services.data_quality import DataQualityService
from tokemetry_server.services.ledger_lock import lock_ledger
from tokemetry_server.services.litellm_sync import (
    fetch_litellm_prices,
    import_rate_cards_from_data,
    sync_anthropic_models,
)

#: Who the audit log names for these updates.
ACTOR = "price_updates"
#: ``app_settings`` keys with the ISO time of the last successful check and the
#: last one that changed something.
CHECKED_KEY = "price_updates.checked_at"
CHANGED_KEY = "price_updates.changed_at"
#: Data-quality kind of a price that was not believed.
HELD_BACK_KIND = "price_change_held_back"

#: The first card of a model covers all usage before it: the list does not say
#: since when a price is valid, and usage without a price helps nobody.
FIRST_CARD_FROM = date(2025, 1, 1)
#: Sources that an update may replace. Everything else was entered by the owner.
OWN_SOURCES = frozenset({"litellm", "official", "default"})
#: A price may change by this factor in either direction in one step.
_MAX_FACTOR = Decimal(20)
#: No model costs more than this per token (USD); a unit error would.
_MAX_UNIT_PRICE = Decimal("0.01")
#: Key of the Postgres advisory lock that makes updates take turns.
_LOCK_KEY = 0x746B6D01

_Grain = tuple[str, str, str, int]
_Model = tuple[str, str]


@dataclass(frozen=True)
class PriceUpdate:
    """What one update did."""

    added: int = 0
    changed: int = 0
    held_back: int = 0
    waiting_events: int = 0


def _grain(row: RateCardRow | models.RateCard) -> _Grain:
    """The identity of a card among those the price list knows."""
    return row.provider, row.native_model, row.unit_type, row.priority


def _is_believable(price: Decimal, before: Decimal | None) -> bool:
    """Whether a listed price may be applied without a person looking at it."""
    if not price.is_finite() or price < 0 or price > _MAX_UNIT_PRICE:
        return False
    if before is None or before == 0:
        return True
    return before / _MAX_FACTOR <= price <= before * _MAX_FACTOR


@dataclass
class _Cards:
    """The stored normal prices: those without a mode, tier or bracket."""

    current: dict[_Grain, models.RateCard]
    earliest: dict[_Grain, models.RateCard]
    #: Model units for which an open card of the owner decides.
    owned: set[tuple[str, str, str]]


async def _stored_cards(session: AsyncSession) -> _Cards:
    """Load the normal prices once, instead of asking for every listed one."""
    card = models.RateCard
    stored = _Cards({}, {}, set())
    for item in (
        await session.execute(
            select(card)
            .where(
                card.mode == "realtime",
                card.service_tier.is_(None),
                card.context_bracket.is_(None),
            )
            .order_by(card.effective_from)
        )
    ).scalars():
        if item.source in OWN_SOURCES:
            stored.earliest.setdefault(_grain(item), item)
        if item.effective_to is None:
            if item.source not in OWN_SOURCES:
                stored.owned.add((item.provider, item.native_model, item.unit_type))
            stored.current[_grain(item)] = item
    return stored


def _card_values(row: RateCardRow, now: datetime) -> dict[str, Any]:
    """A listed price as a row of ``rate_cards``."""
    return {
        "provider": row.provider,
        "native_model": row.native_model,
        "unit_type": row.unit_type,
        "effective_from": row.effective_from,
        "currency": row.currency,
        "mode": row.mode,
        "unit_price": row.unit_price,
        "source": row.source,
        "verified_at": row.verified_at,
        "priority": row.priority,
        "override": row.override,
        "created_at": now,
    }


async def _take_turns(session: AsyncSession) -> None:
    """Let one server at a time change the prices of a shared database.

    SQLite has one writer anyway.
    """
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})


async def apply_price_list(
    session: AsyncSession, data: dict[str, Any], now: datetime
) -> PriceUpdate:
    """Bring the rate cards in line with a price list; the caller commits."""
    await _take_turns(session)
    today = now.date()
    cards = await _stored_cards(session)
    quality = _quality(session)
    new: list[RateCardRow] = []
    changed: list[tuple[RateCardRow, models.RateCard]] = []
    doubted: set[_Model] = set()
    held_back = 0
    for row in import_rate_cards_from_data(data, today, now):
        if (row.provider, row.native_model, row.unit_type) in cards.owned:
            continue
        stored = cards.current.get(_grain(row))
        if stored is not None and stored.unit_price == row.unit_price:
            continue
        if not _is_believable(row.unit_price, stored.unit_price if stored else None):
            held_back += 1
            doubted.add((row.provider, row.native_model))
            await quality.record_safe(
                HELD_BACK_KIND,
                f"{row.provider}/{row.native_model}/{row.unit_type}",
                now,
                detail={
                    "listed": str(row.unit_price),
                    "kept": str(stored.unit_price) if stored else None,
                },
            )
        elif stored is None:
            # After a card that the owner closed, the gap before today is meant.
            known = _grain(row) in cards.earliest
            new.append(row if known else replace(row, effective_from=FIRST_CARD_FROM))
        elif stored.effective_from < today:
            changed.append((row, stored))
        # else: changed twice on one day; the next check takes it over.

    for _, card in changed:
        card.effective_to = today - timedelta(days=1)
    await session.flush()
    values = [_card_values(row, now) for row in (*new, *(row for row, _ in changed))]
    if values:
        await session.execute(insert(models.RateCard), values)
    served = {(row.provider, row.native_model) for row in new}
    served |= await _cover_earlier_usage(session, cards)
    if new or changed:
        touched = {(row.provider, row.native_model) for row in new}
        touched |= {(row.provider, row.native_model) for row, _ in changed}
        await sync_anthropic_models(
            session,
            data,
            {model for provider, model in touched - doubted if provider == "anthropic"},
            first_day=FIRST_CARD_FROM,
            today=today,
        )
        audit.record(
            session,
            actor=ACTOR,
            action="pricing_import",
            subject="litellm+official (automatic)",
            detail={"new": len(new), "superseded": len(changed), "held_back": held_back},
            ts=now,
        )
    waiting = await price_waiting_events(session, served) if served else 0
    waiting += await _price_missed_events(session)
    return PriceUpdate(len(new), len(changed), held_back, waiting)


async def _price_missed_events(session: AsyncSession) -> int:
    """Hand back unpriced events that have a price by now.

    The cost worker may look for a price just before an update brings it and note
    its result just after, and then no later update would concern that event.
    """
    card = models.RateCard
    known = {
        (row[0], base_model_id(row[1]))
        for row in await session.execute(
            select(card.provider, card.native_model)
            .where(card.unit_type == "input_token", card.effective_from <= FIRST_CARD_FROM)
            .distinct()
        )
    }
    return await price_waiting_events(session, known, missed_only=True)


def _quality(session: AsyncSession) -> DataQualityService:
    """A price that stays unbelievable is noted once a month, not once a day."""
    return DataQualityService(session, dedup_window_seconds=30 * 86400.0)


async def _cover_earlier_usage(session: AsyncSession, cards: _Cards) -> set[_Model]:
    """Let the first card of a model also cover the time before it.

    Cards of an import by hand began on the day of the import, so usage from
    before, such as the history of a computer that was added later, had no price.
    No existing cost changes: these days had no card.

    Returns:
        The models whose first card was moved.
    """
    card = models.RateCard
    owners = {
        (row[0], row[1], row[2])
        for row in await session.execute(
            select(card.provider, card.native_model, card.unit_type)
            .where(card.source.not_in(OWN_SOURCES))
            .distinct()
        )
    }
    late = [
        first
        for (provider, model, unit, _), first in cards.earliest.items()
        if first.effective_from > FIRST_CARD_FROM and (provider, model, unit) not in owners
    ]
    for chunk in _chunks([first.id for first in late], 500):
        await session.execute(
            update(card)
            .where(card.id.in_(chunk))
            .values(effective_from=FIRST_CARD_FROM)
            .execution_options(synchronize_session=False)
        )
    return {(first.provider, first.native_model) for first in late}


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    """Split a list so that a statement stays below the parameter limits."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def price_waiting_events(
    session: AsyncSession, served: set[_Model], *, missed_only: bool = False
) -> int:
    """Hand the events back to the cost worker that a new price can serve.

    Args:
        session: Active session; the caller commits.
        served: ``(provider, native_model)`` of the cards that were added. A dated
            and an undated id serve each other, as in ``resolve_rate``.
        missed_only: Take only events with input tokens, no price at all, and a
            date that the first cards cover. These get a price for certain, so
            asking every day cannot go round in circles.

    Returns:
        How many events are priced again.
    """
    await lock_ledger(session)
    keys = {(provider, base_model_id(model)) for provider, model in served}
    cost, event = models.ComputedCost, models.UsageEventV2
    incomplete = and_(
        cost.active.is_(True), cost.cost_status.in_(("unpriced", "partial", "error"))
    )
    if missed_only:
        incomplete = and_(cost.active.is_(True), cost.cost_status == "unpriced")
    start = datetime(FIRST_CARD_FROM.year, FIRST_CARD_FROM.month, FIRST_CARD_FROM.day, tzinfo=UTC)
    concerned = (
        and_(event.input_tokens > 0, event.ts_started >= start)
        if missed_only
        else event.event_id.is_not(None)
    )
    same_event = and_(cost.provider == event.provider, cost.event_id == event.event_id)
    waiting = (
        await session.execute(
            select(event.provider, event.native_model, func.count())
            .join(cost, same_event)
            .where(incomplete, concerned)
            .group_by(event.provider, event.native_model)
        )
    ).all()
    chosen = [
        (provider, model)
        for provider, model, _ in waiting
        if (normalize_provider(provider), base_model_id(model)) in keys
        or (provider, base_model_id(model)) in keys
    ]
    for chunk in _chunks(chosen, 200):
        await session.execute(
            delete(cost)
            .where(
                incomplete,
                select(event.event_id)
                .where(
                    same_event,
                    concerned,
                    tuple_(event.provider, event.native_model).in_(chunk),
                )
                .exists(),
            )
            .execution_options(synchronize_session=False)
        )
    picked = set(chosen)
    return sum(count for provider, model, count in waiting if (provider, model) in picked)


async def load_shipped_prices(session: AsyncSession, now: datetime) -> bool:
    """Give a server without any rate card the shipped list; True if it did."""
    await _take_turns(session)
    if await session.scalar(select(models.RateCard.id).limit(1)) is not None:
        return False
    result = await apply_price_list(session, load_snapshot(), now)
    logger.info("new server: loaded {} shipped prices", result.added)
    return True


async def _remember(session: AsyncSession, key: str, now: datetime) -> None:
    """Store a time in ``app_settings``."""
    row = await session.get(models.AppSetting, key)
    if row is None:
        session.add(models.AppSetting(key=key, value=now.isoformat(), updated_at=now))
    else:
        row.value = now.isoformat()
        row.updated_at = now


async def recorded_time(session: AsyncSession, key: str) -> datetime | None:
    """A time stored by an update, or None."""
    row = await session.get(models.AppSetting, key)
    return datetime.fromisoformat(row.value) if row is not None and row.value else None


async def update_prices_if_due(
    session_factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    interval: timedelta,
    now: datetime | None = None,
) -> PriceUpdate | None:
    """Fetch and apply the public list if the last check is ``interval`` ago.

    The time of the last check is stored, so restarts neither repeat nor skip
    one.

    Returns:
        What changed, or None when no check was due.

    Raises:
        PriceListError: If the list could not be fetched or is not one.
    """
    stamp = now if now is not None else datetime.now(UTC)
    async with session_factory() as session:
        checked = await recorded_time(session, CHECKED_KEY)
    if checked is not None and stamp - checked < interval:
        return None
    # Not inside a transaction: the download may take a while.
    data = await fetch_litellm_prices(client)
    async with session_factory() as session:
        result = await apply_price_list(session, data, stamp)
        await _remember(session, CHECKED_KEY, stamp)
        if result.added or result.changed:
            await _remember(session, CHANGED_KEY, stamp)
        await session.commit()
    logger.info(
        "prices checked: {} new, {} changed, {} held back, {} events priced again",
        result.added, result.changed, result.held_back, result.waiting_events,
    )
    return result

