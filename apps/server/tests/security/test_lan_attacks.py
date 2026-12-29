"""What a device on the LAN, or the holder of a weak token, may not do.

Each test replays an attack of the review of 2026-12-29 (Task 80).
"""

from __future__ import annotations

import csv
import gc
import gzip
import io
import logging
import ssl
import tracemalloc
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect
from tokemetry_server.api.v2.csv_export import csv_response
from tokemetry_server.app import create_app
from tokemetry_server.config import Settings
from tokemetry_server.services import rate_limit
from tokemetry_server.services.alerting.notifiers import NtfyNotifier, SmtpNotifier

_EVENTS = "/api/v1/ingest/events"


def _token(client: TestClient, auth: dict[str, str], *scopes: str, **more: Any) -> dict[str, str]:
    """The header of a new token; without scopes, one with the default ones."""
    body: dict[str, Any] = {"label": "-".join(scopes) or "default", **more}
    if scopes:
        body["scopes"] = list(scopes)
    response = client.post("/api/v1/tokens", json=body, headers=auth)
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def _event(**fields: Any) -> dict[str, Any]:
    return {
        "event_id": "req_1", "provider": "anthropic", "native_model": "claude-sonnet-4-5",
        "ts": "2026-07-10T10:00:00Z", "input_tokens": 1, "output_tokens": 1, **fields,
    }


def _batch(machine: str = "pc", **fields: Any) -> dict[str, Any]:
    return {"machine": {"name": machine}, "events": [_event(**fields)]}


# --- memory -----------------------------------------------------------------


def _endless(sent: list[int], chunks: int) -> Iterator[bytes]:
    for _ in range(chunks):
        sent.append(1)
        yield b" " * 65536


def test_a_body_without_a_token_is_not_read(client: TestClient) -> None:
    response = client.post(_EVENTS, content=b'{"machine": 1}')
    # Validation of the body would have answered 422.
    assert response.status_code == 401
    wrong = client.post(_EVENTS, content=b"{}", headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401


def test_a_chunked_body_is_cut_off_at_the_limit(
    client: TestClient, auth: dict[str, str]
) -> None:
    sent: list[int] = []
    for path in (_EVENTS, "/api/v2/ingest/events"):
        response = client.post(path, content=_endless(sent, 100), headers=auth)
        assert response.status_code == 413, path


def test_a_gzip_bomb_is_not_unpacked(client: TestClient, auth: dict[str, str]) -> None:
    headers = {**auth, "Content-Encoding": "gzip"}
    bomb = gzip.compress(b" " * (64 * 1024 * 1024))
    response = client.post("/api/v2/ingest/validate", content=bomb, headers=headers)
    assert response.status_code == 413
    cut = client.post("/api/v2/ingest/validate", content=bomb[:-9], headers=headers)
    assert cut.status_code == 413
    truncated = gzip.compress(b'{"schema_version": 2}')[:-4]
    assert (
        client.post("/api/v2/ingest/validate", content=truncated, headers=headers).status_code
        == 400
    )


def test_the_rate_limiter_forgets_and_keeps_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rate_limit, "MAX_KEYS", 50)
    now = [0.0]
    limiter = rate_limit.RateLimiter(2, 1.0, clock=lambda: now[0])
    for n in range(500):
        assert limiter.allow(f"token:{n}" + "x" * 30_000)
    assert len(limiter._state) <= 50
    assert all(len(key) == 32 for key in limiter._state)
    # A caller that keeps calling is not forgotten, so it stays limited.
    assert limiter.allow("busy")
    assert limiter.allow("busy")
    for n in range(40):
        limiter.allow(f"other:{n}")
    assert not limiter.allow("busy")
    now[0] = 10.0
    assert limiter.allow("busy")
    assert len(limiter._state) == 1


def test_refused_requests_leave_nothing_behind(client: TestClient) -> None:
    """One exception raised again and again kept every refused request alive."""

    def refuse(count: int) -> None:
        for n in range(count):
            header = {"Authorization": f"Bearer {n}" + "x" * 20_000}
            assert client.get("/api/v1/machines", headers=header).status_code == 401
        gc.collect()

    refuse(20)
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        refuse(100)
        grown = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert grown < 1_000_000, f"100 refused requests kept {grown} bytes"


