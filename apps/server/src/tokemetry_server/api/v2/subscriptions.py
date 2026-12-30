"""Subscriptions API: the plans that are paid, with their periods (Task 85).

Reading needs ``query:read``. A change needs ``admin:pricing``: it decides which
usage counts as money spent, and has it priced again.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.plans import KNOWN_PLANS

from tokemetry_server.api.auth import Principal, require_scopes
from tokemetry_server.api.deps import get_session
from tokemetry_server.db import models
from tokemetry_server.scopes import ADMIN_PRICING, QUERY_READ
from tokemetry_server.services import audit
from tokemetry_server.services.subscriptions import (
    list_subscriptions,
    request_settlement,
    subscription_value,
)

router = APIRouter(prefix="/api/v2/subscriptions", tags=["subscriptions"])


#: Days that make sense, and leave room to count from.
_FIRST, _LAST = date(2000, 1, 1), date(2199, 12, 31)


class SubscriptionIn(BaseModel):
    """A subscription as the owner enters it."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=50)
    plan: str = Field(min_length=1, max_length=100)
    #: None when the price is not known; it is then left out of all sums.
    price_monthly_usd: Decimal | None = Field(default=None, ge=0, le=100_000)
    starts_on: date = Field(ge=_FIRST, le=_LAST)
    #: The last day that is paid; None while it goes on.
    ends_on: date | None = Field(default=None, ge=_FIRST, le=_LAST)
    #: The computers whose usage it covers; empty for all.
    machines: list[str] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def _ends_after_start(self) -> SubscriptionIn:
        if self.ends_on is not None and self.ends_on < self.starts_on:
            raise ValueError("ends_on must not be before starts_on")
        return self


class NewSubscription(SubscriptionIn):
    """A new entry, which can take the place of another."""

    #: The entry that this plan follows. It ends the day before, if it was to
    #: last longer; both happen or neither.
    replaces: int | None = None


