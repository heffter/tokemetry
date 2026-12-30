"""Subscriptions: what is paid, for how long, and which usage it covers (Task 85).

A subscription has a provider, a monthly price and a period, so a switch between
plans is two entries. Usage that the collector of a computer reports for that
provider in the period is covered by it (:mod:`.billing_mode`). Collectors name
the plan of the sign-in they find, so entries appear and change by themselves;
one that the owner has edited or removed is left as the owner wants it.
"""

from __future__ import annotations

import asyncio
import calendar
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import batched
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tokemetry_core.plans import KNOWN_PLANS, Plan, plan_from_label
from tokemetry_core.usage_v2 import SourceType

from tokemetry_server.db import models
from tokemetry_server.db.upsert import setting_upsert
from tokemetry_server.services import audit
from tokemetry_server.services.billing_mode import (
    API_BILLED,
    DEFAULT_BILLING_MODE,
    SUBSCRIPTION,
    has_plan,
)
from tokemetry_server.services.ledger_lock import lock_ledger
from tokemetry_server.services.rollups import refresh_rollups_for_days

#: Ids per query; every one is a parameter, and databases limit those.
_CHUNK = 500

#: Audit actor of a change that a collector's report caused.
_COLLECTOR = "collector"


async def list_subscriptions(session: AsyncSession) -> list[models.Subscription]:
    """The entries the owner sees, newest first within each provider."""
    entry = models.Subscription
    found = await session.scalars(
        select(entry)
        .where(entry.dismissed.is_(False))
        .order_by(entry.provider, entry.starts_on.desc(), entry.id.desc())
    )
    return list(found)


def _active(entry: models.Subscription, day: date) -> bool:
    return entry.starts_on <= day and (entry.ends_on is None or day <= entry.ends_on)


class Coverage:
    """Decides whether a subscription pays for what a computer's collector reports.

    The entries of a provider decide from the first day of the earliest one on, so
    an ended subscription ends. Before that day, and without any entry, the past
    is not known: a computer that reports limits of a plan counts as covered.
    """

    def __init__(self, session: AsyncSession, entries: Sequence[models.Subscription]) -> None:
        """Create it for one transaction from the entries of :func:`list_subscriptions`."""
        self._session = session
        self._entries = entries
        self._plans: dict[tuple[str, str], bool] = {}

    async def on_plan(self, provider: str, machine: str, day: date) -> bool:
        """Whether usage of ``provider`` on ``machine`` on this UTC day is covered."""
        own = [entry for entry in self._entries if entry.provider == provider]
        if own and day >= min(entry.starts_on for entry in own):
            return any(
                _active(entry, day) and (not entry.machines or machine in entry.machines)
                for entry in own
            )
        key = (provider, machine)
        if key not in self._plans:
            self._plans[key] = await has_plan(self._session, provider, machine)
        return self._plans[key]


#: ``app_settings`` keys: providers whose usage is to be booked anew.
_SETTLE_PREFIX = "subscriptions.settle."


async def request_settlement(session: AsyncSession, provider: str, now: datetime) -> None:
    """Have the usage of ``provider`` booked by its entries as they are now.

    The cost worker does it (:func:`settle_requested`): with a long history it
    takes too long for a request. The caller commits.
    """
    await session.execute(
        setting_upsert(
            session.get_bind().dialect.name,
            models.AppSetting.__table__,
            # Another value each time: a run that is under way then starts again.
            {"key": _SETTLE_PREFIX + provider, "value": uuid.uuid4().hex, "updated_at": now},
        )
    )


async def settle_requested(
    session_factory: async_sessionmaker[AsyncSession],
    overrides: Mapping[str, str],
    roots: Sequence[str],
    pause_seconds: float = 0.0,
) -> int:
    """Do the bookings asked for by :func:`request_settlement`; return how many changed.

    One transaction per day, so that uploads get their turn. If it is interrupted
    it starts over, and finds the days that are done already right.
    """
    async with session_factory() as session:
        setting = models.AppSetting
        wanted = [
            (row.key, row.value)
            for row in await session.scalars(
                select(setting).where(setting.key.startswith(_SETTLE_PREFIX, autoescape=True))
            )
        ]
    changed = 0
    for key, mark in wanted:
        provider = key.removeprefix(_SETTLE_PREFIX)
        async with session_factory() as session:
            days = await _days(session, provider)
        for day in days:
            async with session_factory() as session:
                count = await settle_day(session, provider, day, overrides, roots)
                await session.commit()
            changed += count
            if count and pause_seconds:
                await asyncio.sleep(pause_seconds)
        async with session_factory() as session:
            await session.execute(
                delete(setting).where(setting.key == key, setting.value == mark)
            )
            await session.commit()
    return changed