def test_deeply_nested_json_is_a_client_error(client: TestClient, auth: dict[str, str]) -> None:
    nested = b'{"a":' * 100_000 + b"1" + b"}" * 100_000
    for path in ("/api/v2/ingest/events", _EVENTS):
        assert client.post(path, content=nested, headers=auth).status_code in (400, 422), path


def test_a_token_with_odd_characters_is_just_wrong(client: TestClient) -> None:
    header = {"Authorization": "Bearer t\u00f6ken".encode()}
    assert client.get("/api/v1/machines", headers=header).status_code == 401
    assert client.post(_EVENTS, content=b"{}", headers=header).status_code == 401


# --- the live stream --------------------------------------------------------


def test_the_stream_takes_the_token_from_the_first_message(
    client: TestClient, auth: dict[str, str]
) -> None:
    token = auth["Authorization"].removeprefix("Bearer ")
    with client.websocket_connect("/api/v1/stream") as stream:
        stream.send_json({"token": token})
        assert stream.receive_json() == {"type": "ready"}


@pytest.mark.parametrize(
    "first", ['{"token": "wrong"}', '{"token": 7}', "[]", "no json", '{"token": "\\ud800"}']
)
def test_the_stream_refuses_anything_else(client: TestClient, first: str) -> None:
    with client.websocket_connect("/api/v1/stream") as stream:
        stream.send_text(first)
        with pytest.raises(WebSocketDisconnect):
            stream.receive_json()


def test_the_stream_no_longer_takes_a_token_from_the_address(
    client: TestClient, auth: dict[str, str]
) -> None:
    """It would be in the log of the server."""
    token = auth["Authorization"].removeprefix("Bearer ")
    with client.websocket_connect(f"/api/v1/stream?token={token}") as stream:
        stream.send_text("{}")
        with pytest.raises(WebSocketDisconnect):
            stream.receive_json()


# --- tokens -----------------------------------------------------------------


def test_a_token_without_scopes_can_only_upload(
    client: TestClient, auth: dict[str, str]
) -> None:
    weak = _token(client, auth)
    assert client.post(_EVENTS, json=_batch(), headers=weak).status_code == 200
    assert client.get("/api/v1/machines", headers=weak).status_code == 403
    assert client.get("/api/v1/tokens", headers=weak).status_code == 403


def test_reading_does_not_allow_changing_anything(
    client: TestClient, auth: dict[str, str]
) -> None:
    """Every route that writes, whatever is added later."""
    reader = _token(client, auth, "query:read", "pricing:read")
    app = client.app
    assert isinstance(app, FastAPI)
    checked = 0
    for path, operations in app.openapi()["paths"].items():
        for method in sorted({"post", "put", "patch", "delete"} & set(operations)):
            url = path.replace("{rule_id}", "1").replace("{source_id}", "1")
            response = client.request(method, url, json={}, headers=reader)
            # A body may be refused before the scope is looked at.
            assert response.status_code in (403, 422), (method, path, response.status_code)
            if response.status_code == 422:
                assert _needs_more_than_reading(app, path, method), (method, path)
            checked += 1
    assert checked > 25


def _needs_more_than_reading(app: FastAPI, path: str, method: str) -> bool:
    """Whether the scope dependency of a route refuses a reader."""
    import asyncio
    import inspect

    from fastapi import HTTPException
    from fastapi.routing import APIRoute
    from tokemetry_server.api.auth import Principal

    reader = Principal(
        label="reader", scopes=frozenset({"query:read", "pricing:read"}),
        source_allowlist=None, is_bootstrap=False,
    )

    def routes(items: Any) -> Iterator[APIRoute]:
        for item in items:
            if isinstance(item, APIRoute):
                yield item
            elif hasattr(item, "routes"):
                yield from routes(item.routes)

    (route,) = [
        r for r in routes(app.routes) if r.path == path and method.upper() in (r.methods or ())
    ]
    pending = list(route.dependant.dependencies)
    while pending:
        dependency = pending.pop()
        pending.extend(dependency.dependencies)
        call = dependency.call
        if call is None or "principal" not in inspect.signature(call).parameters:
            continue
        if "request" in inspect.signature(call).parameters:
            continue
        try:
            asyncio.run(call(principal=reader))
        except HTTPException as exc:
            return exc.status_code == 403
    return False