class SubscriptionOut(BaseModel):
    """A stored subscription."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    provider: str
    plan: str
    price_monthly_usd: Decimal | None
    starts_on: date
    ends_on: date | None
    machines: list[str]
    #: Entered by a collector's report and not edited since.
    detected: bool


class KnownPlanOut(BaseModel):
    """A plan to choose from, with its public price if it has one."""

    provider: str
    name: str
    price_monthly_usd: Decimal | None


class SubscriptionsResponse(BaseModel):
    """All subscriptions, and the plans that are known by name."""

    subscriptions: list[SubscriptionOut]
    known_plans: list[KnownPlanOut]


class SubscriptionValueOut(BaseModel):
    """Price against value for one provider."""

    provider: str
    paid_usd: Decimal
    #: Usage at API prices on the days that a subscription covers.
    value_usd: Decimal
    #: The same on days without one: its first day may be entered too late.
    value_outside_usd: Decimal
    multiple: float | None
    unpriced_plans: list[str]


class SubscriptionValueResponse(BaseModel):
    """Price against value over a range."""

    start: date
    end: date
    rows: list[SubscriptionValueOut]


def _out(entry: models.Subscription) -> SubscriptionOut:
    return SubscriptionOut(
        id=entry.id,
        provider=entry.provider,
        plan=entry.plan,
        price_monthly_usd=entry.price_monthly_usd,
        starts_on=entry.starts_on,
        ends_on=entry.ends_on,
        machines=entry.machines or [],
        detected=entry.detected,
    )


@router.get("", response_model=SubscriptionsResponse)
async def read_subscriptions(
    session: AsyncSession = Depends(get_session, scope="function"),
    _: Principal = Depends(require_scopes(QUERY_READ)),
) -> SubscriptionsResponse:
    """List the subscriptions and the known plans."""
    return SubscriptionsResponse(
        subscriptions=[_out(entry) for entry in await list_subscriptions(session)],
        known_plans=[
            KnownPlanOut(
                provider=plan.provider, name=plan.name, price_monthly_usd=plan.price_monthly_usd
            )
            for plan in KNOWN_PLANS
        ],
    )


@router.get("/value", response_model=SubscriptionValueResponse)
async def read_value(
    start: date = Query(alias="from"),
    end: date = Query(alias="to"),
    session: AsyncSession = Depends(get_session, scope="function"),
    _: Principal = Depends(require_scopes(QUERY_READ)),
) -> SubscriptionValueResponse:
    """What the subscriptions cost in a range, and what their usage was worth."""
    if end < start:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "'to' must not be before 'from'")
    rows = await subscription_value(session, start, end, datetime.now(UTC).date())
    return SubscriptionValueResponse(
        start=start,
        end=end,
        rows=[
            SubscriptionValueOut(
                provider=row.provider,
                paid_usd=row.paid_usd,
                value_usd=row.value_usd,
                value_outside_usd=row.value_outside_usd,
                multiple=row.multiple,
                unpriced_plans=list(row.unpriced_plans),
            )
            for row in rows
        ],
    )


async def _changed(
    session: AsyncSession,
    principal: Principal,
    action: str,
    entry: models.Subscription,
    providers: set[str],
) -> None:
    """Audit a change and have the usage it concerns priced again."""
    audit.record(
        session,
        actor=principal.label,
        action=action,
        subject=f"{entry.provider}/{entry.plan}",
        detail={
            "price_monthly_usd": str(entry.price_monthly_usd),
            "starts_on": entry.starts_on.isoformat(),
            "ends_on": entry.ends_on.isoformat() if entry.ends_on else None,
            "machines": entry.machines or [],
        },
        ts=datetime.now(UTC),
    )
    for provider in sorted(providers):
        await request_settlement(session, provider, datetime.now(UTC))


def _apply(entry: models.Subscription, payload: SubscriptionIn) -> None:
    entry.provider = payload.provider
    entry.plan = payload.plan
    entry.price_monthly_usd = payload.price_monthly_usd
    entry.starts_on = payload.starts_on
    entry.ends_on = payload.ends_on
    entry.machines = payload.machines or None
    entry.detected = False
    entry.updated_at = datetime.now(UTC)


async def _entry(session: AsyncSession, subscription_id: int) -> models.Subscription:
    entry = await session.get(models.Subscription, subscription_id)
    if entry is None or entry.dismissed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown subscription")
    return entry


@router.post("", response_model=SubscriptionOut, status_code=status.HTTP_201_CREATED)
async def create_subscription(
    payload: NewSubscription,
    session: AsyncSession = Depends(get_session, scope="function"),
    principal: Principal = Depends(require_scopes(ADMIN_PRICING)),
) -> SubscriptionOut:
    """Add a subscription, or the plan that follows another one."""
    providers = {payload.provider}
    before = None
    if payload.replaces is not None:
        before = await _entry(session, payload.replaces)
        if payload.starts_on <= before.starts_on:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"it must start after {before.starts_on}"
            )
        last = payload.starts_on - timedelta(days=1)
        before.ends_on = last if before.ends_on is None else min(before.ends_on, last)
        before.updated_at = datetime.now(UTC)
        providers.add(before.provider)
    entry = models.Subscription(dismissed=False)
    _apply(entry, payload)
    if before is not None:
        entry.account = before.account
    session.add(entry)
    await session.flush()
    await _changed(session, principal, "subscription_create", entry, providers)
    return _out(entry)


@router.put("/{subscription_id}", response_model=SubscriptionOut)
async def replace_subscription(
    subscription_id: int,
    payload: SubscriptionIn,
    session: AsyncSession = Depends(get_session, scope="function"),
    principal: Principal = Depends(require_scopes(ADMIN_PRICING)),
) -> SubscriptionOut:
    """Change a subscription; a detected one belongs to the owner from now on."""
    entry = await _entry(session, subscription_id)
    providers = {entry.provider, payload.provider}
    _apply(entry, payload)
    await _changed(session, principal, "subscription_update", entry, providers)
    return _out(entry)


@router.delete("/{subscription_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subscription(
    subscription_id: int,
    session: AsyncSession = Depends(get_session, scope="function"),
    principal: Principal = Depends(require_scopes(ADMIN_PRICING)),
) -> None:
    """Remove a subscription; one that was detected does not come back."""
    entry = await _entry(session, subscription_id)
    entry.dismissed = True
    entry.updated_at = datetime.now(UTC)
    await _changed(session, principal, "subscription_delete", entry, {entry.provider})
