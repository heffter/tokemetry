"""Fill an empty Tokemetry server with INVENTED usage, to try the dashboard.

Every computer, project, session and number below is made up. The script uses
the public ingest API only and needs nothing but Python 3.11 or newer:

    python tools/demo/seed.py http://localhost:8787

The administrator token comes from TOKEMETRY_TOKEN or a hidden prompt. All demo
events have ids starting with "demo-", source version "demo" and environment
"demo". Use a throwaway server: there is no command to take the data out again.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

DAYS = 60
SEED = 7
BATCH = 500  # events per request; the server accepts 1000
LIVE_SECONDS = 20
AGENTS = ("explore", "tests", "review")


@dataclass(frozen=True)
class Tool:
    """One thing that reports usage, and what its work looks like."""

    kind: str  # source type: collector, gateway or sdk
    name: str
    machine: str
    sessions_per_day: int
    calls: tuple[int, int]  # calls per session, from-to
    context: int  # tokens in the prompt when a session starts
    models: dict[tuple[str, str], int]  # (provider, model) -> weight
    projects: tuple[str, ...]
    helper: str | None = None  # model of the sub-agents, if it starts any


#: Model names must exist in the price data, or their cost stays empty.
TOOLS = (
    Tool("collector", "collector", "workstation", 4, (12, 32), 45_000,
         {("anthropic", "claude-opus-5-5"): 2, ("anthropic", "claude-sonnet-5-5"): 3},
         ("web-shop", "mobile-app"), helper="claude-haiku-4-5"),
    Tool("collector", "collector", "travel-laptop", 1, (6, 18), 35_000,
         {("anthropic", "claude-sonnet-5-5"): 1}, ("web-shop", "team-wiki")),
    Tool("gateway", "aiProviderProxy", "home-server", 6, (6, 24), 40_000,
         {("openai", "gpt-6.1-sol"): 6, ("google", "gemini-4-argon"): 3,
          ("deepseek", "deepseek-v4-pro"): 3, ("zai", "glm-5.4"): 2, ("xai", "grok-4.7"): 1},
         ("mobile-app", "data-pipeline", "team-wiki")),
    Tool("sdk", "support-bot", "app-server", 8, (1, 4), 3_000,
         {("openai", "gpt-6-luna"): 3, ("google", "gemini-3.8-flash"): 2}, ("support-bot",)),
)
#: What the gateway tries next when a model fails.
FALLBACK = {
    "gpt-6.1-sol": "gpt-6-luna",
    "gemini-4-argon": "gemini-3.8-flash",
    "deepseek-v4-pro": "deepseek-v4-flash",
}
FAILURES = ((429, "rate_limited"), (503, "overloaded"), (504, "timeout"))
#: (provider, window, percent used now, hours per window, hours until reset, unit)
LIMITS = (
    ("anthropic", "seven_day", 82.0, 168, 39, None),
    ("openai", "primary", 46.0, 5, 2, None),
    ("openai", "secondary", 31.0, 168, 88, None),
    ("zai", "prompt_5h", 58.0, 5, 1.5, "prompts"),
)


def source(tool: Tool) -> dict[str, str]:
    """The source object of a report; the version says it is demo data."""
    return {"type": tool.kind, "name": tool.name, "version": "demo", "instance_id": tool.machine}


def call(rng: random.Random, tool: Tool, provider: str, model: str, start: datetime,
         context: int, cold: bool, **more: Any) -> dict[str, Any]:
    """Build one successful call to a model."""
    latency = rng.randint(1_500, 14_000)
    cached = 0 if cold else int(context * rng.uniform(0.80, 0.95))
    fresh = context - cached
    tokens = {"input_tokens": fresh, "cache_read_tokens": cached,
              "reasoning_tokens": rng.randint(100, 3_000)}
    if provider == "anthropic":  # the only one here that bills cache writes
        tokens = {"input_tokens": fresh // 10, "cache_read_tokens": cached,
                  "cache_write_short_tokens": fresh - fresh // 10}
    return {
        "schema_version": 2, "event_kind": "attempt", "finality": "final", "sequence": 0,
        "event_id": f"demo-{rng.getrandbits(64):016x}-{int(start.timestamp())}",
        "provider": provider, "native_model": model, "requested_model": model,
        "routed_model": model,
        "ts_started": start.isoformat(),
        "ts_completed": (start + timedelta(milliseconds=latency)).isoformat(),
        "latency_ms": latency, "time_to_first_token_ms": latency // 5,
        "machine": tool.machine, "environment": "demo", "source": source(tool),
        "output_tokens": rng.randint(150, 2_400), **tokens,
        "success": True, "outcome": "success", "http_status": 200, "streaming": True,
        **more,
    }


def with_failure(rng: random.Random, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn a call into a failed one, followed by the fallback model if there is one."""
    status, outcome = rng.choice(FAILURES)
    failed = event | {"success": False, "outcome": outcome, "http_status": status}
    failed |= {key: 0 for key in event if key.endswith("_tokens")}
    model = event["native_model"]
    if model not in FALLBACK:
        return [failed]
    request = "demo-r" + event["event_id"][5:]
    failed |= {"logical_request_id": request,
               "routing": {"policy": "cascade", "reason": "default", "attempt_index": 0}}
    later = datetime.fromisoformat(event["ts_completed"])
    second = event | {
        "event_id": event["event_id"] + "-2", "native_model": FALLBACK[model],
        "routed_model": FALLBACK[model],
        "logical_request_id": request, "ts_started": later.isoformat(),
        "ts_completed": (later + timedelta(milliseconds=event["latency_ms"])).isoformat(),
        "routing": {"policy": "cascade", "reason": "fallback", "attempt_index": 1,
                    "fallback_from": model, "fallback_trigger": outcome},
    }
    return [failed, second]