def test_an_empty_allowlist_is_not_a_missing_one(
    client: TestClient, auth: dict[str, str]
) -> None:
    response = client.post(
        "/api/v1/tokens", json={"label": "x", "source_allowlist": []}, headers=auth
    )
    assert response.status_code == 422


def test_a_restricted_token_reports_only_for_its_computer(
    client: TestClient, auth: dict[str, str]
) -> None:
    laptop = _token(
        client, auth, "ingest:events", "ingest:limits", "ingest:aggregates",
        source_allowlist=["laptop"],
    )
    for machine, expected in (("laptop", 200), ("server", 403)):
        aggregate = {
            "schema_version": 2, "provider": "anthropic", "day": "2026-07-10",
            "native_model": "m", "machine": machine,
        }
        response = client.post(
            "/api/v2/ingest/aggregates",
            json={"schema_version": 2, "aggregates": [aggregate]}, headers=laptop,
        )
        assert response.status_code == expected, response.text
    assert client.post(_EVENTS, json=_batch("laptop"), headers=laptop).status_code == 200
    assert client.post(_EVENTS, json=_batch("server"), headers=laptop).status_code == 403
    assert (
        client.post(
            "/api/v1/ingest/bootstrap",
            json={
                "machine": {"name": "server"},
                "aggregates": [
                    {"provider": "anthropic", "day": "2026-07-10", "native_model": "m"}
                ],
            },
            headers=laptop,
        ).status_code
        == 403
    )
    snapshot = {
        "schema_version": 2, "provider": "anthropic", "window_kind": "five_hour",
        "ts": "2026-07-10T10:00:00Z", "utilization_pct": 1.0, "machine": "server",
    }
    body = {"schema_version": 2, "snapshots": [snapshot]}
    assert client.post("/api/v2/ingest/limits", json=body, headers=laptop).status_code == 403


def test_a_revoked_computer_cannot_report_anything(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine
) -> None:
    assert client.post(_EVENTS, json=_batch(), headers=auth).status_code == 200
    (source,) = client.get("/api/v2/sources", headers=auth).json()
    assert client.post(f"/api/v2/sources/{source['id']}/revoke", headers=auth).is_success

    limit = {
        "provider": "anthropic", "window_kind": "five_hour",
        "ts": "2026-07-10T10:00:00Z", "utilization_pct": 1.0,
    }
    limit_v2 = {**limit, "schema_version": 2, "machine": "pc"}
    named = {"type": "collector", "name": "pc", "version": "1", "instance_id": "pc"}
    day = {"provider": "anthropic", "day": "2026-07-10", "native_model": "m"}
    pc = {"name": "pc"}
    for path, body in (
        (_EVENTS, _batch(event_id="req_2")),
        ("/api/v1/ingest/limits", {"machine": pc, "snapshots": [limit]}),
        ("/api/v1/ingest/bootstrap", {"machine": pc, "aggregates": [day]}),
        ("/api/v2/ingest/limits", {"schema_version": 2, "snapshots": [limit_v2]}),
        (
            "/api/v2/ingest/limits",
            {"schema_version": 2, "snapshots": [{**limit_v2, "source": named}]},
        ),
        (
            "/api/v2/ingest/aggregates",
            {"schema_version": 2, "aggregates": [{**day, "schema_version": 2, "machine": "pc"}]},
        ),
    ):
        refused = client.post(path, json=body, headers=auth)
        assert refused.status_code == 403, (path, refused.text)
    with read_engine.connect() as conn:
        for table in ("usage_events_v2", "limit_snapshots"):
            count = conn.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()
            assert count == (1 if table == "usage_events_v2" else 0)
    # Another computer goes on.
    other = _batch("laptop", event_id="req_3")
    assert client.post(_EVENTS, json=other, headers=auth).status_code == 200
    # And it can be undone.
    undo = client.patch(f"/api/v2/sources/{source['id']}", json={"revoked": False}, headers=auth)
    assert undo.json()["revoked"] is False
    assert client.post(_EVENTS, json=_batch(event_id="req_2"), headers=auth).status_code == 200


