"""Cross-source merge of reports sharing one event id (OQ-001).

The aiProviderProxy gateway (v2 ingest) and the Claude Code transcript
collector (v1 ingest) both report the same upstream request under the same
``event_id`` -- the Anthropic request id. The server must keep exactly one
ledger row (no double counting), take every token number from one primary
report, coalesce the dimensions each source knows, resolve genuine conflicts by
source authority, record which sources reported the row, and keep the gateway's
logical request listing the attempt -- whichever report arrives first.

The payloads below are shaped like the reports observed live on 2026-12-11.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from tokemetry_server.app import sweep_costs_in_chunks
from tokemetry_server.config import Settings
from tokemetry_server.db import models
from tokemetry_server.db.session import create_engine, create_session_factory
from tokemetry_server.services.billing_mode import settle_known_plans

_EVENT_ID = "req_011Chv6q5GAJgd6YyAmEAwKi"
_LOGICAL_ID = "lr_01JF8W3Q2K9V7N4M6P5R8T0Y2Z"
_RANGE = {"from": "2026-12-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}
_GATEWAY_NAME = "aiproviderproxy"
_COLLECTOR_NAME = "collector"


def _gateway_event(**overrides: Any) -> dict[str, Any]:
    """The aiProviderProxy v2 report: routing facts, no transcript context."""
    event: dict[str, Any] = {
        "schema_version": 2,
        "event_id": _EVENT_ID,
        "event_kind": "attempt",
        "finality": "final",
        "sequence": 0,
        "provider": "anthropic",
        "logical_request_id": _LOGICAL_ID,
        "attempt_id": f"{_LOGICAL_ID}:0",
        "provider_request_id": _EVENT_ID,
        "requested_model": "claude-haiku-4-5",
        "routed_model": "claude-haiku-4-5",
        "native_model": "claude-haiku-4-5",
        "ts_started": "2026-12-11T10:00:00Z",
        "ts_completed": "2026-12-11T10:00:01.200000Z",
        "latency_ms": 1200,
        "streaming": True,
        "session_id": "gateway-session-1",
        "input_tokens": 12,
        "output_tokens": 345,
        "cache_read_tokens": 20000,
        "cache_write_short_tokens": 1500,
        "success": True,
        "service_tier": "standard",
        "provenance": "local_estimate",
        "routing": {"policy": "subscription-first", "attempt_index": 0},
        "source": {"type": "gateway", "name": _GATEWAY_NAME, "version": "2.1.0"},
        "extra": {"gateway": {"cost_estimate_usd": 0.0012}},
    }
    event.update(overrides)
    return event


def _collector_event(**overrides: Any) -> dict[str, Any]:
    """The transcript collector's v1 report: session/project, dated model id."""
    event: dict[str, Any] = {
        "event_id": _EVENT_ID,
        "provider": "anthropic",
        "native_model": "claude-haiku-4-5-20251001",
        "ts": "2026-12-11T10:00:00.500000Z",
        "session_id": "0b9c6a52-claude-session",
        "project": "aiProviderProxy",
        "input_tokens": 12,
        "output_tokens": 345,
        # Deliberately different from the gateway's 20000 so a test can tell
        # whose token numbers were kept (they must never be mixed or summed).
        "cache_read_tokens": 19990,
        "cache_write_short_tokens": 1500,
        "service_tier": "standard",
    }
    event.update(overrides)
    return event


def _send_gateway(client: TestClient, auth: dict[str, str], **overrides: Any) -> dict[str, Any]:
    response = client.post(
        "/api/v2/ingest/events",
        json={"schema_version": 2, "events": [_gateway_event(**overrides)]},
        headers=auth,
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _send_collector(client: TestClient, auth: dict[str, str], **overrides: Any) -> None:
    response = client.post(
        "/api/v1/ingest/events",
        json={
            "machine": {"name": "devbox-01", "collector_version": "1.4.0"},
            "events": [_collector_event(**overrides)],
        },
        headers=auth,
    )
    assert response.status_code == 200, response.text


def _send_both(client: TestClient, auth: dict[str, str], order: str, **gateway: Any) -> None:
    if order == "gateway_first":
        _send_gateway(client, auth, **gateway)
        _send_collector(client, auth)
    else:
        _send_collector(client, auth)
        _send_gateway(client, auth, **gateway)


def _only_attempt(client: TestClient, auth: dict[str, str]) -> dict[str, Any]:
    response = client.get("/api/v2/attempts", params=_RANGE, headers=auth)
    assert response.status_code == 200, response.text
    attempts = response.json()["attempts"]
    assert [a["event_id"] for a in attempts] == [_EVENT_ID]
    attempt: dict[str, Any] = attempts[0]
    return attempt


def _ledger_rows(engine: sa.Engine) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                sa.text("SELECT COUNT(*) FROM usage_events_v2 WHERE event_id = :e"),
                {"e": _EVENT_ID},
            ).scalar_one()
        )


