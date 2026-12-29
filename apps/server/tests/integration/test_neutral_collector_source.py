"""Migration 0031: collector usage is filed under ``collector`` (Task 80)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient
from tokemetry_server.db.migrate import alembic_config, upgrade_to_head, upgrade_to_revision

_BEFORE = "0030"
_OLD = "claude-code-collector"
_NEW = "collector"
_TS = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
_LATER = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)


@pytest.fixture
def old_engine(migration_url: str) -> Iterator[sa.Engine]:
    """A database as a server before the rename left it."""
    upgrade_to_revision(migration_url, _BEFORE)
    engine = sa.create_engine(migration_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _insert(conn: sa.Connection, table: str, **values: Any) -> None:
    columns = {column["name"]: column for column in sa.inspect(conn).get_columns(table)}
    row = dict(values)
    for name, column in columns.items():
        if name in row or column["nullable"] or column.get("default") or name == "id":
            continue
        kind = column["type"]
        if isinstance(kind, sa.Boolean):
            row[name] = False
        elif isinstance(kind, sa.Integer | sa.Numeric):
            row[name] = 0
        elif isinstance(kind, sa.DateTime):
            row[name] = _TS
        elif isinstance(kind, sa.JSON):
            row[name] = {}
        else:
            row[name] = ""
    reflected = sa.Table(table, sa.MetaData(), autoload_with=conn)
    conn.execute(reflected.insert().values(row))


def _source(conn: sa.Connection, id_: int, name: str, instance: str, **values: Any) -> None:
    _insert(
        conn, "sources", id=id_, type="collector", name=name, instance_id=instance,
        **{"billing_mode": "api_billed", **values},
    )


def _event(conn: sa.Connection, event_id: str, source_id: int, ids: list[int] | None) -> None:
    _insert(
        conn, "usage_events_v2", provider="anthropic", event_id=event_id,
        schema_version=2, event_kind="attempt", finality="final", native_model="m",
        source_id=source_id, source_ids=ids,
    )


def _rollup(conn: sa.Connection, source: str, tokens: int, cost: float | None) -> None:
    _insert(
        conn, "daily_rollups", day=_TS.date(), provider="anthropic", model="m",
        machine="box", source=source, billing_mode="api_billed", provenance="derived",
        input_tokens=tokens, total_tokens=tokens, cost_usd=cost,
    )


def _all(engine: sa.Engine, statement: str) -> list[Any]:
    with engine.connect() as conn:
        return [tuple(row) for row in conn.execute(sa.text(statement)).all()]


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def test_rename_keeps_the_rows_and_their_state(
    old_engine: sa.Engine, migration_url: str
) -> None:
    with old_engine.begin() as conn:
        _source(conn, 1, _OLD, "box", billing_mode="subscription", last_successful_ingest=_TS)
        _source(conn, 2, _OLD, "old-laptop", revoked=True)
        _insert(conn, "sources", id=3, type="gateway", name="gw", billing_mode="api_billed")
        _event(conn, "e1", 1, None)
        _rollup(conn, _OLD, 100, 1.5)
        _insert(
            conn, "alert_rules", id=1, name="r", kind="stale_source", channels=["ntfy"],
            state="firing", config={"filters": {"source": [_OLD, "gw"]}, "x": 1},
            entity_state={"1": {"state": "firing"}},
        )
        _insert(
            conn, "alert_rules", id=2, name="s", kind="stale_source", channels=[],
            state="normal", config={},
        )
    upgrade_to_head(migration_url)

    assert _all(
        old_engine,
        "SELECT id, name, instance_id, billing_mode, CAST(revoked AS INTEGER), "
        "last_successful_ingest IS NULL FROM sources ORDER BY id",
    ) == [
        (1, _NEW, "box", "subscription", 0, False),
        (2, _NEW, "old-laptop", "api_billed", 1, True),
        (3, "gw", None, "api_billed", 0, True),
    ]
    assert _all(old_engine, "SELECT source_id FROM usage_events_v2") == [(1,)]
    assert _all(old_engine, "SELECT source, total_tokens FROM daily_rollups") == [(_NEW, 100)]
    ((config, entities), (other, _)) = _all(
        old_engine, "SELECT config, entity_state FROM alert_rules ORDER BY id"
    )
    assert _json(config) == {"filters": {"source": [_NEW, "gw"]}, "x": 1}
    assert _json(entities) == {"1": {"state": "firing"}}
    assert _json(other) == {}

    command.downgrade(alembic_config(migration_url), _BEFORE)
    assert _all(old_engine, "SELECT DISTINCT name FROM sources ORDER BY name") == [
        (_OLD,), ("gw",),
    ]
    assert _all(old_engine, "SELECT source, total_tokens FROM daily_rollups") == [(_OLD, 100)]


def test_a_source_that_has_the_new_name_already_is_joined(
    old_engine: sa.Engine, migration_url: str
) -> None:
    with old_engine.begin() as conn:
        _source(conn, 1, _OLD, "box", billing_mode="subscription", last_seen=_TS)
        _source(conn, 2, _NEW, "box", revoked=True, last_seen=_LATER)
        _source(conn, 3, _NEW, "elsewhere")
        _event(conn, "e1", 1, None)
        _event(conn, "e2", 2, None)
        _event(conn, "e3", 2, [2, 1])
        _event(conn, "e4", 3, [3, 9])
        _rollup(conn, _OLD, 100, 1.5)
        _rollup(conn, _NEW, 20, None)
    upgrade_to_head(migration_url)

    assert _all(
        old_engine,
        "SELECT id, instance_id, billing_mode, CAST(revoked AS INTEGER) FROM sources ORDER BY id",
    ) == [(1, "box", "subscription", 1), (3, "elsewhere", "api_billed", 0)]
    assert [
        (event_id, source_id, _json(ids))
        for event_id, source_id, ids in _all(
            old_engine,
            "SELECT event_id, source_id, source_ids FROM usage_events_v2 ORDER BY event_id",
        )
    ] == [("e1", 1, None), ("e2", 1, None), ("e3", 1, [1]), ("e4", 3, [3, 9])]
    ((source, tokens, cost),) = _all(
        old_engine, "SELECT source, total_tokens, cost_usd FROM daily_rollups"
    )
    assert (source, tokens, float(cost)) == (_NEW, 120, 1.5)


def _v1(client: TestClient, headers: dict[str, str], event_id: str) -> int:
    response = client.post(
        "/api/v1/ingest/events",
        json={
            "machine": {"name": "box", "collector_version": "1"},
            "events": [
                {
                    "event_id": event_id, "provider": "openai", "native_model": "m",
                    "ts": "2026-07-10T12:00:00Z", "input_tokens": 10,
                }
            ],
        },
        headers=headers,
    )
    return int(response.status_code)


def _v2(client: TestClient, headers: dict[str, str], event_id: str, name: str) -> int:
    response = client.post(
        "/api/v2/ingest/events",
        json={
            "schema_version": 2,
            "events": [
                {
                    "schema_version": 2, "event_id": event_id, "event_kind": "attempt",
                    "finality": "final", "sequence": 0, "provider": "openai",
                    "native_model": "m", "ts_started": "2026-07-10T12:00:00Z",
                    "success": True, "machine": "box",
                    "source": {
                        "type": "collector", "name": name, "version": "1",
                        "instance_id": "box",
                    },
                }
            ],
        },
        headers=headers,
    )
    return int(response.status_code)


@pytest.mark.parametrize("name", [_OLD, _NEW, "box"])
def test_an_allowlist_with_either_name_works(
    client: TestClient, auth: dict[str, str], name: str
) -> None:
    token = client.post(
        "/api/v1/tokens",
        json={"label": "c", "scopes": ["ingest:events"], "source_allowlist": [name]},
        headers=auth,
    ).json()["token"]
    assert _v1(client, {"Authorization": f"Bearer {token}"}, "e1") == 200


def test_a_sender_of_the_former_name_starts_no_second_source(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine
) -> None:
    assert _v1(client, auth, "e1") == 200
    assert _v2(client, auth, "e2", _OLD) == 200
    assert _all(read_engine, "SELECT name, instance_id FROM sources") == [(_NEW, "box")]

    (source,) = client.get("/api/v2/sources", headers=auth).json()
    revoked = client.post(f"/api/v2/sources/{source['id']}/revoke", headers=auth)
    assert revoked.status_code == 200, revoked.text
    assert _v1(client, auth, "e3") == 403
    assert _v2(client, auth, "e4", _OLD) == 403


def test_a_computer_may_report_through_v2_first(
    dual_engine_client: TestClient, auth: dict[str, str]
) -> None:
    """On Postgres a foreign key refused the source of an unknown machine."""
    assert _v2(dual_engine_client, auth, "e1", "my-script") == 200
    limits = dual_engine_client.post(
        "/api/v2/ingest/limits",
        json={
            "schema_version": 2,
            "snapshots": [
                {
                    "schema_version": 2, "provider": "openai", "window_kind": "primary",
                    "utilization_pct": 10, "ts": "2026-07-10T12:00:00Z", "machine": "box-2",
                    "source": {"type": "collector", "name": "box-2", "version": "1",
                               "instance_id": "box-2"},
                }
            ],
        },
        headers=auth,
    )
    assert limits.status_code == 200, limits.text
