"""Billing-mode vocabulary and resolution (D-007, FR-COST-011).

Every event's cost is either **actual API spend** (``api_billed``) or
**subscription-equivalent value** (``subscription``); the two are never merged
(FR-COST-012). The mode is carried on the reporting source
(:class:`~tokemetry_server.db.models.Source`), with an account-level override
map (machine -> mode, from settings) for usage whose source keeps the default
mode -- notably v1 collector events from a subscription (Max) machine, whose
derived collector source defaults to ``api_billed``.

Resolution precedence (FR-COST-011):

1. An explicitly non-default source mode (an operator PATCHed the source to
   ``subscription``) wins.
2. Otherwise an account-level override keyed by the event's machine.
3. Otherwise, for what a computer's collector reports, ``subscription`` if that
   collector also reports the plan limits of the event's provider. It reads them
   with the sign-in of the tool, which only exists for a plan (Task 82). The same
   holds on the days that one of the owner's subscriptions covers, which reaches
   computers whose sign-in the collector cannot read (:mod:`.subscriptions`).
4. Otherwise the source's own mode, falling back to the default ``api_billed``.

Because ``api_billed`` is also the default, a source still at ``api_billed`` is
treated as "unspecified" so the machine override can refine it; an explicit
``subscription`` source always wins.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.models import Provenance
from tokemetry_core.usage_v2 import SourceType

from tokemetry_server.db import models
from tokemetry_server.services.ledger_lock import lock_ledger

#: Actual out-of-pocket API spend.
API_BILLED = "api_billed"

#: Subscription-equivalent value (no real spend); priced at equivalent API rates.
SUBSCRIPTION = "subscription"

#: The mode assumed when nothing else specifies one.
DEFAULT_BILLING_MODE = API_BILLED

#: ``app_settings`` key: the plans of an older server were taken into account.
_PLANS_SETTLED_KEY = "billing.plans_settled_at"

#: Every recognized billing mode.
BILLING_MODES: frozenset[str] = frozenset({API_BILLED, SUBSCRIPTION})


def resolve_billing_mode(
    source_billing_mode: str | None,
    machine: str | None,
    overrides: Mapping[str, str],
    on_plan: bool = False,
) -> str:
    """Resolve the billing mode for one event (see module precedence).

    Args:
        source_billing_mode: The event's source ``billing_mode``, or ``None``
            when the event has no attributed source.
        machine: The event's machine, used to key the account-level override.
        overrides: Account-level machine -> billing_mode overrides.
        on_plan: Whether the reporting collector shows a plan for the event's
            provider (:func:`has_plan`).

    Returns:
        ``api_billed`` or ``subscription``.
    """
    if source_billing_mode is not None and source_billing_mode != DEFAULT_BILLING_MODE:
        return source_billing_mode
    if machine is not None:
        override = overrides.get(machine)
        if override is not None:
            return override
    if on_plan:
        return SUBSCRIPTION
    return source_billing_mode or DEFAULT_BILLING_MODE


async def has_plan(session: AsyncSession, provider: str, machine: str) -> bool:
    """Whether the collector of ``machine`` ever reported plan limits of ``provider``.

    Limits that a gateway derives from response headers do not count: API keys
    have such limits too.
    """
    limit, source = models.LimitSnapshot, models.Source
    found = await session.scalar(
        select(limit.id)
        .join(source, source.id == limit.source_id, isouter=True)
        .where(
            limit.provider == provider,
            limit.machine == machine,
            limit.provenance == str(Provenance.OFFICIAL),
            or_(limit.source_id.is_(None), source.type == str(SourceType.COLLECTOR)),
        )
        .limit(1)
    )
    return found is not None


async def settle_plan_usage(session: AsyncSession, provider: str, machine: str) -> None:
    """Have usage priced again that came before the plan of its computer was known.

    A collector sends its history first and the limits after it, so that usage was
    taken for pay-per-use. The cost worker prices it again, with the settings of
    the owner still in force.
    """
    cost, event, source = models.ComputedCost, models.UsageEventV2, models.Source
    await session.execute(
        delete(cost)
        .where(
            cost.provider == provider,
            cost.active.is_(True),
            cost.billing_mode == API_BILLED,
            select(event.event_id)
            .join(source, source.id == event.source_id)
            .where(
                event.provider == cost.provider,
                event.event_id == cost.event_id,
                event.machine == machine,
                source.type == str(SourceType.COLLECTOR),
            )
            .exists(),
        )
        .execution_options(synchronize_session=False)
    )


async def settle_known_plans(
    session: AsyncSession, overrides: Mapping[str, str], now: datetime
) -> bool:
    """Once per database: apply :func:`settle_plan_usage` to every known plan.

    Servers before 0.2.0 stored the limits but did not conclude anything from
    them, so the usage of a plan is in their books as money spent.

    Returns:
        Whether this was the time it happened; the caller commits.
    """
    if await session.get(models.AppSetting, _PLANS_SETTLED_KEY) is not None:
        return False
    await lock_ledger(session)
    limit = models.LimitSnapshot
    reported = await session.execute(
        select(limit.provider, limit.machine)
        .where(limit.provenance == str(Provenance.OFFICIAL), limit.machine.is_not(None))
        .distinct()
    )
    for provider, machine in reported.all():
        if machine not in overrides and await has_plan(session, provider, machine):
            await settle_plan_usage(session, provider, machine)
    session.add(
        models.AppSetting(key=_PLANS_SETTLED_KEY, value=now.isoformat(), updated_at=now)
    )
    return True


async def settle_overrides(session: AsyncSession, overrides: Mapping[str, str]) -> int:
    """Have usage priced again that is booked otherwise than the owner's settings say.

    ``TOKEMETRY_BILLING_MODE_OVERRIDES`` counted only for usage that came after it
    was set, so a computer added to it kept its history as money spent. An
    explicit mode of the source still wins, as in :func:`resolve_billing_mode`.

    Returns:
        How many events are priced again; the caller commits.
    """
    if not overrides:
        return 0
    await lock_ledger(session)
    cost, event, source = models.ComputedCost, models.UsageEventV2, models.Source
    settled = 0
    for machine, mode in overrides.items():
        wrong = await session.execute(
            delete(cost)
            .where(
                cost.active.is_(True),
                cost.billing_mode != mode,
                select(event.event_id)
                .join(source, source.id == event.source_id, isouter=True)
                .where(
                    event.provider == cost.provider,
                    event.event_id == cost.event_id,
                    event.machine == machine,
                    or_(source.id.is_(None), source.billing_mode == DEFAULT_BILLING_MODE),
                )
                .exists(),
            )
            .execution_options(synchronize_session=False)
        )
        settled += cast("CursorResult[Any]", wrong).rowcount
    return settled