async def _days(session: AsyncSession, provider: str) -> list[date]:
    """The UTC days from the first to the last event of ``provider``."""
    event = models.UsageEventV2
    first, last = (
        await session.execute(
            select(func.min(event.ts_started), func.max(event.ts_started)).where(
                event.provider == provider
            )
        )
    ).one()
    if first is None or last is None:
        return []
    start, end = _utc_day(first), _utc_day(last)
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def _utc_day(value: datetime) -> date:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).date()


async def settle_day(
    session: AsyncSession,
    provider: str,
    day: date,
    overrides: Mapping[str, str],
    roots: Sequence[str],
) -> int:
    """Book one day of what collectors reported as :class:`Coverage` says.

    The amount stays; it moves between money spent and value. Computers named in
    the settings, and sources with a mode of their own, are left alone.
    """
    if await session.get(models.PurgedDay, day) is not None:
        return 0  # Its totals are all that is left of the day.
    if not await _wrongly_booked(session, provider, day, overrides):
        return 0  # Most days; without keeping an upload waiting.
    await lock_ledger(session)
    cost = models.ComputedCost
    changed = 0
    for right, ids in (await _wrongly_booked(session, provider, day, overrides)).items():
        moved: dict[str, Any] = (
            {"subscription_equivalent_amount": cost.amount, "amount": None}
            if right == SUBSCRIPTION
            else {"amount": cost.subscription_equivalent_amount,
                  "subscription_equivalent_amount": None}
        )
        for chunk in batched(ids, _CHUNK):
            await session.execute(
                update(cost)
                .where(cost.id.in_(chunk))
                .values(billing_mode=right, **moved)
                .execution_options(synchronize_session=False)
            )
        changed += len(ids)
    await refresh_rollups_for_days(
        session, session.get_bind().dialect.name, [day], roots, settled=True
    )
    return changed


async def _wrongly_booked(
    session: AsyncSession, provider: str, day: date, overrides: Mapping[str, str]
) -> dict[str, list[int]]:
    """The active costs of a day with another billing mode than they should have.

    Returns:
        Their ids, by the mode that is right. The events are read first and the
        costs by their ids: in one query, SQLite goes through all costs.
    """
    cost, event, source = models.ComputedCost, models.UsageEventV2, models.Source
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    machine_of: dict[str, str] = {
        row[0]: row[1]
        for row in await session.execute(
            select(event.event_id, event.machine)
            .join(source, source.id == event.source_id)
            .where(
                event.event_kind == "attempt",
                event.finality == "final",
                event.ts_started >= start,
                event.ts_started < start + timedelta(days=1),
                event.provider == provider,
                event.machine.is_not(None),
                source.type == str(SourceType.COLLECTOR),
                source.billing_mode == DEFAULT_BILLING_MODE,
            )
        )
        if row[1] not in overrides
    }
    if not machine_of:
        return {}
    coverage = Coverage(session, await list_subscriptions(session))
    right = {
        machine: SUBSCRIPTION
        if await coverage.on_plan(provider, machine, day)
        else API_BILLED
        for machine in set(machine_of.values())
    }
    wrong: dict[str, list[int]] = {}
    for chunk in batched(machine_of, _CHUNK):
        for cost_id, event_id, mode in await session.execute(
            select(cost.id, cost.event_id, cost.billing_mode).where(
                cost.provider == provider, cost.event_id.in_(chunk), cost.active.is_(True)
            )
        ):
            wanted = right[machine_of[event_id]]
            if mode != wanted:
                wrong.setdefault(wanted, []).append(cost_id)
    return wrong