def session(rng: random.Random, tool: Tool, start: datetime) -> Iterator[dict[str, Any]]:
    """One working session: a growing conversation, sometimes with sub-agents."""
    provider, model = rng.choices(list(tool.models), list(tool.models.values()))[0]
    trace, span = f"{rng.getrandbits(128):032x}", f"{rng.getrandbits(64):016x}"
    shared = {"session_id": f"{rng.getrandbits(48):012x}", "project": rng.choice(tool.projects),
              "trace_id": trace}
    helpers = rng.sample(AGENTS, 2) if tool.helper and rng.random() < 0.6 else []
    context = tool.context
    for number in range(rng.randint(*tool.calls)):
        main = call(rng, tool, provider, model, start, context, number == 0,
                    agent_id="main", span_id=span if number == 0 else f"{rng.getrandbits(64):016x}",
                    **shared)
        yield from with_failure(rng, main) if rng.random() < 0.05 else [main]
        if tool.helper and number in (3, 4, 5, 6) and helpers:
            yield call(rng, tool, provider, tool.helper, start + timedelta(seconds=5),
                       12_000 + 2_000 * number, number < 5, agent_id=helpers[number % 2],
                       span_id=f"{rng.getrandbits(64):016x}", parent_span_id=span, **shared)
        context += rng.randint(1_000, 8_000)
        start += timedelta(seconds=rng.randint(20, 150))


