"""HTTP tests for the query API endpoints."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from fastapi.testclient import TestClient

_MACHINE = {"name": "box-1", "platform": "linux", "collector_version": "0.1.0"}

# Timestamps are anchored to the real clock so the now-relative endpoints
# (limits history, blocks, burn rate) include the seeded rows regardless of
# the wall-clock time the suite runs at.
_BASE = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)
_WIDE_RANGE = "from=2026-01-01&to=2026-12-31"


def _seed_events(client: TestClient, auth: dict[str, str]) -> None:
    events = [
        {
            "event_id": f"req_{i}",
            "provider": "anthropic",
            "native_model": "claude-opus-4-5",
            "ts": _BASE.isoformat(),
            "session_id": f"sess-{i % 2}",
            "project": "proj-a",
            "input_tokens": 1000,
            "output_tokens": 100,
        }
        for i in range(4)
    ]
    response = client.post(
        "/api/v1/ingest/events", json={"machine": _MACHINE, "events": events}, headers=auth
    )
    assert response.status_code == 200


def _seed_limits(client: TestClient, auth: dict[str, str]) -> None:
    snapshots = [
        {
            "provider": "anthropic",
            "ts": _BASE.isoformat(),
            "window_kind": "five_hour",
            "utilization_pct": 40.0,
            "resets_at": (_BASE + timedelta(hours=3)).isoformat(),
        }
    ]
    response = client.post(
        "/api/v1/ingest/limits", json={"machine": _MACHINE, "snapshots": snapshots}, headers=auth
    )
    assert response.status_code == 200


def _get(client: TestClient, auth: dict[str, str], url: str) -> Any:
    response = client.get(url, headers=auth)
    assert response.status_code == 200, response.text
    return response.json()


def test_endpoints_require_auth(client: TestClient) -> None:
    for url in ("/api/v1/summary/now", "/api/v1/usage", "/api/v1/machines", "/api/v1/pricing"):
        assert client.get(url).status_code == 401


def test_summary_now(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    _seed_limits(client, auth)

    data = _get(client, auth, "/api/v1/summary/now")

    assert "limits" in data
    assert any(limit["window_kind"] == "five_hour" for limit in data["limits"])
    assert "token_burn_rate_per_min" in data
    assert "today" in data


def test_summary_now_predicts_for_any_provider(
    client: TestClient, auth: dict[str, str]
) -> None:
    now = datetime.now(UTC)
    snapshots = [
        {
            "schema_version": 2, "provider": "openai", "window_kind": "primary",
            "ts": (now - timedelta(minutes=minutes)).isoformat(),
            "utilization_pct": 80 - minutes / 2, "unit": None, "machine": "box-1",
            "resets_at": (now + timedelta(hours=3)).isoformat(),
            "source": {"type": "collector", "name": "c", "version": "1", "instance_id": "box-1"},
        }
        for minutes in range(60, -1, -10)
    ]
    response = client.post(
        "/api/v2/ingest/limits",
        json={"schema_version": 2, "snapshots": snapshots}, headers=auth,
    )
    assert response.status_code == 200, response.text

    prediction = _get(client, auth, "/api/v1/summary/now")["prediction"]
    assert (prediction["provider"], prediction["window_kind"]) == ("openai", "primary")
    assert prediction["predicted_exhaustion_at"] is not None
    url = "/api/v1/limits/history?window_kind=primary&provider="
    assert len(_get(client, auth, url + "openai")) == 7
    assert _get(client, auth, url + "anthropic") == []


def test_reasoning_tokens_and_both_cost_kinds_are_reported(
    client: TestClient, auth: dict[str, str]
) -> None:
    now = datetime.now(UTC).isoformat()
    event = {
        "schema_version": 2, "event_kind": "attempt", "finality": "final", "sequence": 0,
        "event_id": "r1", "provider": "openai", "native_model": "gpt-5", "ts_started": now,
        "machine": "box-1", "input_tokens": 10, "output_tokens": 5, "reasoning_tokens": 85,
        "success": True,
        "source": {"type": "gateway", "name": "g", "version": "1", "instance_id": "box-1"},
    }
    response = client.post(
        "/api/v2/ingest/events", json={"schema_version": 2, "events": [event]}, headers=auth
    )
    assert response.status_code == 200, response.text
    assert client.post("/api/v1/admin/rebuild-rollups", headers=auth).status_code == 200

    (bucket,) = _get(client, auth, "/api/v1/summary/now")["today"]["by_model"]
    assert (bucket["reasoning_tokens"], bucket["total_tokens"]) == (85, 100)
    assert "subscription_value_usd" in _get(client, auth, "/api/v1/summary/overview")


def test_v1_sessions_report_and_anomalies_show_costs_of_v2_events(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine
) -> None:
    now = datetime.now(UTC)
    events = [
        {
            "schema_version": 2, "event_kind": "attempt", "finality": "final", "sequence": 0,
            "event_id": f"c{i}", "provider": "openai", "native_model": "gpt-5",
            "ts_started": (now - timedelta(minutes=1)).isoformat(), "machine": "box-1",
            "session_id": f"s{i}", "input_tokens": 100_000, "success": True,
            "source": {"type": "gateway", "name": "g", "version": "1", "instance_id": "box-1"},
        }
        for i in range(21)
    ]
    assert client.post(
        "/api/v2/ingest/events", json={"schema_version": 2, "events": events}, headers=auth
    ).status_code == 200
    with read_engine.begin() as conn:
        for i in range(21):
            conn.execute(
                sa.text(
                    "INSERT INTO computed_costs (provider, event_id, pricing_version,"
                    " cost_status, amount, currency, billing_mode,"
                    " subscription_equivalent_amount, calculated_at, active)"
                    " VALUES ('openai', :e, 'v', 'priced', :amount, 'USD', :mode, :value,"
                    " CURRENT_TIMESTAMP, 1)"
                ),
                {
                    "e": f"c{i}", "amount": None if i == 0 else (90 if i == 20 else 1),
                    "mode": "subscription" if i == 0 else "api_billed",
                    "value": 2 if i == 0 else None,
                },
            )

    sessions = {s["session_id"]: s for s in _get(client, auth, "/api/v1/sessions")}
    assert Decimal(sessions["s1"]["actual_spend_usd"]) == 1
    assert sessions["s1"]["subscription_value_usd"] is None
    assert sessions["s0"]["actual_spend_usd"] is None
    assert Decimal(sessions["s0"]["subscription_value_usd"]) == 2
    (event,) = _get(client, auth, "/api/v1/sessions/s0")["events"]
    assert Decimal(event["subscription_value_usd"]) == 2

    scorecard = _get(client, auth, "/api/v1/report")["scorecard"]
    assert Decimal(scorecard["actual_spend_usd"]) == 109
    assert Decimal(scorecard["subscription_value_usd"]) == 2

    (anomaly,) = _get(client, auth, "/api/v1/insights/anomalies")["anomalies"]
    assert (anomaly["session_id"], anomaly["actual_spend_usd"]) == ("s20", 90.0)

    exported = client.get("/api/v1/report/export?size=full", headers=auth).text
    assert "| API spend | $109.00 |" in exported
    assert "| $90.00 | - |" in exported


def test_usage_grouped_by_model(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    data = _get(client, auth, f"/api/v1/usage?group_by=model&{_WIDE_RANGE}")
    assert data["group_by"] == "model"
    opus = next(b for b in data["buckets"] if b["key"] == "claude-opus-4-5")
    assert opus["total_tokens"] == 4 * 1100


def test_usage_by_session(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    data = _get(client, auth, f"/api/v1/usage?group_by=session&{_WIDE_RANGE}")
    keys = {bucket["key"] for bucket in data["buckets"]}
    assert keys == {"sess-0", "sess-1"}


def test_sessions_and_machines(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    sessions = _get(client, auth, "/api/v1/sessions")
    assert len(sessions) == 2
    machines = _get(client, auth, "/api/v1/machines")
    assert machines[0]["id"] == "box-1"
    assert machines[0]["event_count"] == 4


def test_limits_current_and_history(client: TestClient, auth: dict[str, str]) -> None:
    _seed_limits(client, auth)
    current = _get(client, auth, "/api/v1/limits/current")
    assert current[0]["window_kind"] == "five_hour"
    history = _get(client, auth, "/api/v1/limits/history?window_kind=five_hour&hours=720")
    assert len(history) >= 1


def test_heatmap_cost_pricing(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    heatmap = _get(client, auth, f"/api/v1/heatmap?{_WIDE_RANGE}")
    assert "calendar" in heatmap
    assert "punch_card" in heatmap
    # The heatmap honors the machine filter the bar charts obey.
    matched = _get(client, auth, f"/api/v1/heatmap?{_WIDE_RANGE}&machine=box-1")
    assert matched["punch_card"]
    empty = _get(client, auth, f"/api/v1/heatmap?{_WIDE_RANGE}&machine=nope")
    assert empty["punch_card"] == []
    cost = _get(client, auth, f"/api/v1/cost?{_WIDE_RANGE}")
    assert "total_cost_usd" in cost
    # The subscription value travels beside the cash total, never merged (D-007).
    assert "subscription_value_usd" in cost
    assert "subscription_value_multiple" in cost
    now = _get(client, auth, "/api/v1/summary/now")
    assert "subscription_value_usd" in now["today"]
    pricing = _get(client, auth, "/api/v1/pricing")
    assert any(row["model"] == "claude-opus-4-5" for row in pricing)


def test_blocks(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    _seed_limits(client, auth)
    blocks = _get(client, auth, "/api/v1/blocks?hours=2400")
    assert isinstance(blocks, list)
    assert blocks and blocks[-1]["total_tokens"] > 0


def _seed_project_variants(client: TestClient, auth: dict[str, str]) -> None:
    """Ingest events whose cwd variants all belong to one project 'Foo'."""
    paths = [
        r"C:\devel\Foo",
        r"c:\devel\Foo",  # case-variant drive letter
        r"C:\devel\Foo\.claude\worktrees\wt-1\apps",  # worktree subpath
    ]
    events = [
        {
            "event_id": f"proj_{i}",
            "provider": "anthropic",
            "native_model": "claude-opus-4-5",
            "ts": _BASE.isoformat(),
            "session_id": f"psess-{i}",
            "project": path,
            "input_tokens": 500,
            "output_tokens": 50,
        }
        for i, path in enumerate(paths)
    ]
    response = client.post(
        "/api/v1/ingest/events", json={"machine": _MACHINE, "events": events}, headers=auth
    )
    assert response.status_code == 200


def test_project_grouping_folds_variants(client: TestClient, auth: dict[str, str]) -> None:
    _seed_project_variants(client, auth)
    data = _get(client, auth, f"/api/v1/usage?group_by=project&{_WIDE_RANGE}")
    foo = [b for b in data["buckets"] if b["key"] == "Foo"]
    assert len(foo) == 1, data["buckets"]
    assert foo[0]["total_tokens"] == 3 * 550
    # Sessions expose the same normalized project label.
    sessions = _get(client, auth, "/api/v1/sessions")
    assert all(s["project"] == "Foo" for s in sessions if s["session_id"].startswith("psess"))


def test_report_endpoint(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    data = _get(client, auth, f"/api/v1/report?{_WIDE_RANGE}")
    assert "scorecard" in data
    assert data["scorecard"]["session_count"] == 2
    assert isinstance(data["projects"], list)
    assert isinstance(data["machines"], list)
    assert isinstance(data["recommendations"], list)
    assert "cache_hit_rate" in data["scorecard"]


def test_report_export_compact(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    response = client.get(f"/api/v1/report/export?size=compact&{_WIDE_RANGE}", headers=auth)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "attachment" in response.headers["content-disposition"]
    body = response.text
    assert "## Your task" in body
    assert "## Scorecard" in body
    assert "## Top sessions" not in body


def test_report_export_full_has_sessions(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    response = client.get(f"/api/v1/report/export?size=full&{_WIDE_RANGE}", headers=auth)
    assert response.status_code == 200
    assert "## Top sessions" in response.text
    assert "## Anomalies" in response.text


def test_report_export_rejects_bad_size(client: TestClient, auth: dict[str, str]) -> None:
    response = client.get("/api/v1/report/export?size=huge", headers=auth)
    assert response.status_code == 422


def test_insights_anomalies_endpoint(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    data = _get(client, auth, "/api/v1/insights/anomalies")
    # Only 2 seeded sessions: below the baseline minimum, so no anomalies.
    assert data["enough_data"] is False
    assert data["anomalies"] == []
    assert data["session_count"] == 2


def test_session_detail(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    detail = _get(client, auth, "/api/v1/sessions/sess-0")
    assert detail["session_id"] == "sess-0"
    assert detail["message_count"] >= 1
    assert len(detail["events"]) == detail["message_count"]
    _assert_aware(detail["events"][0]["ts"])
    assert "tokens_per_turn" in detail["stats"]
    assert "inflection_index" in detail["stats"]


def test_session_detail_unknown_is_404(client: TestClient, auth: dict[str, str]) -> None:
    assert client.get("/api/v1/sessions/nope", headers=auth).status_code == 404


def test_summary_overview(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    data = _get(client, auth, "/api/v1/summary/overview")
    assert data["total_tokens"] == 4 * 1100
    assert data["session_count"] == 2
    assert data["machine_count"] == 1
    assert data["first_event"] is not None
    _assert_aware(data["first_event"])
    _assert_aware(data["last_event"])


def test_usage_filters_by_date_range(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    # A future window excludes the (past) seeded events.
    empty = _get(client, auth, "/api/v1/usage?group_by=model&from=2099-01-01&to=2099-12-31")
    assert empty["buckets"] == []
    full = _get(client, auth, f"/api/v1/usage?group_by=model&{_WIDE_RANGE}")
    assert full["buckets"]


def test_rebuild_rollups_endpoint(client: TestClient, auth: dict[str, str]) -> None:
    _seed_project_variants(client, auth)
    response = client.post("/api/v1/admin/rebuild-rollups", headers=auth)
    assert response.status_code == 200, response.text
    assert response.json()["rollups_rebuilt"] >= 1
    # Grouping still holds after a full rebuild.
    data = _get(client, auth, f"/api/v1/usage?group_by=project&{_WIDE_RANGE}")
    assert any(b["key"] == "Foo" for b in data["buckets"])


def _assert_aware(value: str) -> None:
    """A serialized datetime must carry an explicit UTC offset."""
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None, f"naive datetime serialized: {value!r}"


def test_response_datetimes_are_offset_aware(client: TestClient, auth: dict[str, str]) -> None:
    _seed_events(client, auth)
    _seed_limits(client, auth)

    summary = _get(client, auth, "/api/v1/summary/now")
    _assert_aware(summary["now"])
    for limit in summary["limits"]:
        _assert_aware(limit["ts"])
        if limit["resets_at"] is not None:
            _assert_aware(limit["resets_at"])

    for limit in _get(client, auth, "/api/v1/limits/current"):
        _assert_aware(limit["ts"])
        if limit["resets_at"] is not None:
            _assert_aware(limit["resets_at"])

    for session in _get(client, auth, "/api/v1/sessions"):
        _assert_aware(session["started_at"])
        _assert_aware(session["last_at"])

    for block in _get(client, auth, "/api/v1/blocks?hours=2400"):
        _assert_aware(block["start"])
        _assert_aware(block["end"])