async def observe_plan(
    session: AsyncSession,
    provider: str,
    label: str,
    account: str | None,
    machine: str,
    seen_at: datetime,
    now: datetime,
) -> bool:
    """Take note of the plan a collector has found; True if an entry changed.

    What counts is a change of what one computer reports, compared with its last
    report. A sign-in can name an old plan for a while, and two computers can have
    different ones, so a report that says the same as before never moves anything.
    """
    seen_at = min(seen_at, now)
    before = await session.get(models.PlanSighting, (provider, machine, account or ""))
    if before is not None and seen_at <= _aware(before.seen_at):
        return False  # Uploaded late.
    last = before.label if before is not None else None
    if before is None:
        session.add(
            models.PlanSighting(
                provider=provider, machine=machine, account=account or "",
                label=label, seen_at=seen_at,
            )
        )
    else:
        before.label, before.seen_at = label, seen_at
    if last == label:
        return False
    entry = models.Subscription
    entries = list(
        await session.scalars(
            select(entry).where(entry.provider == provider).order_by(entry.starts_on, entry.id)
        )
    )
    plan = plan_from_label(provider, label)
    today = seen_at.astimezone(UTC).date()
    if last is None:
        return await _first_sighting(session, provider, plan, account, entries, today, now)
    old = plan_from_label(provider, last)
    if plan == old:
        return False
    return await _plan_changed(session, provider, old, plan, account, entries, today, now)


async def _first_sighting(
    session: AsyncSession,
    provider: str,
    plan: Plan | None,
    account: str | None,
    entries: Sequence[models.Subscription],
    today: date,
    now: datetime,
) -> bool:
    """A computer or an account reports for the first time."""
    if plan is None:
        return False
    current = [e for e in entries if not e.dismissed and _active(e, today)]
    if account is not None and any(e.account == account for e in current):
        return False
    unbound = [e for e in current if e.account is None]
    for match in unbound:
        if match.plan == plan.name:
            match.account = account
            return False
    if unbound or (account is None and current):
        return False  # Probably that one, under a name of the owner.
    if any(
        e.plan == plan.name
        and (e.dismissed or not e.detected)
        and (account is None or e.account in (None, account))
        for e in entries
    ):
        return False  # The owner has removed or ended it, or it is still to come.
    # The first of all: as far as anybody knows it has been there all along.
    starts_on = today if entries else await _first_day(session, provider) or today
    await _enter(session, plan, account, starts_on, None, now)
    return True


async def _plan_changed(
    session: AsyncSession,
    provider: str,
    old: Plan | None,
    plan: Plan | None,
    account: str | None,
    entries: Sequence[models.Subscription],
    today: date,
    now: datetime,
) -> bool:
    """A sign-in names another plan than the last time."""
    current = [e for e in entries if not e.dismissed and _active(e, today)]
    if plan is not None:
        for match in current:
            if match.plan == plan.name and match.account in (None, account):
                match.account = account  # The owner, or another computer, was first.
                return False
    ended = [e for e in current if account is not None and e.account == account]
    if any(not e.detected and (old is None or e.plan != old.name) for e in ended):
        return False  # The owner has entered this change, under a name of their own.
    unbound = [e for e in current if e.account is None]
    if not ended and old is not None:
        ended = [e for e in unbound if e.plan == old.name] or _renamed(old, unbound, entries)
    if len(ended) > 1 or (not ended and current):
        return False  # Which of them it was, if any, is not known.
    replaced = ended[0] if ended else None
    if replaced is not None:
        if replaced.starts_on >= today:
            if not replaced.detected:
                replaced.account = account
                return False  # Entered by the owner for this very change.
            await session.delete(replaced)
        else:
            replaced.ends_on = today - timedelta(days=1)
            replaced.updated_at = now
    planned = [
        e
        for e in entries
        if plan is not None
        and not e.dismissed
        and e.starts_on > today
        and e.plan == plan.name
        and e.account in (None, account)
    ]
    if planned:
        planned[0].starts_on, planned[0].account = today, account
        await request_settlement(session, provider, now)
    elif plan is not None:
        await _enter(session, plan, account, today, replaced, now)
    elif replaced is not None:
        await request_settlement(session, provider, now)
    return plan is not None or replaced is not None


def _renamed(
    old: Plan, unbound: Sequence[models.Subscription], entries: Sequence[models.Subscription]
) -> list[models.Subscription]:
    """The owner's entry that stands for ``old`` under another name, if that is clear.

    It is the only one, its name is not that of another plan, and ``old`` has no
    entry of its own, which the owner would have ended.
    """
    names = {plan.name for plan in KNOWN_PLANS if plan.provider == old.provider}
    if len(unbound) != 1 or unbound[0].detected or unbound[0].plan in names:
        return []
    return [] if any(e.plan == old.name for e in entries) else list(unbound)


