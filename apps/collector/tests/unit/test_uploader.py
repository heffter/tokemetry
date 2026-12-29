"""Unit tests for the HTTP uploader."""

import httpx
from tokemetry_collector.uploader import Uploader


def _uploader(handler: object) -> Uploader:
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    client = httpx.Client(transport=transport)
    return Uploader("http://server", "tkm_token", client=client)


def test_send_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/ingest/events"
        assert request.headers["authorization"] == "Bearer tkm_token"
        return httpx.Response(200, json={"accepted": 1})

    uploader = _uploader(handler)
    assert uploader.send("events", {"machine": {}, "events": []}) is True


def test_send_rejected_status_returns_false() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"detail": "bad"})

    assert _uploader(handler).send("events", {}) is False


def test_send_network_error_returns_false() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert _uploader(handler).send("events", {}) is False


def test_endpoint_paths() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200)

    uploader = _uploader(handler)
    uploader.send("events", {})
    uploader.send("limits", {})
    uploader.send("bootstrap", {})
    assert seen == [
        "/api/v1/ingest/events",
        "/api/v2/ingest/limits",
        "/api/v1/ingest/bootstrap",
    ]


def _server(status: int, denied: str = "") -> Uploader:
    """A tokemetry server that answers ``denied`` with ``status``, else accepts."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/health":
            return httpx.Response(200, json={"status": "ok"})
        assert request.headers["authorization"] == "Bearer tkm_token"
        return httpx.Response(status if request.url.path.endswith(denied) else 422)

    return _uploader(handler)


def test_check_accepts_a_working_server() -> None:
    assert _server(200, "/validate").check() is None


def test_check_names_the_problem_with_the_token() -> None:
    assert "does not know" in str(_server(401, "/validate").check())
    assert "ingest:limits" in str(_server(403, "/limits").check())
    assert "HTTP 500" in str(_server(500, "/limits").check())


def test_check_does_not_take_another_web_server_for_tokemetry() -> None:
    uploader = _uploader(lambda _: httpx.Response(200, text="<html>DSM</html>"))
    assert "not a tokemetry server" in str(uploader.check())


def test_check_reports_an_unreachable_server() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert "cannot reach http://server" in str(_uploader(handler).check())