def test_a_restricted_collector_cannot_pose_as_another_computer(
    client: TestClient, auth: dict[str, str]
) -> None:
    """Revoking the impostor would stop the computer it named."""
    token = _token(client, auth, "ingest:events", "ingest:limits", source_allowlist=["only-me"])
    for instance, machine, expected in (
        ("only-me", "only-me", 200), ("desktop", "only-me", 403), ("only-me", "desktop", 403),
    ):
        source = {
            "type": "collector", "name": "only-me", "version": "1", "instance_id": instance,
        }
        limit = {
            "schema_version": 2, "provider": "anthropic", "window_kind": "five_hour",
            "ts": "2026-07-10T10:00:00Z", "utilization_pct": 1.0, "machine": machine,
            "source": source,
        }
        response = client.post(
            "/api/v2/ingest/limits",
            json={"schema_version": 2, "snapshots": [limit]}, headers=token,
        )
        assert response.status_code == expected, (instance, machine)


def test_example_tokens_are_refused_at_start() -> None:
    with pytest.raises(ValidationError, match="example token"):
        Settings(api_bootstrap_token="tkm_change_me_to_a_long_random_token")


# --- content and output -----------------------------------------------------


def test_v1_does_not_store_content(
    client: TestClient, auth: dict[str, str], read_engine: sa.Engine
) -> None:
    extra = {"prompt": "secret plans", "web_search_requests": 2, "a": {"text": "more"}}
    assert client.post(_EVENTS, json=_batch(extra=extra), headers=auth).status_code == 200
    with read_engine.connect() as conn:
        stored = str(conn.execute(sa.text("SELECT extra FROM usage_events_v2")).scalar_one())
    assert "secret plans" not in stored
    assert "more" not in stored
    assert "web_search_requests" in stored


async def test_csv_names_do_not_run_as_formulas() -> None:
    response = csv_response("x.csv", ["name", "n"], [["=cmd|' /C calc'!A0", -1], ["ok", 2]])
    text = "".join([str(part) async for part in response.body_iterator])
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[1] == ["'=cmd|' /C calc'!A0", "-1"]
    assert rows[2] == ["ok", "2"]


async def test_a_name_with_an_accent_does_not_stop_alerts() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        notifier = NtfyNotifier(Settings(ntfy_topic="t"), http)
        assert await notifier.send("caf\u00e9\r\nPriority: 1", "body", "critical")
    assert seen[0].headers["title"].startswith("=?utf-8?B?")
    assert seen[0].headers["priority"] == "5"


def test_the_mail_password_does_not_follow_to_another_server(
    client: TestClient, auth: dict[str, str]
) -> None:
    channel = "/api/v1/alerts/channels/smtp"
    first = {"smtp_host": "mail.example", "smtp_password": "hunter2", "smtp_port": "587"}
    assert client.put(channel, json=first, headers=auth).status_code == 200
    for change in ({"smtp_host": "evil.example"}, {"smtp_port": "25"}, {"smtp_use_tls": "false"}):
        assert client.put(channel, json=change, headers=auth).status_code == 422, change
    same = {"smtp_host": "mail.example", "smtp_from": "a@b.example"}
    saved = client.put(channel, json=same, headers=auth)
    assert saved.status_code == 200
    assert "ter2" not in saved.text
    moved = {"smtp_host": "new.example", "smtp_password": "again"}
    assert client.put(channel, json=moved, headers=auth).status_code == 200