def history(rng: random.Random, now: datetime) -> list[dict[str, Any]]:
    """All events of the last DAYS days, oldest first; nothing in the future."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    starts: list[tuple[datetime, Tool]] = []
    for ago in range(DAYS, -1, -1):
        day = midnight - timedelta(days=ago)
        busy = (0.35 if day.weekday() >= 5 else 1.0) * (1.2 - 0.6 * ago / DAYS)
        for tool in TOOLS:
            for _ in range(round(tool.sessions_per_day * busy * rng.uniform(0.6, 1.4))):
                hour = min(23.0, max(0.0, rng.gauss(13, 3.5)))
                starts.append((day + timedelta(hours=hour), tool))
    # Something is always going on right now, whatever the time of day.
    starts += [(now - timedelta(minutes=25), tool) for tool in TOOLS]
    events = [event for start, tool in starts for event in session(rng, tool, start)]
    return sorted((e for e in events if e["ts_completed"] <= now.isoformat()),
                  key=lambda e: str(e["ts_started"]))


def limit_readings(now: datetime, ages: range) -> list[dict[str, Any]]:
    """Readings of every limit, `ages` minutes ago: rising, and 0 after a reset."""
    readings = []
    for minutes in ages:
        for provider, window, percent, length, left, unit in LIMITS:
            elapsed = length - left - minutes / 60  # hours since this window began
            resets = now + timedelta(hours=left)
            while elapsed < 0:
                elapsed += length
                resets -= timedelta(hours=length)
            readings.append({
                "schema_version": 2, "provider": provider, "window_kind": window,
                "ts": (now - timedelta(minutes=minutes)).isoformat(),
                "utilization_pct": min(100.0, round(percent * elapsed / (length - left), 1)),
                "resets_at": resets.isoformat(), "unit": unit,
                "machine": TOOLS[0].machine, "source": source(TOOLS[0]),
            })
    return readings


class Server:
    """The few API calls the script needs."""

    def __init__(self, url: str, token: str) -> None:
        self._url = url.rstrip("/")
        self._token = token

    def __call__(self, path: str, body: dict[str, Any] | None = None) -> Any:
        """GET `path`, or POST `body` to it; stop with a clear message on an error."""
        request = urllib.request.Request(
            self._url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
            method="GET" if body is None else "POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:500]
            sys.exit(f"{path}: HTTP {error.code} {detail}")
        except OSError as error:
            sys.exit(f"{path}: {error}")


def check_prices(server: Server) -> None:
    """Name the demo models for which the server has no price."""
    wanted = {pair for tool in TOOLS for pair in tool.models}
    wanted |= {("anthropic", tool.helper) for tool in TOOLS if tool.helper}
    for tool in TOOLS:
        if tool.kind == "gateway":
            wanted |= {(p, FALLBACK[m]) for p, m in tool.models if m in FALLBACK}
    for provider, model in sorted(wanted):
        if not server(f"/api/v2/pricing?provider={provider}&native_model={model}"):
            print(f"  no price for {provider} {model}: its cost will be missing")


def main() -> None:
    """Fill the server, then optionally keep sending."""
    parser = argparse.ArgumentParser(
        description="Fill an empty Tokemetry server with invented usage.")
    parser.add_argument("url", help="address of the server, such as http://localhost:8787")
    parser.add_argument("--force", action="store_true", help="also if the server has usage")
    parser.add_argument("--live", action="store_true", help="then keep sending until Ctrl+C")
    args = parser.parse_args()
    if not args.url.startswith(("http://", "https://")):
        parser.error("the address must start with http:// or https://")
    token = os.environ.get("TOKEMETRY_TOKEN") or getpass.getpass("Administrator token: ")
    server = Server(args.url, token)

    if server("/api/v1/summary/overview")["total_tokens"] and not args.force:
        sys.exit("This server already has usage. Demo data cannot be taken out again;"
                 " use an empty server, or --force if you are sure.")
    check_prices(server)
    # A fixed seed gives the same data on every run.
    rng = random.Random(SEED)
    events = history(rng, datetime.now(UTC))
    for first in range(0, len(events), BATCH):
        batch = events[first:first + BATCH]
        server("/api/v2/ingest/events", {"schema_version": 2, "events": batch})
        print(f"Sent {first + len(batch)} of {len(events)} invented events")
    readings = limit_readings(datetime.now(UTC), range(1440, -1, -20))  # a day, every 20 minutes
    server("/api/v2/ingest/limits", {"schema_version": 2, "snapshots": readings})
    print("Done. The server works out the costs in the background, 500 events every 30 seconds.")

    while args.live:
        time.sleep(LIVE_SECONDS)
        now = datetime.now(UTC)
        tool = rng.choice(TOOLS)
        event = next(session(rng, tool, now - timedelta(seconds=15)))
        server("/api/v2/ingest/events", {"schema_version": 2, "events": [event]})
        server("/api/v2/ingest/limits",
               {"schema_version": 2, "snapshots": limit_readings(now, range(1))})


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
