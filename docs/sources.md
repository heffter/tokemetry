# Connect your tools

Tokemetry stores one record per AI call: provider, model, token counts, time,
and where it came from. It does not matter which provider or tool made the call.
This page shows the four ways to get these records in. You can use several at the
same time.

## Which way is for me?

| What you use | How to connect it |
|---|---|
| Claude Code | The [collector](#1-collector-reads-files-on-your-computer) on each computer. |
| Codex, or another tool that lets you set the address of the API | The [gateway](#2-gateway-for-tools-you-cannot-change). |
| An app that already sends OpenTelemetry GenAI traces | The [OpenTelemetry receiver](#3-opentelemetry). |
| Your own script, app or agent, with any provider | The [HTTP API](#4-http-api): one request per call. |
| A tool that writes its usage to a local file | [Your own source](#add-your-own-source-to-the-collector) for the collector, or a script that uses the HTTP API. |
| Only the limits of a subscription: Anthropic, OpenAI Codex, Z.ai coding plan | The [collector](#1-collector-reads-files-on-your-computer). |

Every way needs a running [server](deployment/docker.md) and a token. Make the
token in the dashboard under **Settings > API tokens**: kind **Collector** for
the collector, OpenTelemetry and your own scripts, kind **Gateway** for the
gateway. Use a separate token for each computer or app, so that you can revoke
one without touching the others.

The examples use `http://192.168.1.20:8787`. Put the address of your server
there. The shell and Python examples read both values from the environment:

```bash
export TOKEMETRY_URL=http://192.168.1.20:8787
export TOKEMETRY_TOKEN=tkm_...
```

The server knows the prices of the usual providers and keeps them current by
itself. Details: [How prices are found](#how-prices-are-found).

## 1. Collector: reads files on your computer

The collector is a small background program for Windows, Linux and macOS. Built
in today:

| What | Reads | Default |
|---|---|---|
| Usage of Claude Code | its local transcripts in `~/.claude` | on |
| Limits of an Anthropic subscription | the provider, with the sign-in of Claude Code | on |
| Limits of OpenAI Codex | the provider, with the sign-in in `~/.codex` | off |
| Limits of the Z.ai coding plan | the provider, with the key in `~/.zai` | off |

It does not read the local logs of any other tool. "Limits" means how full your
subscription windows are, not the usage itself: for the usage of Codex, use the
gateway.

From a clone of the repository, on Linux and macOS:

```bash
deploy/collector/install.sh --server-url http://192.168.1.20:8787
```

On Windows:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\collector\install.ps1 -ServerUrl http://192.168.1.20:8787
```

It asks for the token, checks it, and starts the collector. To turn on the
limits of Codex, set this in `~/.config/tokemetry/collector.toml` and restart
the collector:

```toml
[limits.openai_codex]
enabled = true
```

If you do not use Claude Code, set `enabled = false` under
`[sources.claude_code]` and `[limits.anthropic_oauth]`.

More: [collector guide](deployment/collector.md).

## 2. Gateway: for tools you cannot change

[aiProviderProxy](https://github.com/heffter/aiProviderProxy) is a separate
program that runs on your computer, between your tools and the providers. It
speaks the API formats of Anthropic and OpenAI, and can report the usage that
goes through it to Tokemetry. That works for tools that let you change the API
address.

Install it as its README describes. Then add this to
`~/.aiproviderproxy/config.json`:

```json
{
  "integrations": {
    "tokemetry": {
      "enabled": true,
      "baseUrl": "http://192.168.1.20:8787",
      "allowPrivateNetwork": true,
      "credential": { "type": "env", "name": "TOKEMETRY_API_KEY" },
      "machine": "my-laptop",
      "project": { "mode": "raw" }
    }
  }
}
```

- `credential` names the environment variable that holds the token. A file works
  too: `{ "type": "file", "path": "/path/to/token" }`.
- `allowPrivateNetwork` is needed when the server is on your own network or on
  the same computer.
- `machine` is the name the dashboard shows. If the collector runs on this
  computer too, use the same name.
- `project`: `raw` sends the project as it is. Without this line the gateway sends
  a hash, and the dashboard shows that instead of a name.

Start the gateway again and point a tool at it:

```bash
aipp connect codex                                  # Codex
export OPENAI_BASE_URL=http://127.0.0.1:4100/v1     # programs that use an OpenAI SDK
aipp tokemetry status                               # does the export work?
```

You can use the gateway and the collector together for Claude Code. When both
report the same provider request, the server keeps one record.

More: [what a gateway sends](integrations/ai-provider-proxy.md).

## 3. OpenTelemetry

The server can receive traces with the GenAI conventions of OpenTelemetry. This
is off by default. Set it on the server and restart it:

```
TOKEMETRY_OTEL_RECEIVER_ENABLED=true
```

The address is `/api/v2/otel/v1/traces`. This is a complete call, for one
request to a Google model:

```bash
NOW=$(date +%s)
curl -sS -X POST "$TOKEMETRY_URL/api/v2/otel/v1/traces" \
  -H "Authorization: Bearer $TOKEMETRY_TOKEN" \
  -H "Content-Type: application/json" \
  -d @- <<EOF
{
  "resourceSpans": [{
    "scopeSpans": [{
      "spans": [{
        "traceId": "$(openssl rand -hex 16)",
        "spanId": "$(openssl rand -hex 8)",
        "name": "chat gemini-2.5-flash",
        "startTimeUnixNano": "$((NOW - 2))000000000",
        "endTimeUnixNano": "${NOW}000000000",
        "attributes": [
          {"key": "gen_ai.provider.name", "value": {"stringValue": "gcp.gemini"}},
          {"key": "gen_ai.request.model", "value": {"stringValue": "gemini-2.5-flash"}},
          {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "1200"}},
          {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "300"}}
        ]
      }]
    }]
  }]
}
EOF
```

The answer is `{"partialSuccess":{},"accepted":1}`. If `accepted` is 0, no span
named a provider, or the server already had these spans.

Three things to know:

- Only JSON is accepted, not protobuf. It may be compressed with gzip.
- The provider can be in `gen_ai.provider.name` or in the older `gen_ai.system`.
  The names of the conventions are translated to those in
  [the table below](#how-prices-are-found): `gcp.gemini` becomes `google`.
- The standard attributes for prompts and answers are removed before anything is
  stored.

More: [OpenTelemetry](integrations/opentelemetry.md).

## 4. HTTP API

Send one record for each call you made. Any provider name and any model name is
accepted.

### With curl

```bash
curl -sS -X POST "$TOKEMETRY_URL/api/v2/ingest/events" \
  -H "Authorization: Bearer $TOKEMETRY_TOKEN" \
  -H "Content-Type: application/json" \
  -d @- <<EOF
{
  "schema_version": 2,
  "events": [{
    "schema_version": 2,
    "event_id": "$(openssl rand -hex 16)",
    "event_kind": "attempt",
    "finality": "final",
    "sequence": 0,
    "provider": "google",
    "native_model": "gemini-2.5-flash",
    "ts_started": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
    "input_tokens": 1200,
    "output_tokens": 300,
    "success": true,
    "machine": "my-laptop",
    "project": "my-app",
    "source": {"type": "sdk", "name": "my-script", "version": "1.0"}
  }]
}
EOF
```

The answer contains `"accepted":1`.

### With Python

This needs only Python itself. It turns the answer of the OpenAI Chat
Completions API into a record and sends it:

```python
"""Report one OpenAI call to Tokemetry."""

import json
import os
import urllib.request
from datetime import datetime, timezone


def report(response: dict, project: str) -> dict:
    usage = response["usage"]
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
    event = {
        "schema_version": 2,
        "event_id": response["id"],
        "event_kind": "attempt",
        "finality": "final",
        "sequence": 0,
        "provider": "openai",
        "native_model": response["model"],
        "ts_started": datetime.fromtimestamp(response["created"], timezone.utc).isoformat(),
        # Each token is counted once: OpenAI includes the cached tokens in the
        # input and the reasoning tokens in the output, Tokemetry does not.
        "input_tokens": usage["prompt_tokens"] - cached,
        "cache_read_tokens": cached,
        "output_tokens": usage["completion_tokens"] - reasoning,
        "reasoning_tokens": reasoning,
        "success": True,
        "machine": "my-laptop",
        "project": project,
        "source": {"type": "sdk", "name": "my-app", "version": "1.0"},
    }
    request = urllib.request.Request(
        os.environ["TOKEMETRY_URL"] + "/api/v2/ingest/events",
        data=json.dumps({"schema_version": 2, "events": [event]}).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["TOKEMETRY_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as answer:
        return json.load(answer)


if __name__ == "__main__":
    # A sample answer. With the OpenAI package use: response.model_dump()
    sample = {
        "id": "chatcmpl-example-1",
        "model": "gpt-5-mini",
        "created": int(datetime.now(timezone.utc).timestamp()),
        "usage": {
            "prompt_tokens": 1200,
            "prompt_tokens_details": {"cached_tokens": 1000},
            "completion_tokens": 300,
            "completion_tokens_details": {"reasoning_tokens": 100},
        },
    }
    print(report(sample, project="my-app"))
```

### Good to know

- `event_id` must be unique per provider. Take the id of the provider's answer
  if there is one. Sending the same record again is safe: it is counted once. So
  after a timeout, send it again with the same id.
- `input_tokens` is the input **without** the tokens read from the cache;
  `cache_read_tokens` has those.
- Send no prompts and no answers. The API has no field for them and refuses
  fields it does not know.
- For many records, send up to 1000 in one `events` list, or use the
  [Python or TypeScript client](../packages/clients/README.md), which splits
  them and tries again when the server is busy.

More: [ingest API](api/ingest-v2.md),
[all fields](architecture/usage-event-v2.md).

## How prices are found

A record holds tokens, not money. The server finds the price by **provider**,
**model** and the **date** of the call, and calculates the cost shortly after the
record arrives.

The server comes with a price list and compares it with the public list of
LiteLLM once a day. New models get their price, and a changed price applies from
the day of the change, so past usage keeps the price of its day. Records that
waited for a price get their cost as soon as there is one. The Pricing page shows
when the last check was. A price that jumps beyond belief is not taken over, but
noted under Data quality. `TOKEMETRY_PRICE_UPDATES_ENABLED=false` switches the
daily check off.

The list covers these providers, under these names:

| Provider | Name in the record |
|---|---|
| Anthropic | `anthropic` |
| OpenAI | `openai` |
| Google (Gemini API) | `google` |
| xAI | `xai` |
| DeepSeek | `deepseek` |
| Perplexity | `perplexity` |
| Together | `together` |
| OpenRouter | `openrouter` |
| Z.ai | `zai` |
| Mistral AI | `mistral` |
| Moonshot AI (Kimi) | `moonshot` |
| Cohere | `cohere` |
| Groq | `groq` |
| Amazon Bedrock | `bedrock`, with the full model id, such as `eu.anthropic.claude-sonnet-5` |
| Azure OpenAI | `azure` |
| Google Vertex AI | `vertex` |

Azure and Vertex AI are listed with their general prices. Regional surcharges on
Azure, and models of other vendors on Vertex AI such as Llama, are not.

For everything else, or if you pay other prices than the list says, add your own
price under **Pricing > Create rate card**: one card with the unit `input_token`
and one with `output_token`. The price is in USD for **one** token, so 3 USD per
million tokens is `0.000003`. The form suggests priority 200, which wins over
every listed price.

Your own price is never replaced by the daily check. Records without a price get
it by themselves. To apply it also to records that already have a cost, use
**Pricing > Reprice a range**. The range ends at the start of the end date, so
choose tomorrow to include today.

### Unknown providers and models

Usage of a provider or model that Tokemetry does not know is accepted, stored and
counted in tokens. Its cost is marked as **unpriced** instead of being taken for
free. The Pricing page lists what has no price yet.

A server with `TOKEMETRY_REGISTRY_UNKNOWN_PROVIDER_POLICY=reject` refuses unknown
providers instead.

## Subscription or pay per use

Usage is either **money spent** or, with a flat subscription, shown as the
**value** of that subscription: what the same tokens would cost at API prices.
The two are never added up.

The page **Subscriptions** keeps the plans you pay, with their price and their
first and last day, for any provider and also several at once. What the
collectors of your computers report for a provider on those days is covered by
its subscription. After a change of plan there are two entries, so each month
counts with the price it had.

Most of this happens by itself:

- The collector names the plan it finds in the sign-in of Claude Code or Codex
  and a fingerprint of the account. The server enters it with the public price, and
  starts a new entry on the day a computer first names another plan than before. It
  cannot know changes from the past: correct the first day, or add the earlier plan.
- An entry covers all your computers, also those whose sign-in the collector
  cannot read, such as a Mac. You can limit it to some.
- After a change of an entry the earlier usage is booked again in the background,
  except on days whose single events retention has already deleted.

From the first day of your earliest entry on, the entries of a provider decide: on
days without one, usage counts as money spent. Before that day, a computer that
reports the limits of a plan counts as covered.

Your own changes win: an entry you edited, ended or removed stays that way, and only
a real change of plan ends the entry that was current. An entry with a plan name of
your own is left alone more often: after such a change, look at the page and end it
there if it is still open. Enter what you really pay, for example with tax.
Some plans have no price of their own in the list, because they are sold at
several; until you enter one they are left out of the sums.

Two exceptions:

- For a computer that must be booked otherwise, name it in
  `TOKEMETRY_BILLING_MODE_OVERRIDES`:

  ```
  TOKEMETRY_BILLING_MODE_OVERRIDES=build-server=api_billed
  ```
- For a gateway or another source, set the billing mode on the page **Sources** to
  `subscription`. This wins over the setting for the computer. It counts for usage
  from then on; for older usage, use **Pricing > Reprice a range** afterwards.

## Add your own source to the collector

Use this when a tool writes its usage to a local file and you want what the
collector gives you: it reads only what is new, and keeps a queue while the
server is away.

A source is a Python class with three methods, the `UsageSource` interface in
[`interfaces.py`](../packages/core/src/tokemetry_core/interfaces.py):

- `discover()` lists the files.
- `parse(file, offset)` reads one file from a byte position and returns the
  records and the new position.
- `bootstrap()` returns old daily totals, or an empty list.

This example reads a file with one JSON object per line, such as
`{"id": "a1", "time": "2026-01-31T12:00:00Z", "model": "gpt-5-mini", "input": 1200, "output": 300}`.
Save it as `my_collector.py`:

```python
"""The Tokemetry collector with one more source."""

import json
import sys
from pathlib import Path

from tokemetry_collector.cli import main
from tokemetry_collector.sources import register_usage_builder
from tokemetry_core.interfaces import UsageSource
from tokemetry_core.models import DailyAggregate, ParseResult, SourceFile, UsageEvent


class MyToolSource(UsageSource):
    provider = "openai"

    def __init__(self, path: Path) -> None:
        self._path = path

    def discover(self) -> list[SourceFile]:
        if not self._path.is_file():
            return []
        return [SourceFile(path=self._path, size=self._path.stat().st_size)]

    def parse(self, file: SourceFile, offset: int) -> ParseResult:
        events = []
        malformed = 0
        with file.path.open("rb") as handle:
            handle.seek(offset)
            for line in handle:
                if not line.endswith(b"\n"):
                    break  # still being written: read it next time
                offset += len(line)
                try:
                    record = json.loads(line)
                    events.append(
                        UsageEvent(
                            event_id=record["id"],
                            provider=self.provider,
                            native_model=record["model"],
                            ts=record["time"],
                            input_tokens=record["input"],
                            output_tokens=record["output"],
                        )
                    )
                except (ValueError, KeyError, TypeError):
                    malformed += 1
        return ParseResult(events=tuple(events), new_offset=offset, malformed_lines=malformed)

    def bootstrap(self) -> list[DailyAggregate]:
        return []


register_usage_builder(
    "my_tool",
    lambda config, options: MyToolSource(Path(options.model_extra["path"]).expanduser()),
)

if __name__ == "__main__":
    sys.exit(main())
```

Turn it on in `~/.config/tokemetry/collector.toml`:

```toml
[sources.my_tool]
enabled = true
path = "~/my-tool/usage.jsonl"
```

Install the collector with `--no-service` (Windows: `-NoService`) and run your
file with its Python. `--dry-run` shows how much it finds and uploads nothing:

```bash
~/.local/share/tokemetry/collector/bin/python my_collector.py \
  --config ~/.config/tokemetry/collector.toml --dry-run
```

On Windows the Python is
`%LOCALAPPDATA%\tokemetry\collector\Scripts\python.exe`. Your file takes the same
options as the collector and also runs the other sources in the config. So start
it **instead of** the standard collector, not next to it.

In the dashboard, usage from your source is listed under the source name
`collector`, the name the server gives to all usage from a collector. Provider,
model and computer are shown as your source reports them.
