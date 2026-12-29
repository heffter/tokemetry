"""Unit tests for the collector runner (tail, queue, drain, bootstrap)."""

import itertools
import re
import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from loguru import logger
from tokemetry_collector.config import CollectorConfig
from tokemetry_collector.runner import Collector
from tokemetry_collector.state import CollectorState
from tokemetry_collector.uploader import Uploader
from tokemetry_core.providers.fake import FakeLimitsSource, FakeUsageSource


class _Server:
    """A controllable fake ingest server backing an httpx MockTransport."""

    def __init__(self) -> None:
        self.up = True
        self.received: list[tuple[str, dict[str, object]]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("down")
        kind = request.url.path.rsplit("/", 1)[-1]
        import json

        self.received.append((kind, json.loads(request.content)))
        return httpx.Response(200, json={"accepted": 1})


@pytest.fixture
def config(tmp_path: Path) -> CollectorConfig:
    return CollectorConfig(
        server_url="http://server",
        api_token="tkm_token",
        machine_name="box-1",
        state_db_path=tmp_path / "state.sqlite3",
        upload_batch_size=500,
    )


@pytest.fixture
def state(config: CollectorConfig) -> Iterator[CollectorState]:
    with CollectorState(config.state_db_path) as store:
        yield store


@pytest.fixture
def server() -> _Server:
    return _Server()


def _uploader(server: _Server) -> Uploader:
    client = httpx.Client(transport=httpx.MockTransport(server.handler))
    return Uploader("http://server", "tkm_token", client=client)


def test_tail_enqueues_uploads_and_advances_offset(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    source = FakeUsageSource(files=1, events_per_file=2)
    collector = Collector(config, state, _uploader(server), [source])

    stats = collector.collect_once()

    assert stats.events_found == 2
    assert stats.batches_uploaded == 1
    assert state.queue_size() == 0
    assert server.received[0][0] == "events"
    uploaded_events = server.received[0][1]["events"]
    assert isinstance(uploaded_events, list)
    assert len(uploaded_events) == 2
    # Second cycle finds nothing new (offset at end of file).
    second = collector.collect_once()
    assert second.events_found == 0


def test_offline_keeps_batch_queued(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    server.up = False
    collector = Collector(config, state, _uploader(server), [FakeUsageSource()])

    stats = collector.collect_once()

    assert stats.batches_failed == 1
    assert stats.batches_uploaded == 0
    assert state.queue_size() == 1
    # When the server returns, the queued batch uploads without re-tailing.
    server.up = True
    recovered = collector.collect_once()
    assert recovered.batches_uploaded == 1
    assert state.queue_size() == 0


def test_dry_run_changes_nothing(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    collector = Collector(config, state, _uploader(server), [FakeUsageSource()], dry_run=True)

    stats = collector.collect_once()

    assert stats.events_found == 2
    assert stats.batches_enqueued == 0
    assert state.queue_size() == 0
    assert server.received == []
    assert state.get_offset("fake:FakeUsageSource", "fake-source-0.log") is None


def test_truncated_file_reparsed(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    source = FakeUsageSource(files=1, events_per_file=2)
    collector = Collector(config, state, _uploader(server), [source])
    collector.collect_once()
    # Simulate rotation: stored offset is now beyond a shrunken file.
    state.set_offset("fake:FakeUsageSource", "fake-source-0.log", 999_999, 999_999)

    stats = collector.collect_once()

    assert stats.events_found == 2  # re-read from the start


def test_batch_chunking(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    config.upload_batch_size = 1
    source = FakeUsageSource(files=1, events_per_file=3)
    collector = Collector(config, state, _uploader(server), [source])

    stats = collector.collect_once()

    assert stats.batches_uploaded == 3  # one event per batch


def test_limits_polled_and_uploaded(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    collector = Collector(config, state, _uploader(server), [], [FakeLimitsSource()])

    stats = collector.collect_once()

    assert stats.limits_found == 2
    kinds = [kind for kind, _ in server.received]
    assert "limits" in kinds


def test_unavailable_limits_degrade(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    collector = Collector(config, state, _uploader(server), [], [FakeLimitsSource(fail=True)])

    stats = collector.collect_once()

    assert stats.limits_found == 0
    assert server.received == []


def test_bootstrap_runs_once(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    collector = Collector(config, state, _uploader(server), [FakeUsageSource()])

    first = collector.run_bootstrap()
    second = collector.run_bootstrap()

    assert first == 1
    assert second == 0
    assert state.get_meta("bootstrap_done") == "1"


def test_the_plan_is_reported_before_the_usage(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    """Else the server books the whole history as money spent, and then again."""
    collector = Collector(
        config, state, _uploader(server), [FakeUsageSource()], [FakeLimitsSource()]
    )

    collector.collect_once()

    assert [kind for kind, _ in server.received] == ["limits", "events"]


@pytest.fixture
def messages() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message.record["message"])))
    yield lines
    logger.remove(sink)


def _run(collector: Collector, stop: threading.Event, step: float) -> None:
    """Run the first cycle with a clock that moves ``step`` seconds per look."""
    seconds = itertools.count(step=step)
    collector.run(stop, monotonic=lambda: float(next(seconds)))


def test_a_long_first_upload_reports_its_progress(
    config: CollectorConfig, state: CollectorState, server: _Server, messages: list[str]
) -> None:
    stop = threading.Event()
    config = config.model_copy(update={"upload_batch_size": 1})
    source = FakeUsageSource(files=4, events_per_file=2)
    uploader = _uploader(server)
    collector = Collector(config, state, uploader, [source])
    send = uploader.send

    def last_one_stops(kind: str, payload: dict[str, object]) -> bool:
        if len(server.received) == 7:
            stop.set()
        return send(kind, payload)

    uploader.send = last_one_stops  # type: ignore[method-assign]
    _run(collector, stop, step=100)

    assert any(re.fullmatch(r"reading: \d files and \d events so far", m) for m in messages)
    sending = [m for m in messages if m.startswith("sending: ")]
    assert re.fullmatch(r"sending: \d batches done, \d to go, about \d+ min left", sending[-1])
    assert messages[-1] == "cycle: files=4 events=8 uploaded=8 failed=0 queued=0"


def test_a_short_cycle_says_only_its_result(
    config: CollectorConfig, state: CollectorState, server: _Server, messages: list[str]
) -> None:
    stop = threading.Event()
    collector = Collector(config, state, _uploader(server), [FakeUsageSource(files=4)])

    def stop_instead(timeout: float | None = None) -> bool:
        stop.set()
        return True

    stop.wait = stop_instead  # type: ignore[method-assign]
    _run(collector, stop, step=0.1)

    assert [m.split(":")[0] for m in messages] == ["cycle"]


def test_a_stop_does_not_wait_for_the_whole_queue(
    config: CollectorConfig, state: CollectorState, server: _Server
) -> None:
    stop = threading.Event()
    config = config.model_copy(update={"upload_batch_size": 1})
    uploader = _uploader(server)
    collector = Collector(config, state, uploader, [FakeUsageSource(files=4, events_per_file=2)])
    send = uploader.send

    def stopped_meanwhile(kind: str, payload: dict[str, object]) -> bool:
        stop.set()
        return send(kind, payload)

    uploader.send = stopped_meanwhile  # type: ignore[method-assign]
    collector.run(stop)

    assert len(server.received) == 1
    assert state.queue_size() == 7  # sent after the next start