async def _enter(
    session: AsyncSession,
    plan: Plan,
    account: str | None,
    starts_on: date,
    replaced: models.Subscription | None,
    now: datetime,
) -> None:
    """Add a detected entry, and have the usage it covers booked."""
    session.add(
        models.Subscription(
            provider=plan.provider,
            plan=plan.name,
            price_monthly_usd=plan.price_monthly_usd,
            starts_on=starts_on,
            machines=replaced.machines if replaced is not None else None,
            account=account,
            detected=True,
            dismissed=False,
            updated_at=now,
        )
    )
    audit.record(
        session,
        actor=_COLLECTOR,
        action="subscription_detected",
        subject=f"{plan.provider}/{plan.name}",
        detail={
            "starts_on": starts_on.isoformat(),
            "replaces": replaced.plan if replaced is not None else None,
        },
        ts=now,
    )
    await request_settlement(session, plan.provider, now)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _first_day(session: AsyncSession, provider: str) -> date | None:
    """The first day a collector reported usage of ``provider`` for."""
    event, source = models.UsageEventV2, models.Source
    first = await session.scalar(
        select(func.min(event.ts_started))
        .join(source, source.id == event.source_id)
        .where(event.provider == provider, source.type == str(SourceType.COLLECTOR))
    )
    return None if first is None else _utc_day(first)


@dataclass(frozen=True)
class ProviderValue:
    """What was paid for a provider's subscriptions, and what they were worth."""

    provider: str
    paid_usd: Decimal
    #: On the days that a subscription covers, so that both sides compare.
    value_usd: Decimal
    #: On the other days: covered by a plan nobody has entered for that time.
    value_outside_usd: Decimal
    #: Value divided by price; None without a price.
    multiple: float | None
    #: Plans in the range whose price is not known.
    unpriced_plans: tuple[str, ...]


def paid(entry: models.Subscription, start: date, end: date) -> Decimal:
    """The part of the price that falls on the days from ``start`` to ``end``."""
    if entry.price_monthly_usd is None:
        return Decimal(0)
    first = max(start, entry.starts_on)
    last = end if entry.ends_on is None else min(end, entry.ends_on)
    total = Decimal(0)
    while first <= last:
        length = calendar.monthrange(first.year, first.month)[1]
        until = min(last, date(first.year, first.month, length))
        total += entry.price_monthly_usd * ((until - first).days + 1) / length
        first = until + timedelta(days=1)
    return total


async def subscription_value(
    session: AsyncSession, start: date, end: date, today: date
) -> list[ProviderValue]:
    """Price and value per provider; the future is not paid yet."""
    end = min(end, today)
    entries = await list_subscriptions(session)
    rollup = models.DailyRollup
    values: dict[str, dict[date, Decimal]] = {}
    for provider, day, value in await session.execute(
        select(rollup.provider, rollup.day, func.sum(rollup.subscription_value_usd))
        .where(rollup.day >= start, rollup.day <= end)
        .group_by(rollup.provider, rollup.day)
    ):
        if value:
            values.setdefault(provider, {})[day] = Decimal(str(value))
    rows = []
    for provider in sorted({entry.provider for entry in entries} | set(values)):
        own = [
            e
            for e in entries
            if e.provider == provider
            and e.starts_on <= end
            and (e.ends_on is None or e.ends_on >= start)
        ]
        cost = sum((paid(entry, start, end) for entry in own), Decimal(0))
        inside = outside = Decimal(0)
        for day, value in values.get(provider, {}).items():
            if any(_active(entry, day) for entry in own):
                inside += value
            else:
                outside += value
        if not own and not outside:
            continue
        rows.append(
            ProviderValue(
                provider=provider,
                paid_usd=cost.quantize(Decimal("0.01")),
                value_usd=inside.quantize(Decimal("0.01")),
                value_outside_usd=outside.quantize(Decimal("0.01")),
                multiple=float(inside / cost) if cost else None,
                unpriced_plans=tuple(
                    sorted({e.plan for e in own if e.price_monthly_usd is None})
                ),
            )
        )
    return rows


def monthly_price(entries: Sequence[models.Subscription], day: date) -> Decimal:
    """What all subscriptions of that day cost per month."""
    return sum(
        (
            entry.price_monthly_usd
            for entry in entries
            if entry.price_monthly_usd is not None and _active(entry, day)
        ),
        Decimal(0),
    )