def test_a_secret_from_the_environment_stays_with_its_server(
    settings: Settings, auth: dict[str, str]
) -> None:
    provisioned = settings.model_copy(
        update={
            "smtp_host": "mail.example", "smtp_password": "hunter2", "ntfy_topic": "secret-topic",
        }
    )
    with TestClient(create_app(provisioned)) as client:

        def save(channel: str, **fields: str) -> int:
            url = f"/api/v1/alerts/channels/{channel}"
            return int(client.put(url, json=fields, headers=auth).status_code)

        assert save("smtp", smtp_host="evil.example", smtp_password="") == 422
        assert save("smtp", smtp_host="evil.example", smtp_password="made up") == 200
        assert save("smtp", smtp_password="") == 422
        assert save("smtp", smtp_password="", smtp_host="") == 200
        assert save("smtp", smtp_from="a@b.example") == 200
        # Each allowed alone; both at once must not add up to the refused one.
        for _ in range(5):
            assert save("smtp", smtp_host="mail.example", smtp_password="mine") == 200
            with ThreadPoolExecutor(2) as pool:
                moved = pool.submit(save, "smtp", smtp_host="evil.example", smtp_password="x")
                cleared = pool.submit(save, "smtp", smtp_password="")
                results = {moved.result(), cleared.result()}
            fields = client.get("/api/v1/alerts/channels", headers=auth).json()["channels"]
            smtp = next(c for c in fields if c["name"] == "smtp")["fields"]
            host = next(x["value"] for x in smtp if x["name"] == "smtp_host")
            # Moved last or first; if the clearing came after the move it was refused.
            assert host == "evil.example" and results <= {200, 422}
            password_is_ours = save("smtp", smtp_password="", smtp_host="evil.example") == 422
            assert password_is_ours
            assert save("smtp", smtp_password="", smtp_host="") == 200
        assert save("ntfy", ntfy_url="http://evil.example") == 422
        assert save("ntfy", ntfy_url="http://mine.example", ntfy_topic="new") == 200
        assert save("ntfy", ntfy_url="http://mine.example", ntfy_topic="x/../../admin?y") == 422


def test_mail_is_only_sent_to_a_server_with_a_valid_certificate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    used: list[ssl.SSLContext | None] = []

    class Server:
        def __init__(self, *_: object, **__: object) -> None: ...
        def __enter__(self) -> Server:
            return self
        def __exit__(self, *_: object) -> None: ...
        def starttls(self, context: ssl.SSLContext | None = None) -> None:
            used.append(context)
        def send_message(self, _: object) -> None: ...

    monkeypatch.setattr("smtplib.SMTP", Server)
    settings = Settings(smtp_host="m", smtp_from="a@b.example", smtp_to="c@d.example")
    assert SmtpNotifier(settings)._send_sync("t", "b")
    (context,) = used
    assert context is not None
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "http://u:p@nas/", "http://nas/x?y=1", "nas:80"]
)
def test_notification_addresses_are_plain_web_addresses(
    client: TestClient, auth: dict[str, str], url: str
) -> None:
    response = client.put(
        "/api/v1/alerts/channels/ntfy", json={"ntfy_url": url}, headers=auth
    )
    assert response.status_code == 422


def test_pages_only_load_what_the_server_has(client: TestClient) -> None:
    policy = client.get("/api/v1/health").headers["content-security-policy"]
    assert policy.startswith("default-src 'self'")
    assert "script-src" not in policy
    # These load scripts from a CDN into the origin that stores the token.
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert "content-security-policy" in client.get("/docs/x").headers


# --- data loss --------------------------------------------------------------


def test_success_is_only_reported_after_the_commit(
    settings: Settings, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A collector drops its batch on 200."""
    logging.getLogger("uvicorn.error").disabled = False
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:

        async def failing(self: object) -> None:
            raise sa.exc.OperationalError("COMMIT", {}, Exception("disk full"))

        monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.commit", failing)
        response = client.post(_EVENTS, json=_batch(), headers=auth)
    assert response.status_code == 500


def test_an_absurd_token_count_is_refused(client: TestClient, auth: dict[str, str]) -> None:
    """Its sum did not fit into the database, which stopped all pricing."""
    absurd = _batch(output_tokens=2**62)
    assert client.post(_EVENTS, json=absurd, headers=auth).status_code == 422
    event = {
        "schema_version": 2, "event_id": "e", "event_kind": "attempt", "finality": "final",
        "sequence": 0, "provider": "openai", "native_model": "m", "input_tokens": 2**62,
        "ts_started": "2026-07-10T10:00:00Z",
        "source": {"type": "sdk", "name": "s", "version": "1"},
    }
    body = {"schema_version": 2, "events": [event]}
    assert client.post("/api/v2/ingest/events", json=body, headers=auth).status_code == 422