_ORDERS = ["gateway_first", "collector_first"]


@pytest.mark.parametrize("order", _ORDERS)
def test_one_row_with_coalesced_dimensions(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine, order: str
) -> None:
    _send_both(client, auth, order)

    assert _ledger_rows(read_engine) == 1
    attempt = _only_attempt(client, auth)
    # Gateway-only dimensions survive the collector report (rule 2).
    assert attempt["logical_request_id"] == _LOGICAL_ID
    assert attempt["requested_model"] == "claude-haiku-4-5"
    assert attempt["routed_model"] == "claude-haiku-4-5"
    assert attempt["latency_ms"] == 1200
    # Collector-only dimensions survive the gateway report (rule 2).
    assert attempt["session_id"] == "0b9c6a52-claude-session"


@pytest.mark.parametrize("order", _ORDERS)
def test_conflicts_resolved_by_source_authority(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    _send_both(client, auth, order)

    attempt = _only_attempt(client, auth)
    # Upstream dimension: the gateway's native model wins (rule 3).
    assert attempt["native_model"] == "claude-haiku-4-5"
    # User-facing dimension: the transcript's session wins (rule 3).
    assert attempt["session_id"] == "0b9c6a52-claude-session"


@pytest.mark.parametrize("order", _ORDERS)
def test_token_numbers_come_from_one_primary_report(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    _send_both(client, auth, order)

    attempt = _only_attempt(client, auth)
    # Equal output tokens: the transcript report stays primary in both orders,
    # so every counter is the collector's -- never summed, never mixed.
    assert attempt["output_tokens"] == 345
    assert attempt["input_tokens"] == 12
    assert attempt["cache_read_tokens"] == 19990
    assert attempt["cache_write_short_tokens"] == 1500
    assert attempt["source"] == _COLLECTOR_NAME


@pytest.mark.parametrize("order", _ORDERS)
def test_larger_output_report_is_primary(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    # The gateway saw the complete stream; the transcript only a partial one.
    _send_both(client, auth, order, output_tokens=400)

    attempt = _only_attempt(client, auth)
    assert attempt["output_tokens"] == 400
    assert attempt["cache_read_tokens"] == 20000  # the gateway's, not mixed
    assert attempt["source"] == _GATEWAY_NAME
    # Collector dimensions are still coalesced onto the gateway-primary row.
    assert attempt["session_id"] == "0b9c6a52-claude-session"
    assert attempt["logical_request_id"] == _LOGICAL_ID


@pytest.mark.parametrize("order", _ORDERS)
def test_sources_record_every_reporter(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    _send_both(client, auth, order)

    attempt = _only_attempt(client, auth)
    assert attempt["sources"] == sorted([_GATEWAY_NAME, _COLLECTOR_NAME])


def test_single_source_row_lists_its_own_source(
    client: TestClient, auth: dict[str, str]
) -> None:
    _send_gateway(client, auth)

    attempt = _only_attempt(client, auth)
    assert attempt["sources"] == [_GATEWAY_NAME]


@pytest.mark.parametrize("order", _ORDERS)
def test_gateway_logical_request_keeps_the_attempt(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    _send_both(client, auth, order)

    response = client.get(f"/api/v2/requests/anthropic/{_LOGICAL_ID}", headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["request"]["attempt_count"] == 1
    assert [a["event_id"] for a in body["attempts"]] == [_EVENT_ID]
    # The request total is the single row's tokens, not both reports summed.
    assert body["request"]["total_tokens"] == 12 + 345 + 19990 + 1500


@pytest.mark.parametrize("order", _ORDERS)
def test_replays_after_merge_are_idempotent(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine, order: str
) -> None:
    _send_both(client, auth, order)
    before = _only_attempt(client, auth)

    replay = _send_gateway(client, auth)
    _send_collector(client, auth)

    # A replayed gateway final is a no-op, not a final-over-final conflict.
    assert replay["duplicate"] == 1
    assert replay["rejected"] == 0
    assert _ledger_rows(read_engine) == 1
    assert _only_attempt(client, auth) == before
    with read_engine.connect() as conn:
        conflicts = conn.execute(
            sa.text("SELECT COUNT(*) FROM data_quality_events WHERE kind = 'sequence_conflict'")
        ).scalar_one()
    assert conflicts == 0


def test_second_source_merge_counts_as_updated(
    client: TestClient, auth: dict[str, str]
) -> None:
    _send_collector(client, auth)
    result = _send_gateway(client, auth)
    assert result["updated"] == 1
    assert result["accepted"] == 0
    assert result["rejected"] == 0


def test_primary_takeover_is_archived_as_merge(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine
) -> None:
    # Gateway first, then the collector ties on output and becomes primary.
    _send_both(client, auth, "gateway_first")

    with read_engine.connect() as conn:
        reasons = conn.execute(
            sa.text("SELECT reason FROM usage_event_revisions WHERE event_id = :e"),
            {"e": _EVENT_ID},
        ).scalars().all()
    assert reasons == ["merge"]


def test_logical_request_left_empty_by_a_merge_is_removed(
    client: TestClient, auth: dict[str, str]
) -> None:
    # An SDK source without a logical request id gets one defaulted to its event
    # id; the gateway's report then supplies the authoritative grouping.
    sdk = _gateway_event(
        source={"type": "sdk", "name": "sdk-app", "version": "1"},
        logical_request_id=None,
        attempt_id=None,
    )
    response = client.post(
        "/api/v2/ingest/events", json={"schema_version": 2, "events": [sdk]}, headers=auth
    )
    assert response.status_code == 200, response.text
    assert client.get(f"/api/v2/requests/anthropic/{_EVENT_ID}", headers=auth).status_code == 200

    _send_gateway(client, auth)

    gone = client.get(f"/api/v2/requests/anthropic/{_EVENT_ID}", headers=auth)
    assert gone.status_code == 404
    kept = client.get(f"/api/v2/requests/anthropic/{_LOGICAL_ID}", headers=auth).json()
    assert kept["request"]["attempt_count"] == 1
    assert _only_attempt(client, auth)["sources"] == sorted(["sdk-app", _GATEWAY_NAME])


def _price_everything(settings: Settings, modes: dict[str, str] | None = None) -> None:
    """Run the cost worker once, as the server does between two reports."""

    async def run() -> None:
        engine = create_engine(settings)
        try:
            await sweep_costs_in_chunks(create_session_factory(engine), 100, modes or {}, ())
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("gateway_ts", ["2026-12-11T10:00:00Z", "2026-12-10T23:59:59Z"])
@pytest.mark.parametrize("order", _ORDERS)
def test_a_merge_of_a_priced_event_counts_its_usage_once(
    client: TestClient,
    auth: dict[str, str],
    settings: Settings,
    read_engine: sa.Engine,
    order: str,
    gateway_ts: str,
) -> None:
    """The merge moves the event to another rollup group, or another day."""
    reporters = ["gateway", "collector"]
    for reporter in reporters if order == "gateway_first" else reversed(reporters):
        if reporter == "gateway":
            _send_gateway(client, auth, ts_started=gateway_ts)
        else:
            _send_collector(client, auth)
        _price_everything(settings)

    with read_engine.connect() as conn:
        rollups = conn.execute(sa.text("SELECT day, total_tokens FROM daily_rollups")).all()
        event = conn.execute(
            sa.text(
                "SELECT date(ts_started), input_tokens + output_tokens + cache_read_tokens"
                " + cache_write_short_tokens FROM usage_events_v2"
            )
        ).one()
    assert [tuple(row) for row in rollups] == [tuple(event)]


def test_an_event_that_grows_after_it_was_priced_is_priced_again(
    client: TestClient, auth: dict[str, str], settings: Settings, read_engine: sa.Engine
) -> None:
    """The final token count often comes after the cost worker was there."""

    def costs() -> list[tuple[Any, ...]]:
        with read_engine.connect() as conn:
            result = conn.execute(
                sa.text(
                    "SELECT billing_mode, coalesce(amount, subscription_equivalent_amount)"
                    " FROM computed_costs WHERE active ORDER BY event_id"
                )
            )
            return [tuple(row) for row in result]

    with read_engine.begin() as conn:
        conn.execute(
            sa.insert(models.RateCard).values(
                provider="anthropic", native_model="claude-haiku-4-5-20251001",
                unit_type="output_token", effective_from=date(2026, 1, 1), currency="USD",
                mode="realtime", unit_price=Decimal("0.01"), source="default", priority=0,
                override=False, created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
    small = {"output_tokens": 5, "input_tokens": 0, "cache_read_tokens": 0,
             "cache_write_short_tokens": 0}
    _send_collector(client, auth, **small)
    _price_everything(settings)
    ((mode, first),) = costs()
    assert mode == "api_billed"

    _send_collector(client, auth, **small)  # a replay changes nothing
    assert len(costs()) == 1

    _send_collector(client, auth, **{**small, "output_tokens": 500})
    _price_everything(settings, {"devbox-01": "subscription"})
    ((mode, second),) = costs()
    assert mode == "subscription"
    assert float(second) == pytest.approx(float(first) * 100)
    with read_engine.connect() as conn:
        # Nothing is left that a price revert could bring back.
        assert conn.execute(sa.text("SELECT count(*) FROM computed_costs")).scalar_one() == 1


def _limit(provenance: str = "official", source: str = "collector") -> dict[str, Any]:
    return {
        "schema_version": 2, "provider": "anthropic", "window_kind": "five_hour",
        "ts": "2026-12-11T10:00:00Z", "utilization_pct": 5.0, "machine": "devbox-01",
        "provenance": provenance,
        "source": {
            "type": source, "name": "devbox-01", "version": "1", "instance_id": "devbox-01",
        },
    }


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (_limit(), "subscription"),
        # Limits of an API key, seen by a gateway, say nothing about a plan.
        (_limit("local_estimate", "gateway"), "api_billed"),
        (_limit("official", "gateway"), "api_billed"),
        (None, "api_billed"),
    ],
)
def test_a_plan_is_recognized_without_a_setting(
    client: TestClient,
    auth: dict[str, str],
    settings: Settings,
    read_engine: sa.Engine,
    limit: dict[str, Any] | None,
    expected: str,
) -> None:
    """A collector sends its history first; the limits show the plan later."""
    _send_collector(client, auth)
    _price_everything(settings)
    if limit is not None:
        for _ in range(2):
            response = client.post(
                "/api/v2/ingest/limits",
                json={"schema_version": 2, "snapshots": [limit]}, headers=auth,
            )
            assert response.status_code == 200, response.text
    _price_everything(settings)
    with read_engine.connect() as conn:
        costs = conn.execute(sa.text("SELECT billing_mode FROM computed_costs WHERE active"))
        assert [row[0] for row in costs] == [expected]
        rollups = conn.execute(sa.text("SELECT billing_mode FROM daily_rollups"))
        assert [row[0] for row in rollups] == [expected]


def test_traffic_of_a_gateway_is_not_taken_for_the_plan(
    client: TestClient, auth: dict[str, str], settings: Settings, read_engine: sa.Engine
) -> None:
    """A gateway on the same computer may use an API key."""
    client.post(
        "/api/v2/ingest/limits",
        json={"schema_version": 2, "snapshots": [_limit()]}, headers=auth,
    )
    _send_gateway(client, auth, machine="devbox-01")
    _price_everything(settings)
    with read_engine.connect() as conn:
        costs = conn.execute(sa.text("SELECT billing_mode FROM computed_costs WHERE active"))
        assert [row[0] for row in costs] == ["api_billed"]


def test_the_plans_of_an_older_server_are_taken_into_account_once(
    client: TestClient, auth: dict[str, str], settings: Settings, read_engine: sa.Engine
) -> None:
    """Before 0.2.0 the limits were stored, but the usage stayed money spent."""

    def modes() -> list[str]:
        with read_engine.connect() as conn:
            query = "SELECT billing_mode FROM computed_costs WHERE active"
            return [row[0] for row in conn.execute(sa.text(query))]

    def settle(overrides: dict[str, str]) -> bool:
        async def run() -> bool:
            engine = create_engine(settings)
            try:
                async with create_session_factory(engine)() as session:
                    done = await settle_known_plans(session, overrides, datetime.now(UTC))
                    await session.commit()
                    return done
            finally:
                await engine.dispose()

        return asyncio.run(run())

    body = {"schema_version": 2, "snapshots": [_limit()]}
    assert client.post("/api/v2/ingest/limits", json=body, headers=auth).status_code == 200
    _send_collector(client, auth)
    _price_everything(settings)
    with read_engine.begin() as conn:  # as 0.1.0 left it
        conn.execute(sa.text("UPDATE computed_costs SET billing_mode = 'api_billed'"))

    assert settle({})
    _price_everything(settings)
    assert modes() == ["subscription"]
    assert not settle({})


def test_a_setting_of_the_owner_is_not_settled_again(
    client: TestClient, auth: dict[str, str], settings: Settings, read_engine: sa.Engine
) -> None:
    body = {"schema_version": 2, "snapshots": [_limit()]}
    client.post("/api/v2/ingest/limits", json=body, headers=auth)
    _send_collector(client, auth)
    _price_everything(settings, {"devbox-01": "api_billed"})

    async def run() -> None:
        engine = create_engine(settings)
        async with create_session_factory(engine)() as session:
            await settle_known_plans(session, {"devbox-01": "api_billed"}, datetime.now(UTC))
            await session.commit()
        await engine.dispose()

    asyncio.run(run())
    with read_engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM computed_costs")).scalar_one() == 1
