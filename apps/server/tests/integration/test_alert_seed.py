"""Tests for default alert-rule seeding."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_server.db import models
from tokemetry_server.services.alerting.rules import ANY_WINDOW
from tokemetry_server.services.alerting.seed import seed_default_alert_rules


async def _rule_count(session: AsyncSession) -> int:
    return int(
        (await session.execute(select(func.count()).select_from(models.AlertRule))).scalar_one()
    )


async def test_default_rules_name_no_provider_or_window(async_session: AsyncSession) -> None:
    await seed_default_alert_rules(async_session)
    await async_session.commit()
    rules = (await async_session.execute(select(models.AlertRule))).scalars().all()
    assert [r.window_kind for r in rules if r.kind == "limit_pct"] == [ANY_WINDOW]
    assert all(not rule.config for rule in rules)


async def test_existing_rules_are_left_alone(async_session: AsyncSession) -> None:
    async_session.add(models.AlertRule(name="mine", kind="limit_pct", window_kind="five_hour"))
    await async_session.commit()
    assert await seed_default_alert_rules(async_session) == 0
    assert await _rule_count(async_session) == 1


async def test_seeds_defaults_when_empty(async_session: AsyncSession) -> None:
    added = await seed_default_alert_rules(async_session)
    await async_session.commit()
    assert added == 3
    assert await _rule_count(async_session) == 3


async def test_seeding_is_idempotent(async_session: AsyncSession) -> None:
    await seed_default_alert_rules(async_session)
    await async_session.commit()
    added_again = await seed_default_alert_rules(async_session)
    await async_session.commit()
    assert added_again == 0
    assert await _rule_count(async_session) == 3
