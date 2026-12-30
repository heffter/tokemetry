"""Subscriptions: coverage, price against value, detection (Task 85)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tokemetry_core.models import UsageEvent
from tokemetry_core.plans import plan_from_label
from tokemetry_server.api.schemas import MachineInfo
from tokemetry_server.db import models
from tokemetry_server.services.cost_worker import sweep_uncosted_costs
from tokemetry_server.services.ingest import IngestService
from tokemetry_server.services.subscriptions import (
    list_subscriptions,
    observe_plan,
    paid,
    request_settlement,
    settle_requested,
    subscription_value,
)

_URL = "/api/v2/subscriptions"
_NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
_MAX5, _MAX20 = "default_claude_max_5x", "default_claude_max_20x"


def _entry(**fields: Any) -> models.Subscription:
    values: dict[str, Any] = {
        "provider": "anthropic", "plan": "Claude Max 5x", "price_monthly_usd": Decimal(100),
        "starts_on": date(2026, 6, 1), "ends_on": None, "machines": None, "account": None,
        "detected": False, "dismissed": False, "updated_at": _NOW,
    }
    return models.Subscription(**(values | fields))


def _body(**fields: Any) -> dict[str, Any]:
    return {
        "provider": "anthropic", "plan": "Claude Max 5x", "price_monthly_usd": "100",
        "starts_on": "2026-06-01",
    } | fields


async def _use(session: AsyncSession, machine: str, *days: str) -> None:
    """One event for each day, reported by the collector of ``machine``."""
    session.add(
        models.RateCard(
            provider="anthropic", native_model="m", unit_type="output_token",
            effective_from=date(2026, 1, 1), currency="USD", mode="realtime",
            unit_price=Decimal(1), source="default", priority=0, override=False, created_at=_NOW,
        )
    ) if await session.scalar(sa.select(models.RateCard.id).limit(1)) is None else None
    events = [
        UsageEvent(
            event_id=f"{machine}-{day}", provider="anthropic", native_model="m",
            ts=datetime.fromisoformat(f"{day}T23:30:00+00:00"), machine=machine, output_tokens=1,
        )
        for day in days
    ]
    await IngestService(session, "sqlite").ingest_events(MachineInfo(name=machine), events)
    await session.commit()


async def _settle(session: AsyncSession) -> int:
    """Commit, and let the cost worker book what the entries say now."""
    await request_settlement(session, "anthropic", _NOW)
    await session.commit()
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    changed = await settle_requested(factory, {"fixed": "api_billed"}, ())
    session.expire_all()
    left = sa.select(models.AppSetting.key).where(models.AppSetting.key.like("subscriptions.%"))
    assert await session.scalar(left) is None
    return changed


async def _modes(session: AsyncSession) -> dict[str, str]:
    await sweep_uncosted_costs(session, 100, {"fixed": "api_billed"})
    await session.commit()
    cost = models.ComputedCost
    rows = await session.execute(
        sa.select(cost.event_id, cost.billing_mode).where(cost.active.is_(True))
    )
    return {row[0]: row[1] for row in rows}


async def test_usage_is_covered_in_the_period_and_not_outside(
    async_session: AsyncSession,
) -> None:
    await _use(async_session, "mac", "2026-05-31", "2026-06-01", "2026-08-31", "2026-09-01")
    await _use(async_session, "pc", "2026-07-01")
    await _use(async_session, "fixed", "2026-07-01")
    assert set((await _modes(async_session)).values()) == {"api_billed"}

    entry = _entry(ends_on=date(2026, 8, 31), machines=["mac", "fixed"])
    async_session.add(entry)
    assert await _settle(async_session) == 2
    assert await _modes(async_session) == {
        "mac-2026-05-31": "api_billed",
        "mac-2026-06-01": "subscription",
        "mac-2026-08-31": "subscription",
        "mac-2026-09-01": "api_billed",
        "pc-2026-07-01": "api_billed",
        "fixed-2026-07-01": "api_billed",
    }

    # For all computers, and shorter: both directions are corrected.
    entry.machines, entry.starts_on = None, date(2026, 7, 1)
    assert await _settle(async_session) == 2
    modes = await _modes(async_session)
    assert modes["mac-2026-06-01"] == "api_billed"
    assert modes["pc-2026-07-01"] == "subscription"
    assert await _settle(async_session) == 0


async def test_the_amount_moves_and_the_daily_totals_follow(async_session: AsyncSession) -> None:
    await _use(async_session, "mac", "2026-07-01", "2026-07-02")
    await _modes(async_session)
    async_session.add(_entry(starts_on=date(2026, 7, 2)))
    assert await _settle(async_session) == 1
    rollup = models.DailyRollup
    rows = await async_session.execute(
        sa.select(rollup.day, rollup.billing_mode, rollup.cost_usd, rollup.subscription_value_usd)
        .order_by(rollup.day)
    )
    assert [tuple(row) for row in rows] == [
        (date(2026, 7, 1), "api_billed", Decimal(1), None),
        (date(2026, 7, 2), "subscription", None, Decimal(1)),
    ]


async def test_a_day_without_its_events_keeps_its_totals(async_session: AsyncSession) -> None:
    await _use(async_session, "mac", "2026-07-01")
    await _modes(async_session)
    async_session.add_all([_entry(), models.PurgedDay(day=date(2026, 7, 1))])
    assert await _settle(async_session) == 0
    modes = list(await async_session.scalars(sa.select(models.DailyRollup.billing_mode)))
    assert modes == ["api_billed"]


async def _reports_limits(session: AsyncSession, machine: str) -> None:
    session.add(
        models.LimitSnapshot(
            provider="anthropic", machine=machine, ts=_NOW, window_kind="five_hour",
            utilization_pct=1, provenance="official", raw={},
        )
    )
    await session.commit()


async def test_an_ended_subscription_ends_also_where_limits_were_reported(
    async_session: AsyncSession,
) -> None:
    await _reports_limits(async_session, "pc")
    await _use(async_session, "pc", "2026-05-01", "2026-06-01", "2026-12-02")
    assert set((await _modes(async_session)).values()) == {"subscription"}
    async_session.add(_entry(ends_on=date(2026, 12, 1)))
    await _settle(async_session)
    assert await _modes(async_session) == {
        "pc-2026-05-01": "subscription",  # Before the first entry: not known.
        "pc-2026-06-01": "subscription",
        "pc-2026-12-02": "api_billed",
    }


async def test_a_change_during_the_booking_is_not_lost(async_session: AsyncSession) -> None:
    await _use(async_session, "mac", "2026-07-01")
    await _modes(async_session)
    async_session.add(_entry())
    await request_settlement(async_session, "anthropic", _NOW)
    await async_session.commit()
    factory = async_sessionmaker(async_session.bind, expire_on_commit=False)
    before = await async_session.scalar(sa.select(models.AppSetting.value).where(
        models.AppSetting.key == "subscriptions.settle.anthropic"))
    await request_settlement(async_session, "anthropic", _NOW)
    after = await async_session.scalar(sa.select(models.AppSetting.value).where(
        models.AppSetting.key == "subscriptions.settle.anthropic"))
    assert before != after  # So the run that saw ``before`` leaves the request in place.
    await async_session.commit()
    assert await settle_requested(factory, {}, ()) == 1
    assert await settle_requested(factory, {}, ()) == 0


async def test_usage_that_comes_later_is_covered_at_once(async_session: AsyncSession) -> None:
    async_session.add(_entry())
    await _use(async_session, "mac", "2026-07-01")
    assert await _modes(async_session) == {"mac-2026-07-01": "subscription"}


def test_the_price_follows_the_days_of_each_month() -> None:
    entry = _entry(starts_on=date(2026, 6, 16), ends_on=date(2026, 8, 31))
    assert paid(entry, date(2026, 1, 1), date(2026, 12, 31)) == Decimal(250)
    assert paid(entry, date(2026, 7, 1), date(2026, 7, 31)) == Decimal(100)
    assert paid(entry, date(2026, 9, 1), date(2026, 9, 30)) == 0
    assert paid(_entry(price_monthly_usd=None), date(2026, 7, 1), date(2026, 7, 31)) == 0


async def test_only_usage_on_paid_days_is_compared_with_the_price(
    async_session: AsyncSession,
) -> None:
    await _use(async_session, "mac", "2026-06-30", "2026-07-01", "2026-07-02")
    async_session.add_all(
        [
            _entry(starts_on=date(2026, 6, 1), ends_on=date(2026, 6, 30)),
            _entry(provider="openai", plan="ChatGPT Pro", price_monthly_usd=None),
        ]
    )
    await async_session.commit()
    await _modes(async_session)
    await async_session.execute(
        sa.update(models.DailyRollup).values(subscription_value_usd=Decimal(300))
    )
    rows = await subscription_value(
        async_session, date(2026, 6, 1), date(2026, 7, 31), date(2026, 12, 30)
    )
    claude, chatgpt = rows
    assert claude.paid_usd == Decimal(100)
    assert (claude.value_usd, claude.value_outside_usd) == (Decimal(300), Decimal(600))
    assert claude.multiple == pytest.approx(3)
    assert (chatgpt.multiple, chatgpt.unpriced_plans) == (None, ("ChatGPT Pro",))
    # What is still to come has not been paid.
    async_session.add(_entry(provider="zai", starts_on=date(2026, 12, 1)))
    future = await subscription_value(
        async_session, date(2026, 12, 1), date(2026, 12, 31), date(2026, 12, 1)
    )
    assert {r.provider: r.paid_usd for r in future}["zai"] == Decimal("3.23")


class TestDetection:
    """What a collector says about the plan of a sign-in."""

    async def _say(
        self, session: AsyncSession, label: str, day: float, account: str | None = "a",
        provider: str = "anthropic", machine: str = "pc",
    ) -> bool:
        seen_at = _NOW + timedelta(days=day)
        changed = await observe_plan(
            session, provider, label, account, machine, seen_at, max(seen_at, _NOW)
        )
        await session.commit()
        return changed

    async def _list(self, session: AsyncSession) -> list[tuple[str, str, str | None]]:
        return [
            (e.plan, e.starts_on.isoformat(), e.ends_on.isoformat() if e.ends_on else None)
            for e in reversed(await list_subscriptions(session))
        ]

    async def test_a_plan_is_entered_from_the_first_usage_on(
        self, async_session: AsyncSession
    ) -> None:
        await _use(async_session, "mac", "2026-06-05", "2026-07-01")
        assert set((await _modes(async_session)).values()) == {"api_billed"}
        assert await self._say(async_session, _MAX5, 0)
        assert not await self._say(async_session, _MAX5, 0.1)
        assert await self._list(async_session) == [("Claude Max 5x", "2026-06-05", None)]
        await _settle(async_session)
        assert set((await _modes(async_session)).values()) == {"subscription"}

    @pytest.mark.parametrize("account", ["a", None])
    async def test_switching_back_and_forth_keeps_every_period(
        self, async_session: AsyncSession, account: str | None
    ) -> None:
        for day, plan in ((0, _MAX5), (10, _MAX20), (40, _MAX5)):
            assert await self._say(async_session, plan, day, account)
        assert await self._list(async_session) == [
            ("Claude Max 5x", "2026-12-30", "2027-01-08"),
            ("Claude Max 20x", "2027-01-09", "2027-02-07"),
            ("Claude Max 5x", "2027-02-08", None),
        ]

    async def test_a_switch_ends_an_entry_that_the_owner_made(
        self, async_session: AsyncSession
    ) -> None:
        async_session.add(_entry(plan="Max yearly", price_monthly_usd=Decimal(90)))
        for day in range(3):  # Under its own name it stays.
            assert not await self._say(async_session, _MAX5, day)
        assert await self._say(async_session, _MAX20, 5)
        assert await self._list(async_session) == [
            ("Max yearly", "2026-06-01", "2027-01-03"),
            ("Claude Max 20x", "2027-01-04", None),
        ]
        assert await self._say(async_session, _MAX5, 9)

    @pytest.mark.parametrize("account", ["a", None])
    async def test_an_old_sign_in_does_not_undo_what_the_owner_entered(
        self, async_session: AsyncSession, account: str | None
    ) -> None:
        """The page knows of the new plan before the sign-in does."""
        await self._say(async_session, _MAX5, 0, account)
        (first,) = await list_subscriptions(async_session)
        first.ends_on = date(2027, 1, 8)
        async_session.add(_entry(plan="Claude Max 20x", starts_on=date(2027, 1, 9)))
        await async_session.commit()
        kept = [
            ("Claude Max 5x", "2026-12-30", "2027-01-08"), ("Claude Max 20x", "2027-01-09", None),
        ]
        for day in (10, 10.5, 11, 12):
            assert not await self._say(async_session, _MAX5, day, account)
        # Then the sign-in catches up, and another computer still later.
        assert not await self._say(async_session, _MAX20, 13, account)
        assert not await self._say(async_session, _MAX5, 13.5, account, machine="laptop")
        assert not await self._say(async_session, _MAX20, 14, account, machine="laptop")
        assert await self._list(async_session) == kept

    async def test_what_the_owner_ended_or_removed_stays_so(
        self, async_session: AsyncSession
    ) -> None:
        async_session.add(_entry(ends_on=date(2026, 12, 1)))
        assert not await self._say(async_session, _MAX5, 0)
        await async_session.execute(sa.update(models.Subscription).values(dismissed=True))
        assert not await self._say(async_session, _MAX5, 1)
        assert not await self._say(async_session, _MAX5, 1, machine="laptop")
        assert await list_subscriptions(async_session) == []
        # A real change of plan is news again.
        assert await self._say(async_session, _MAX20, 2)

    async def test_two_accounts_are_two_subscriptions(
        self, async_session: AsyncSession
    ) -> None:
        async_session.add(_entry(provider="openai", plan="ChatGPT Plus"))
        assert not await self._say(async_session, "plus", 0, "a", "openai")  # That one.
        assert await self._say(async_session, "pro", 0, "b", "openai")
        assert await self._say(async_session, "pro", 3, "a", "openai")
        entries = await list_subscriptions(async_session)
        assert {(e.account, e.plan, e.ends_on is None) for e in entries} == {
            ("a", "ChatGPT Plus", False), ("a", "ChatGPT Pro", True), ("b", "ChatGPT Pro", True),
        }

    @pytest.mark.parametrize("accounts", [(None, None), ("a", "a")])
    async def test_computers_that_name_different_plans_do_not_take_turns(
        self, async_session: AsyncSession, accounts: tuple[str | None, str | None]
    ) -> None:
        assert await self._say(async_session, _MAX5, 0, accounts[0], machine="pc")
        for day in range(6):
            assert not await self._say(
                async_session, _MAX20, day + 0.2, accounts[1], machine="laptop"
            )
            assert not await self._say(async_session, _MAX5, day + 0.4, accounts[0], machine="pc")
        assert await self._list(async_session) == [("Claude Max 5x", "2026-12-30", None)]

    async def test_a_report_that_arrives_late_says_nothing_about_today(
        self, async_session: AsyncSession
    ) -> None:
        await self._say(async_session, _MAX5, 0)
        await self._say(async_session, _MAX20, 5)
        before = await self._list(async_session)
        assert not await self._say(async_session, _MAX5, 3)
        assert await self._list(async_session) == before

    async def test_another_computer_does_not_end_the_plan_of_the_owner(
        self, async_session: AsyncSession
    ) -> None:
        async_session.add(_entry(plan="Claude Max 20x"))
        for account in ("b", None):
            for day, label in ((0, "pro"), (5, _MAX5), (6, "free"), (7, "pro")):
                assert not await self._say(async_session, label, day, account)
        assert await self._list(async_session) == [("Claude Max 20x", "2026-06-01", None)]

    @pytest.mark.parametrize("account", ["a", None])
    async def test_the_owners_name_for_the_new_plan_is_kept(
        self, async_session: AsyncSession, account: str | None
    ) -> None:
        await self._say(async_session, _MAX5, 0, account)
        (first,) = await list_subscriptions(async_session)
        first.ends_on = date(2026, 12, 30)
        async_session.add(
            _entry(plan="Max 20 yearly", starts_on=date(2026, 12, 31), account=account)
        )
        assert not await self._say(async_session, _MAX20, 8, account)
        assert (await self._list(async_session))[-1] == ("Max 20 yearly", "2026-12-31", None)

    async def test_a_planned_change_that_comes_early_is_moved(
        self, async_session: AsyncSession
    ) -> None:
        await self._say(async_session, _MAX5, 0)
        (first,) = await list_subscriptions(async_session)
        first.ends_on = date(2027, 1, 4)
        async_session.add(_entry(plan="Claude Max 20x", starts_on=date(2027, 1, 5)))
        assert await self._say(async_session, _MAX20, 4)
        assert await self._list(async_session) == [
            ("Claude Max 5x", "2026-12-30", "2027-01-02"), ("Claude Max 20x", "2027-01-03", None),
        ]

    async def test_an_ended_plan_of_one_account_does_not_hide_another(
        self, async_session: AsyncSession
    ) -> None:
        async_session.add(
            _entry(provider="openai", plan="ChatGPT Plus", account="a", ends_on=date(2026, 12, 1))
        )
        assert not await self._say(async_session, "plus", 0, "a", "openai")
        assert await self._say(async_session, "plus", 0, "b", "openai", "laptop")

    async def test_a_plan_that_is_given_up_ends(self, async_session: AsyncSession) -> None:
        await self._say(async_session, _MAX5, 0)
        assert await self._say(async_session, "free", 5)
        assert await self._list(async_session) == [("Claude Max 5x", "2026-12-30", "2027-01-03")]

    @pytest.mark.parametrize("label", ["free", "", " None "])
    async def test_no_plan_is_no_subscription(
        self, async_session: AsyncSession, label: str
    ) -> None:
        assert not await self._say(async_session, label, 0)

    def test_an_unknown_plan_keeps_its_name_and_has_no_price(self) -> None:
        plan = plan_from_label("anthropic", "default_claude_max_50x")
        assert plan is not None
        assert (plan.name, plan.price_monthly_usd) == ("default_claude_max_50x", None)


class TestApi:
    """The routes behind the page."""

    def test_an_entry_can_be_made_changed_and_removed(
        self, client: TestClient, auth: dict[str, str]
    ) -> None:
        made = client.post(_URL, json=_body(), headers=auth)
        assert made.status_code == 201
        entry = made.json()
        assert entry["machines"] == [] and entry["detected"] is False
        body = _body(price_monthly_usd=None, ends_on="2026-07-31", machines=["mac"])
        changed = client.put(f"{_URL}/{entry['id']}", json=body, headers=auth).json()
        assert (changed["price_monthly_usd"], changed["ends_on"]) == (None, "2026-07-31")
        assert client.delete(f"{_URL}/{entry['id']}", headers=auth).status_code == 204
        assert client.get(_URL, headers=auth).json()["subscriptions"] == []
        assert client.put(f"{_URL}/{entry['id']}", json=body, headers=auth).status_code == 404

    def test_the_next_plan_ends_the_one_before_in_one_step(
        self, client: TestClient, auth: dict[str, str]
    ) -> None:
        def entries() -> dict[str, str | None]:
            found = client.get(_URL, headers=auth).json()["subscriptions"]
            return {e["plan"]: e["ends_on"] for e in found}

        first = client.post(_URL, json=_body(), headers=auth).json()
        follow = _body(plan="Claude Max 20x", starts_on="2026-06-01", replaces=first["id"])
        assert client.post(_URL, json=follow, headers=auth).status_code == 400
        assert client.post(_URL, json=follow | {"replaces": 99}, headers=auth).status_code == 404
        assert entries() == {"Claude Max 5x": None}
        follow["starts_on"] = "2026-09-01"
        assert client.post(_URL, json=follow, headers=auth).status_code == 201
        assert entries() == {"Claude Max 5x": "2026-08-31", "Claude Max 20x": None}

    @pytest.mark.parametrize(
        "wrong",
        [
            {"ends_on": "2026-05-31"}, {"price_monthly_usd": -1}, {"plan": ""},
            {"price_monthly_usd": "NaN"}, {"starts_on": "soon"}, {"note": "x"},
            {"ends_on": "9999-12-31"}, {"starts_on": "0001-01-01"},
        ],
    )
    def test_nonsense_is_refused(
        self, client: TestClient, auth: dict[str, str], wrong: dict[str, Any]
    ) -> None:
        assert client.post(_URL, json=_body(**wrong), headers=auth).status_code == 422

    def test_a_reader_may_look_but_not_change(
        self, client: TestClient, auth: dict[str, str]
    ) -> None:
        minted = client.post(
            "/api/v1/tokens", json={"label": "r", "scopes": ["query:read"]}, headers=auth
        ).json()
        reader = {"Authorization": f"Bearer {minted['token']}"}
        assert client.get(_URL, headers=reader).status_code == 200
        assert client.post(_URL, json=_body(), headers=reader).status_code == 403
        assert client.delete(f"{_URL}/1", headers=reader).status_code == 403
        assert client.get(_URL).status_code == 401

    def test_a_collector_report_enters_the_plan(
        self, client: TestClient, auth: dict[str, str]
    ) -> None:
        snapshot = {
            "schema_version": 2, "provider": "anthropic", "window_kind": "five_hour",
            "ts": "2026-12-30T08:00:00Z", "utilization_pct": 3, "machine": "pc",
            "plan": _MAX20, "plan_account": "abc",
            "source": {"type": "collector", "name": "collector", "version": "0.3.0",
                       "instance_id": "pc"},
        }
        body = {"schema_version": 2, "snapshots": [snapshot]}
        assert client.post("/api/v2/ingest/limits", json=body, headers=auth).status_code == 200
        (entry,) = client.get(_URL, headers=auth).json()["subscriptions"]
        assert (entry["plan"], entry["price_monthly_usd"], entry["detected"]) == (
            "Claude Max 20x", "200.00", True,
        )
        cost = client.get("/api/v1/cost", headers=auth).json()
        assert cost["subscription_monthly_usd"] == 200


def test_a_source_that_is_put_away_returns_when_it_reports(
    client: TestClient, auth: dict[str, str]
) -> None:
    def report(name: str) -> None:
        event = {
            "schema_version": 2, "event_id": f"{name}-{datetime.now(UTC).timestamp()}",
            "event_kind": "attempt", "finality": "final", "sequence": 0, "provider": "openai",
            "native_model": "gpt-5", "ts_started": "2026-12-30T08:00:00Z", "output_tokens": 5,
            "source": {"type": "sdk", "name": name, "version": "1"},
        }
        body = {"schema_version": 2, "events": [event]}
        assert client.post("/api/v2/ingest/events", json=body, headers=auth).status_code == 200

    def names(query: str = "") -> list[str]:
        return [s["name"] for s in client.get(f"/api/v2/sources{query}", headers=auth).json()]

    report("old")
    report("new")
    old = client.get("/api/v2/sources", headers=auth).json()[0]
    done = client.patch(f"/api/v2/sources/{old['id']}", json={"archived": True}, headers=auth)
    assert done.status_code == 200
    assert names() == ["new"]
    assert names("?archived=true") == ["old"]
    # Its usage stays.
    query = "from=2026-12-30T00:00:00Z&to=2026-12-31T00:00:00Z&group_by=source"
    usage = client.get(f"/api/v2/usage?{query}", headers=auth).json()
    assert {row["key"] for row in usage["rows"]} == {"old", "new"}
    report("old")
    assert sorted(names()) == ["new", "old"]


def test_daily_totals_can_be_read_for_all_time(
    client: TestClient, auth: dict[str, str]
) -> None:
    """The page asks for "All"; only raw events are bound to a year."""
    url = "/api/v2/rollups?from=2020-01-01&to=2026-12-30"
    assert client.get(url, headers=auth).status_code == 200
    backwards = "/api/v2/rollups?from=2026-12-30&to=2026-01-01"
    assert client.get(backwards, headers=auth).status_code == 400
