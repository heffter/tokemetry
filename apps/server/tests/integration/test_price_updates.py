"""Prices without manual work: shipped with the server, updated every day."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from conftest import make_v1_event
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tokemetry_core.pricing.sources.curated import curated_rate_cards
from tokemetry_core.pricing.sources.snapshot import load_snapshot
from tokemetry_server.app import create_app
from tokemetry_server.config import Settings
from tokemetry_server.db import models
from tokemetry_server.services import litellm_sync
from tokemetry_server.services.cost_worker import sweep_uncosted_costs
from tokemetry_server.services.litellm_sync import (
    PriceListError,
    import_rate_cards_from_data,
)
from tokemetry_server.services.price_updates import (
    CHANGED_KEY,
    CHECKED_KEY,
    HELD_BACK_KIND,
    apply_price_list,
    load_shipped_prices,
    recorded_time,
    update_prices_if_due,
)
from tokemetry_server.services.pricing_import import compute_import_diff

_NOW = datetime(2026, 7, 10, 12, tzinfo=UTC)
_DAY = timedelta(days=1)
#: Hand-verified prices that every import adds to the list.
_CURATED = len(curated_rate_cards(date(2026, 1, 1)))
#: Prices of the one model in :func:`_list`.
_UNITS = 3


def _list(price: float | str = 1e-06, model: str = "gpt-test") -> dict[str, Any]:
    return {
        model: {
            "litellm_provider": "openai",
            "input_cost_per_token": price,
            "output_cost_per_token": 5e-06,
            "cache_read_input_token_cost": 1e-07,
        }
    }


def _event(event_id: str, ts: datetime, model: str = "gpt-test") -> models.UsageEventV2:
    event: models.UsageEventV2 = make_v1_event(
        provider="openai", event_id=event_id, model=model, ts=ts, input_tokens=1_000_000
    )
    return event


async def _amounts(session: AsyncSession) -> dict[str, Decimal | None]:
    cost = models.ComputedCost
    session.expire_all()
    rows = await session.execute(
        sa.select(cost.event_id, cost.amount).where(cost.active.is_(True))
    )
    return {row[0]: row[1] for row in rows.all()}


async def _price(session: AsyncSession) -> None:
    await sweep_uncosted_costs(session)
    await session.commit()


async def _apply(session: AsyncSession, data: dict[str, Any], now: datetime) -> Any:
    update = await apply_price_list(session, data, now)
    await session.commit()
    return update


async def test_a_new_server_knows_the_prices_of_every_provider(
    async_session: AsyncSession,
) -> None:
    assert await load_shipped_prices(async_session, _NOW)
    providers = set(
        (await async_session.execute(sa.select(models.RateCard.provider).distinct())).scalars()
    )
    assert {
        "anthropic", "azure", "bedrock", "cohere", "deepseek", "google", "groq", "mistral",
        "moonshot", "openai", "openrouter", "perplexity", "together", "vertex", "xai", "zai",
    } == providers
    # Also for usage from before the installation, which collectors send first.
    async_session.add(_event("old", _NOW - 90 * _DAY, "gpt-5"))
    await _price(async_session)
    assert (await _amounts(async_session))["old"]
    # Never a second time.
    assert not await load_shipped_prices(async_session, _NOW)


async def test_usage_that_waited_for_a_price_gets_it(async_session: AsyncSession) -> None:
    async_session.add(_event("waiting", _NOW - 30 * _DAY))
    await _price(async_session)
    assert await _amounts(async_session) == {"waiting": None}

    update = await _apply(async_session, _list(), _NOW)
    assert (update.added, update.waiting_events) == (_CURATED + _UNITS, 1)
    await _price(async_session)
    assert await _amounts(async_session) == {"waiting": Decimal("1")}


async def test_a_new_price_applies_from_its_day_on(async_session: AsyncSession) -> None:
    await _apply(async_session, _list(1e-06), _NOW)
    update = await _apply(async_session, _list(2e-06), _NOW + 10 * _DAY)
    assert (update.added, update.changed) == (0, 1)
    async_session.add_all(
        [_event("before", _NOW + 5 * _DAY), _event("after", _NOW + 11 * _DAY)]
    )
    await _price(async_session)
    assert await _amounts(async_session) == {"before": Decimal("1"), "after": Decimal("2")}

    again = await _apply(async_session, _list(2e-06), _NOW + 12 * _DAY)
    assert (again.added, again.changed) == (0, 0)


async def test_a_price_of_the_owner_is_never_replaced(async_session: AsyncSession) -> None:
    async_session.add(
        models.RateCard(
            provider="openai", native_model="gpt-test", unit_type="input_token",
            effective_from=date(2026, 1, 1), currency="USD", mode="realtime",
            unit_price=Decimal("0.000007"), source="manual", priority=0, override=False,
            created_at=_NOW,
        )
    )
    await async_session.commit()
    update = await _apply(async_session, _list(), _NOW)
    assert update.added == _CURATED + _UNITS - 1
    async_session.add(_event("e", _NOW))
    await _price(async_session)
    assert await _amounts(async_session) == {"e": Decimal("7")}


@pytest.mark.parametrize("wrong", [1e-03, 1e-09, 0, -1e-06, "NaN", 5])
async def test_an_unbelievable_price_is_held_back(
    async_session: AsyncSession, wrong: float | str
) -> None:
    await _apply(async_session, _list(1e-06), _NOW)
    update = await _apply(async_session, _list(wrong), _NOW + _DAY)
    assert (update.changed, update.held_back) == (0, 1)
    record = (await async_session.execute(sa.select(models.DataQualityEvent))).scalars().one()
    assert record.kind == HELD_BACK_KIND
    async_session.add(_event("e", _NOW + 2 * _DAY))
    await _price(async_session)
    assert await _amounts(async_session) == {"e": Decimal("1")}


def _client(answer: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


async def test_a_check_is_due_once_a_day_also_after_a_restart(
    async_session: AsyncSession,
) -> None:
    calls: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert "authorization" not in request.headers
        return httpx.Response(200, json=_list())

    factory = async_sessionmaker(async_session.bind, expire_on_commit=False)
    async with _client(answer) as client:
        first = await update_prices_if_due(factory, client, _DAY, _NOW)
        assert first is not None
        assert first.added == _CURATED + _UNITS
        assert await update_prices_if_due(factory, client, _DAY, _NOW + _DAY / 2) is None
        later = await update_prices_if_due(factory, client, _DAY, _NOW + _DAY)
        assert later is not None
        assert later.added == 0
    assert len(calls) == 2
    async_session.expire_all()
    assert await recorded_time(async_session, CHECKED_KEY) == _NOW + _DAY
    assert await recorded_time(async_session, CHANGED_KEY) == _NOW


@pytest.mark.parametrize(
    "answer",
    [
        lambda _: httpx.Response(503),
        lambda _: httpx.Response(200, text="<html>sign in to the hotel wifi</html>"),
        lambda _: httpx.Response(200, json=[]),
        lambda _: httpx.Response(200, json={}),
        lambda _: httpx.Response(302, headers={"location": "http://192.168.1.1/"}),
        lambda _: httpx.Response(200, content=b"x" * 2_000),
    ],
)
async def test_a_failed_check_changes_nothing_and_is_repeated(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    monkeypatch.setattr(litellm_sync, "MAX_PRICE_LIST_BYTES", 1_000)
    await _apply(async_session, _list(), _NOW)
    factory = async_sessionmaker(async_session.bind, expire_on_commit=False)
    async with _client(answer) as client:
        with pytest.raises(PriceListError):
            await update_prices_if_due(factory, client, _DAY, _NOW)
    assert await recorded_time(async_session, CHECKED_KEY) is None
    count = await async_session.scalar(sa.select(sa.func.count()).select_from(models.RateCard))
    assert count == _CURATED + _UNITS


def test_the_server_does_it_by_itself(
    settings: Settings, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[int] = []

    async def fetch(_: httpx.AsyncClient) -> dict[str, Any]:
        fetched.append(1)
        return json.loads(json.dumps(_list(model="gpt-brand-new")))  # type: ignore[no-any-return]

    monkeypatch.setattr("tokemetry_server.services.price_updates.fetch_litellm_prices", fetch)
    monkeypatch.setattr("tokemetry_server.app._PRICE_FIRST_CHECK_SECONDS", 0.05)
    running = settings.model_copy(update={"price_updates_enabled": True})
    with TestClient(create_app(running)) as client:

        def cards(model: str) -> int:
            query = f"/api/v2/pricing?native_model={model}"
            return len(client.get(query, headers=auth).json())

        assert cards("gpt-5") > 0
        for _ in range(200):
            status = client.get("/api/v2/pricing/updates", headers=auth).json()
            if status["checked_at"]:
                break
        assert status["enabled"] is True
        assert status["changed_at"]
        assert cards("gpt-brand-new") == _UNITS
    assert fetched == [1]


def test_switched_off_it_leaves_prices_alone(client: TestClient, auth: dict[str, str]) -> None:
    assert client.get("/api/v2/pricing", headers=auth).json() == []
    status = client.get("/api/v2/pricing/updates", headers=auth).json()
    assert (status["enabled"], status["checked_at"]) == (False, None)


def test_a_price_entered_by_hand_reaches_the_usage_that_waited(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine
) -> None:
    event = {
        "schema_version": 2, "event_id": "e", "event_kind": "attempt", "finality": "final",
        "sequence": 0, "provider": "homemade", "native_model": "m1", "input_tokens": 10,
        "ts_started": "2026-07-10T10:00:00Z",
        "source": {"type": "sdk", "name": "s", "version": "1"},
    }
    body = {"schema_version": 2, "events": [event]}
    assert client.post("/api/v2/ingest/events", json=body, headers=auth).status_code == 200
    app: Any = client.app

    async def price() -> None:
        async with app.state.session_factory() as session:
            await _price(session)

    def cost() -> tuple[Any, ...]:
        assert client.portal is not None
        client.portal.call(price)
        with read_engine.connect() as conn:
            query = "SELECT cost_status, amount FROM computed_costs WHERE active"
            return tuple(conn.execute(sa.text(query)).one())

    assert cost()[0] == "unpriced"
    card = {
        "provider": "homemade", "native_model": "m1", "unit_type": "input_token",
        "effective_from": "2026-01-01", "unit_price": "0.5",
    }
    created = client.post("/api/v2/pricing", json=card, headers=auth)
    assert created.status_code == 201, created.text
    status, amount = cost()
    assert (status, float(amount)) == ("priced", 5.0)


# --- found by the review of 2026-12-29 ----------------------------------------


async def test_the_shipped_list_is_loaded_with_few_statements(
    async_session: AsyncSession,
) -> None:
    """A NAS answered only after minutes when every price was looked up by itself."""
    statements: list[str] = []
    bind: Any = async_session.bind
    sa.event.listen(
        bind.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2])
    )
    assert await load_shipped_prices(async_session, _NOW)
    assert len(statements) < 60


async def test_the_same_list_changes_nothing_on_another_day(async_session: AsyncSession) -> None:
    """Some listed prices have more digits than are stored."""
    await load_shipped_prices(async_session, _NOW)
    await async_session.commit()
    for day in (1, 2):
        update = await _apply(async_session, load_snapshot(), _NOW + day * _DAY)
        assert (update.added, update.changed, update.held_back) == (0, 0, 0)


async def test_only_usage_that_a_new_price_can_serve_is_priced_again(
    async_session: AsyncSession,
) -> None:
    async_session.add_all(
        [_event("other", _NOW, "nobody-lists-this"), _event("dated", _NOW, "gpt-test-20260101")]
    )
    await _price(async_session)
    update = await _apply(async_session, _list(), _NOW)
    assert update.waiting_events == 1
    await _price(async_session)
    assert await _amounts(async_session) == {"other": None, "dated": Decimal("1")}


async def _card(session: AsyncSession, **fields: Any) -> None:
    values: dict[str, Any] = {
        "provider": "openai", "native_model": "gpt-test", "unit_type": "input_token",
        "effective_from": date(2026, 1, 1), "currency": "USD", "mode": "realtime",
        "unit_price": Decimal("0.000001"), "source": "litellm", "priority": 0,
        "override": False, "created_at": _NOW, **fields,
    }
    session.add(models.RateCard(**values))
    await session.commit()


async def test_usage_from_before_an_import_by_hand_gets_its_price(
    async_session: AsyncSession,
) -> None:
    """Such an import began on its own day; a second computer brings older usage."""
    await _card(async_session, effective_from=date(2026, 7, 1), effective_to=date(2026, 7, 5))
    await _card(async_session, effective_from=date(2026, 7, 6), unit_price=Decimal("0.000002"))
    async_session.add_all(
        [_event("before", datetime(2026, 3, 1, tzinfo=UTC)), _event("after", _NOW)]
    )
    await _price(async_session)
    assert await _amounts(async_session) == {"before": None, "after": Decimal("2")}

    await _apply(async_session, _list(2e-06), _NOW)
    await _price(async_session)
    assert await _amounts(async_session) == {"before": Decimal("1"), "after": Decimal("2")}


@pytest.mark.parametrize(
    "special",
    [
        {"service_tier": "priority"},
        {"mode": "batch"},
        {"effective_to": date(2026, 2, 1), "priority": 5},
    ],
)
async def test_a_special_price_of_the_owner_does_not_freeze_the_normal_one(
    async_session: AsyncSession, special: dict[str, Any]
) -> None:
    await _card(async_session)
    await _card(async_session, source="manual", unit_price=Decimal("0.5"), **special)
    update = await _apply(async_session, _list(2e-06), _NOW)
    assert update.changed == 1


@pytest.mark.parametrize("broken", ["abc", "", True, [], {}, None])
async def test_a_malformed_entry_does_not_stop_the_others(
    async_session: AsyncSession, broken: Any
) -> None:
    data = {
        **_list(broken, "gpt-broken"),
        "odd-provider": {"litellm_provider": ["openai"], "input_cost_per_token": 1},
        "not-an-entry": 7,
        **_list(),
    }
    update = await _apply(async_session, data, _NOW)
    assert update.added == _CURATED + _UNITS


async def _v1_prices(session: AsyncSession) -> list[tuple[date, float, str]]:
    session.expire_all()
    table = models.Pricing
    rows = await session.execute(
        sa.select(table.effective_date, table.input_per_mtok, table.source)
        .where(table.model == "claude-test")
        .order_by(table.effective_date)
    )
    return [(row[0], float(row[1]), row[2]) for row in rows.all()]


async def test_the_old_price_table_follows_the_same_rules(async_session: AsyncSession) -> None:
    def listed(price: float) -> dict[str, Any]:
        entry = _list(price)["gpt-test"] | {"litellm_provider": "anthropic"}
        return {"claude-test": entry}

    await _apply(async_session, listed(1e-06), _NOW)
    await _apply(async_session, listed(2e-06), _NOW + _DAY)
    await _apply(async_session, listed(2e-03), _NOW + 2 * _DAY)  # held back
    first = (date(2025, 1, 1), 1.0, "litellm")
    second = ((_NOW + _DAY).date(), 2.0, "litellm")
    assert await _v1_prices(async_session) == [first, second]

    await async_session.execute(sa.update(models.Pricing).values(source="manual"))
    await async_session.commit()
    await _apply(async_session, listed(3e-06), _NOW + 3 * _DAY)
    assert len(await _v1_prices(async_session)) == 2


async def test_an_event_priced_during_an_update_is_not_forgotten(
    async_session: AsyncSession,
) -> None:
    """The cost worker looked before the update and wrote its result after it."""
    async_session.add(_event("missed", _NOW))
    await _price(async_session)
    await async_session.execute(sa.update(models.ComputedCost).values(active=False))
    await _apply(async_session, _list(), _NOW)
    await async_session.execute(sa.update(models.ComputedCost).values(active=True))
    await async_session.commit()

    update = await _apply(async_session, _list(), _NOW + _DAY)
    assert update.waiting_events == 1
    await _price(async_session)
    assert await _amounts(async_session) == {"missed": Decimal("1")}
    assert (await _apply(async_session, _list(), _NOW + 2 * _DAY)).waiting_events == 0


@pytest.mark.parametrize("name", ["mistralai", "gemini", "vertex_ai"])
async def test_another_spelling_of_a_provider_has_the_same_price(
    async_session: AsyncSession, name: str
) -> None:
    models_of = {
        "mistralai": "mistral-large-latest", "gemini": "gemini-2.5-flash",
        "vertex_ai": "gemini-2.5-flash",
    }
    event = _event("e", _NOW, models_of[name])
    event.provider = name
    async_session.add(event)
    await _price(async_session)
    assert await _amounts(async_session) == {"e": None}
    update = await apply_price_list(async_session, load_snapshot(), _NOW)
    await async_session.commit()
    assert update.waiting_events == 1
    await _price(async_session)
    assert (await _amounts(async_session))["e"]


async def test_a_model_without_a_listed_price_is_not_free(async_session: AsyncSession) -> None:
    data = _list()
    for name in ("gpt-unknown-price", "gpt-really:free"):
        data[name] = {
            "litellm_provider": "openai", "input_cost_per_token": 0, "output_cost_per_token": 0,
        }
    await _apply(async_session, data, _NOW)
    names = set(
        (await async_session.execute(sa.select(models.RateCard.native_model))).scalars()
    )
    assert "gpt-unknown-price" not in names
    assert "gpt-really:free" in names


@pytest.mark.parametrize("broken", ["abc", [1], True])
async def test_a_malformed_anthropic_price_does_not_stop_the_update(
    async_session: AsyncSession, broken: Any
) -> None:
    entry = _list()["gpt-test"] | {
        "litellm_provider": "anthropic", "cache_read_input_token_cost": broken,
    }
    update = await _apply(async_session, {"claude-odd": entry}, _NOW)
    assert update.added > _CURATED


async def test_a_manual_import_reads_the_cards_at_once(async_session: AsyncSession) -> None:
    await load_shipped_prices(async_session, _NOW)
    await async_session.commit()
    statements: list[str] = []
    bind: Any = async_session.bind
    sa.event.listen(
        bind.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2])
    )
    rows = import_rate_cards_from_data(load_snapshot(), _NOW.date(), _NOW)
    diff = await compute_import_diff(async_session, rows, _NOW.date())
    assert (diff.new_count, diff.superseded_count) == (0, 0)
    assert len(statements) < 10
