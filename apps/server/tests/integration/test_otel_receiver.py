"""Feature-flagged OTLP/HTTP trace receiver (Task 71.3, FR-OTEL-004/007)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import BOOTSTRAP_TOKEN
from fastapi.testclient import TestClient
from tokemetry_server.app import create_app
from tokemetry_server.config import Settings
from tokemetry_server.scopes import QUERY_READ

_TRACES = "/api/v2/otel/v1/traces"
_RANGE = {"from": "2026-07-01T00:00:00Z", "to": "2026-08-01T00:00:00Z"}
_AUTH = {"Authorization": f"Bearer {BOOTSTRAP_TOKEN}"}
_TRACE = "0af7651916cd43dd8448eb211c80319c"
_SPAN = "b7ad6b7169203331"


def _build(tmp_path: Path, **overrides: Any) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'otel.db'}",
        api_bootstrap_token=BOOTSTRAP_TOKEN,
        seed_default_alerts=False,
        cost_worker_enabled=False,
        **overrides,
    )
    return TestClient(create_app(settings=settings))


def _attr(key: str, **value: Any) -> dict[str, Any]:
    return {"key": key, "value": value}


def _otlp(
    attributes: list[dict[str, Any]],
    *,
    span_id: str = _SPAN,
    status: str | int | None = None,
) -> dict[str, Any]:
    span: dict[str, Any] = {
        "traceId": _TRACE,
        "spanId": span_id,
        "name": "chat",
        # 2026-07-10T12:00:00Z, inside the query window; end is +2s.
        "startTimeUnixNano": "1783684800000000000",
        "endTimeUnixNano": "1783684802000000000",
        "attributes": attributes,
    }
    if status is not None:
        span["status"] = {"code": status}
    return {"resourceSpans": [{"scopeSpans": [{"scope": {"name": "app"}, "spans": [span]}]}]}


def _genai_span() -> dict[str, Any]:
    return _otlp(
        [
            _attr("gen_ai.system", stringValue="OpenAI"),
            _attr("gen_ai.request.model", stringValue="gpt-5-preview"),
            _attr("gen_ai.response.model", stringValue="gpt-5"),
            _attr("gen_ai.usage.input_tokens", intValue="1000"),
            _attr("gen_ai.usage.output_tokens", intValue="300"),
            _attr("gen_ai.prompt", stringValue="secret prompt text"),
        ]
    )


def test_receiver_absent_by_default(tmp_path: Path) -> None:
    with _build(tmp_path) as client:
        response = client.post(_TRACES, json=_genai_span(), headers=_AUTH)
        assert response.status_code == 404  # router not mounted


def test_receiver_ingests_genai_span(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        response = client.post(_TRACES, json=_genai_span(), headers=_AUTH)
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 1

        attempts = client.get(
            "/api/v2/attempts", params=_RANGE, headers=_AUTH
        ).json()["attempts"]
        (attempt,) = attempts
        assert attempt["provider"] == "openai"  # normalized from "OpenAI"
        assert attempt["native_model"] == "gpt-5"
        assert attempt["requested_model"] == "gpt-5-preview"
        assert attempt["input_tokens"] == 1000
        assert attempt["output_tokens"] == 300
        assert attempt["trace_id"] == _TRACE
        assert attempt["latency_ms"] == 2000


def test_content_attributes_are_stripped(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        client.post(_TRACES, json=_genai_span(), headers=_AUTH)
        # The prompt is never stored: it appears nowhere in the attempt record.
        attempts = client.get(
            "/api/v2/attempts", params=_RANGE, headers=_AUTH
        ).json()
        assert "secret prompt text" not in json.dumps(attempts)


def test_non_genai_spans_are_ignored(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        payload = _otlp([_attr("http.method", stringValue="GET")])
        response = client.post(_TRACES, json=payload, headers=_AUTH)
        assert response.status_code == 200
        assert response.json()["accepted"] == 0  # not a GenAI span


def test_receiver_requires_ingest_scope(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        # Mint a query-only token; it cannot post traces.
        minted = client.post(
            "/api/v1/tokens",
            json={"label": "reader", "scopes": [QUERY_READ]},
            headers=_AUTH,
        ).json()["token"]
        response = client.post(
            _TRACES, json=_genai_span(), headers={"Authorization": f"Bearer {minted}"}
        )
        assert response.status_code == 403


def test_malformed_payload_rejected(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        response = client.post(_TRACES, json={"not": "otlp"}, headers=_AUTH)
        assert response.status_code == 400


def test_content_bearing_span_attribute_is_rejected(tmp_path: Path) -> None:
    """A span with a non-gen_ai attribute whose key looks like content is refused.

    The converter strips only the semconv content attributes; any other
    content-looking key ends up in extra.otel and is caught by the privacy
    validator on ingest (privacy fuzz, FR-PRIV-012).
    """
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        payload = _otlp(
            [
                _attr("gen_ai.system", stringValue="openai"),
                _attr("gen_ai.response.model", stringValue="gpt-5"),
                # "user_message" normalizes to contain the "message" content
                # token, so it must not be stored.
                _attr("user_message", stringValue="hello there"),
            ]
        )
        response = client.post(_TRACES, json=payload, headers=_AUTH)
        assert response.status_code == 200
        assert response.json()["accepted"] == 0
        assert response.json()["partialSuccess"]["rejectedSpans"] == "1"
        assert "hello there" not in response.text


_GOOD = _genai_span()["resourceSpans"][0]["scopeSpans"][0]["spans"][0]


@pytest.mark.parametrize(
    "broken",
    [
        {**_GOOD, "spanId": ""},
        {**_GOOD, "spanId": 7},
        {**_GOOD, "startTimeUnixNano": "soon"},
        {**_GOOD, "startTimeUnixNano": "9" * 40},
        {**_GOOD, "startTimeUnixNano": None},
        {**_GOOD, "endTimeUnixNano": [1]},
        {
            **_GOOD, "spanId": "00000000000000b1",
            "attributes": [*_GOOD["attributes"], _attr("gen_ai.usage.output_tokens", intValue=-5)],
        },
        {
            **_GOOD, "spanId": "00000000000000b2",
            "attributes": [
                *_GOOD["attributes"], _attr("gen_ai.usage.output_tokens", intValue=str(10**30)),
            ],
        },
        "not a span",
        None,
    ],
)
def test_a_broken_span_does_not_cost_the_others(tmp_path: Path, broken: Any) -> None:
    """An exporter does not send an export again that was refused as a whole."""
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [broken, _GOOD]}]}]}
        response = client.post(_TRACES, json=payload, headers=_AUTH)
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 1
        assert response.json()["partialSuccess"]["rejectedSpans"] == "1"


@pytest.mark.parametrize(
    "payload",
    [
        {"resourceSpans": ["x", None, {"scopeSpans": "x"}, {"scopeSpans": [3, {"spans": 4}]}]},
        {"resourceSpans": [{"scopeSpans": [{"scope": "x", "spans": []}]}]},
        {"resourceSpans": [{"scopeSpans": [{"spans": [{**_GOOD, "attributes": "x"}]}]}]},
        {"resourceSpans": [{"scopeSpans": [{"spans": [{**_GOOD, "attributes": [1, None]}]}]}]},
    ],
)
def test_other_wrong_shapes_are_no_server_error(tmp_path: Path, payload: Any) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        response = client.post(_TRACES, json=payload, headers=_AUTH)
        assert response.status_code == 200
        assert response.json()["accepted"] == 0


def test_an_odd_status_is_ignored(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [{**_GOOD, "status": "ERR"}]}]}]}
        assert client.post(_TRACES, json=payload, headers=_AUTH).json()["accepted"] == 1


def test_span_of_the_current_conventions(tmp_path: Path) -> None:
    """The provider under its new name, and the number OTLP/JSON sends for ERROR."""
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        payload = _otlp(
            [
                _attr("gen_ai.operation.name", stringValue="chat"),
                _attr("gen_ai.provider.name", stringValue="gcp.gemini"),
                _attr("gen_ai.request.model", stringValue="gemini-2.5-flash"),
                _attr("gen_ai.response.id", stringValue="resp-1"),
            ],
            status=2,
        )
        response = client.post(_TRACES, json=payload, headers=_AUTH)
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 1
        (attempt,) = client.get(
            "/api/v2/attempts", params=_RANGE, headers=_AUTH
        ).json()["attempts"]
        assert attempt["provider"] == "google"
        assert attempt["success"] is False


def _post_gzip(client: TestClient, body: bytes) -> Any:
    return client.post(
        _TRACES,
        content=body,
        headers={
            **_AUTH, "Content-Type": "application/json", "Content-Encoding": "gzip"
        },
    )


def test_gzip_body_is_accepted(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True) as client:
        response = _post_gzip(client, gzip.compress(json.dumps(_genai_span()).encode()))
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 1
        assert _post_gzip(client, b"not gzip").status_code == 400


def test_gzip_body_is_unpacked_only_up_to_the_limit(tmp_path: Path) -> None:
    with _build(tmp_path, otel_receiver_enabled=True, ingest_max_bytes=10_000) as client:
        bomb = gzip.compress(b" " * 5_000_000 + b"{}")
        assert len(bomb) < 10_000
        assert _post_gzip(client, bomb).status_code == 413
