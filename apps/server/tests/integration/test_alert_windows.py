"""Alerts on the limit windows of every provider, one per window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_server.db import models
from tokemetry_server.services.alerting.engine import AlertEngine
from tokemetry_server.services.alerting.notifiers import Notifier
from tokemetry_server.services.alerting.rules import ANY_WINDOW, evaluate_predictions
from tokemetry_server.services.alerting.seed import seed_default_alert_rules
from tokemetry_server.services.registries import seed_default_providers

_NOW = datetime(2026, 7, 9, 16, 0, tzinfo=UTC)


class _Inbox(Notifier):
    """Collects the titles of what was sent."""

    name = "ntfy"

    def __init__(self) -> None:
        self.titles: list[str] = []
        self.bodies: list[str] = []

    def is_configured(self) -> bool:
        return True

    async def send(self, title: str, body: str, severity: str = "info") -> bool:
        self.titles.append(title)
        self.bodies.append(body)
        return True

    def take(self) -> list[str]:
        titles, self.titles = self.titles, []
        return titles


def _reading(
    provider: str, window: str, pct: float, ts: datetime = _NOW, resets_in: float | None = 48,
    machine: str = "box-1",
) -> models.LimitSnapshot:
    return models.LimitSnapshot(
        provider=provider, window_kind=window, utilization_pct=pct, ts=ts, machine=machine,
        resets_at=None if resets_in is None else _NOW + timedelta(hours=resets_in),
        provenance="official",
    )


def _rising(provider: str, window: str, pct: float, per_hour: float) -> list[models.LimitSnapshot]:
    """Readings of the last hour, one every ten minutes, ending at ``pct``."""
    return [
        _reading(provider, window, pct - per_hour * m / 60, _NOW - timedelta(minutes=m))
        for m in range(60, -1, -10)
    ]


async def _run(
    session: AsyncSession, engine: AlertEngine, now: datetime = _NOW
) -> None:
    await engine.run(session, now=now)
    await session.commit()


def _any_limit(**fields: Any) -> models.AlertRule:
    return models.AlertRule(
        name="Any limit", kind="limit_pct", window_kind=ANY_WINDOW, channels=["ntfy"],
        cooldown_seconds=3600, enabled=True, **fields,
    )


async def test_default_rules_warn_users_of_every_provider_once_per_window(
    async_session: AsyncSession,
) -> None:
    await seed_default_providers(async_session)
    await seed_default_alert_rules(async_session)
    async_session.add_all([
        _reading("openai", "primary", 85),
        _reading("openai", "primary", 84, machine="box-2"),  # the same limit
        _reading("openai", "secondary", 20),
        _reading("zai", "prompt_5h", 97),
        # Nothing to warn about: fills every minute, and has reset since.
        _reading("openai", "requests_per_minute", 99),
        _reading("acme", "daily", 99, _NOW - timedelta(days=9), resets_in=-1),
    ])
    await async_session.commit()

    inbox = _Inbox()
    engine = AlertEngine({"ntfy": inbox})
    await _run(async_session, engine)
    assert inbox.take() == ["OpenAI: Primary limit at 85%", "Z.ai: Prompts / 5h at 97%"]
    await _run(async_session, engine, _NOW + timedelta(minutes=5))
    assert inbox.take() == []


async def test_a_window_with_its_own_rule_is_left_to_that_rule(
    async_session: AsyncSession,
) -> None:
    async_session.add(_any_limit())
    async_session.add(models.AlertRule(
        name="Mine", kind="limit_pct", window_kind="primary", channels=["ntfy"],
        warn_threshold=50, enabled=True, config={"filters": {"provider": ["openai"]}},
    ))
    async_session.add_all([_reading("openai", "primary", 85), _reading("acme", "primary", 90)])
    await async_session.commit()

    inbox = _Inbox()
    await _run(async_session, AlertEngine({"ntfy": inbox}))
    assert sorted(inbox.take()) == ["acme: primary at 90%", "openai: primary at 85%"]


async def test_hovering_around_the_threshold_notifies_once_per_cooldown(
    async_session: AsyncSession,
) -> None:
    async_session.add(_any_limit())
    inbox = _Inbox()
    engine = AlertEngine({"ntfy": inbox})
    seen: list[list[str]] = []
    for minutes, pct in ((0, 81), (5, 79), (10, 81), (15, 79), (70, 82)):
        at = _NOW + timedelta(minutes=minutes)
        async_session.add(_reading("openai", "primary", pct, at))
        await async_session.commit()
        await _run(async_session, engine, at)
        seen.append(inbox.take())
    assert seen == [
        ["openai: primary at 81%"], ["Resolved: openai: primary"], [], [],
        ["openai: primary at 82%"],
    ]


async def test_predictions_cover_every_provider_and_name_the_window(
    async_session: AsyncSession,
) -> None:
    await seed_default_providers(async_session)
    async_session.add_all(_rising("openai", "primary", 80, 20))
    async_session.add_all(_rising("anthropic", "seven_day", 70, 10))
    async_session.add(models.AlertRule(
        name="Predicted exhaustion", kind="predicted_exhaustion", channels=["ntfy"], enabled=True,
    ))
    await async_session.commit()

    inbox = _Inbox()
    await _run(async_session, AlertEngine({"ntfy": inbox}))
    assert inbox.take() == [
        "OpenAI: Primary limit will run out early", "Anthropic: Weekly will run out early",
    ]
    assert "runs out in 1h 0m" in inbox.bodies[0]
    assert "before it resets in 2d 0h" in inbox.bodies[0]


async def test_prediction_rule_keeps_its_window_and_provider_as_filters(
    async_session: AsyncSession,
) -> None:
    async_session.add_all(_rising("openai", "primary", 80, 20))
    async_session.add_all(_rising("anthropic", "five_hour", 70, 10))
    await async_session.commit()

    async def keys(**fields: Any) -> list[str]:
        rule = models.AlertRule(name="p", kind="predicted_exhaustion", **fields)
        return [f.key for f in await evaluate_predictions(async_session, rule, _NOW)]

    assert await keys(window_kind="five_hour") == ["anthropic|five_hour"]
    assert await keys(config={"filters": {"provider": ["openai"]}}) == ["openai|primary"]
    assert len(await keys()) == 2


async def test_no_recovery_notice_when_the_limit_is_used_up(async_session: AsyncSession) -> None:
    async_session.add_all(_rising("openai", "primary", 80, 20))
    async_session.add(models.AlertRule(
        name="p", kind="predicted_exhaustion", channels=["ntfy"], enabled=True,
    ))
    await async_session.commit()
    inbox = _Inbox()
    engine = AlertEngine({"ntfy": inbox})
    await _run(async_session, engine)
    inbox.take()
    later = _NOW + timedelta(minutes=60)
    async_session.add(_reading("openai", "primary", 100, later))
    await async_session.commit()
    await _run(async_session, engine, later)
    assert inbox.take() == []


async def test_a_window_above_the_threshold_gets_one_message_with_the_forecast(
    async_session: AsyncSession,
) -> None:
    await seed_default_providers(async_session)
    await seed_default_alert_rules(async_session)
    async_session.add_all(_rising("openai", "primary", 70, 10))
    await async_session.commit()
    inbox = _Inbox()
    engine = AlertEngine({"ntfy": inbox})
    await _run(async_session, engine)
    assert inbox.take() == ["OpenAI: Primary limit will run out early"]

    later = _NOW + timedelta(minutes=30)
    async_session.add(_reading("openai", "primary", 85, later))
    await async_session.commit()
    await _run(async_session, engine, later)
    # The limit rule takes over: no forecast and no "resolved" beside it.
    assert inbox.take() == ["OpenAI: Primary limit at 85%"]
    assert "At the current pace it runs out in" in inbox.bodies[-1]


async def test_a_forecast_for_another_channel_is_still_sent(async_session: AsyncSession) -> None:
    async_session.add_all(_rising("openai", "primary", 85, 20))
    async_session.add(_any_limit())
    await async_session.commit()
    for channels, expected in ((["ntfy"], 0), (["telegram"], 1)):
        rule = models.AlertRule(name="p", kind="predicted_exhaustion", channels=channels)
        assert len(await evaluate_predictions(async_session, rule, _NOW)) == expected


async def test_a_rule_that_was_firing_before_the_upgrade_is_not_announced_again(
    async_session: AsyncSession,
) -> None:
    """Older versions kept no state per window, only one for the rule."""
    rule = _any_limit(state="firing", last_fired_at=_NOW - timedelta(minutes=10))
    async_session.add_all([rule, _reading("openai", "primary", 97)])
    await async_session.commit()
    inbox = _Inbox()
    engine = AlertEngine({"ntfy": inbox})
    await _run(async_session, engine)
    assert inbox.take() == []
    later = _NOW + timedelta(hours=1)
    async_session.add(_reading("openai", "primary", 97, ts=later))
    await _run(async_session, engine, later)
    assert len(inbox.take()) == 1
