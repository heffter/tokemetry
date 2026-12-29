<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/brand/tokemetry-logo-horizontal-dark.svg">
  <img src="assets/brand/tokemetry-logo-horizontal-light.svg" alt="tokemetry" width="420">
</picture>

### What does your AI usage really cost, and how close are you to your limits?

One dashboard for every provider, every tool and every computer.<br>
Open source, on your own machine. Your prompts are never stored or sent.

[![Version](https://img.shields.io/github/v/tag/heffter/tokemetry?label=version&color=0b7a75)](https://github.com/heffter/tokemetry/tags)
[![Image](https://github.com/heffter/tokemetry/actions/workflows/server-image.yml/badge.svg)](https://github.com/heffter/tokemetry/actions/workflows/server-image.yml)
[![Dependencies](https://github.com/heffter/tokemetry/actions/workflows/dependencies.yml/badge.svg)](https://github.com/heffter/tokemetry/actions/workflows/dependencies.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-0b7a75)](LICENSE)

[Quick start](#quick-start) ·
[Connect your tools](#connect-your-tools) ·
[Examples](#examples) ·
[Documentation](docs/README.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/now-dark.png">
  <img src="assets/screenshots/now-light.png" alt="The Now page: limit gauges for Anthropic, OpenAI and Z.ai, tiles for burn rate, today's tokens, subscription value and cache reads, and a bar chart of today's tokens by model" width="900">
</picture>

<sub>All pictures show invented demo data.</sub>

</div>

## Why

You use an assistant in the terminal, an SDK in a script and a second provider
for the hard questions, on a laptop and a desktop. Every provider shows you its
own part, at best. tokemetry puts the parts together and answers:

- **What did this project cost?** Across all models and computers.
- **Is my subscription worth it?** What the same tokens would cost at API prices.
- **Will I hit my limit before it resets?** While you can still do something about it.
- **What did I use in spring?** Also when the tools have deleted their local logs.

The numbers live in one place that belongs to you.

## Quick start

You need [Docker](https://docs.docker.com/get-docker/) on Linux, macOS or
Windows, on Intel/AMD or 64-bit ARM.

**1. Start the server.** On Linux and macOS:

```bash
export ADMIN_TOKEN="tkm_$(openssl rand -hex 32)"
docker run -d --name tokemetry -p 127.0.0.1:8787:8787 -v tokemetry:/data \
  -e TOKEMETRY_API_BOOTSTRAP_TOKEN="$ADMIN_TOKEN" \
  ghcr.io/heffter/tokemetry-server:0.2.0
echo "Your administrator token: $ADMIN_TOKEN"
```

<details>
<summary>On Windows, in PowerShell</summary>

```powershell
$env:ADMIN_TOKEN = "tkm_" + [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
docker run -d --name tokemetry -p 127.0.0.1:8787:8787 -v tokemetry:/data `
  -e TOKEMETRY_API_BOOTSTRAP_TOKEN=$env:ADMIN_TOKEN `
  ghcr.io/heffter/tokemetry-server:0.2.0
"Your administrator token: $env:ADMIN_TOKEN"
```

</details>

**2. Sign in** at <http://localhost:8787> with that token.

That is the whole server: one container, one SQLite file, about 100 MB of memory.
It brings the prices of 16 providers, from OpenAI, Google and Anthropic to
Mistral, DeepSeek and Amazon Bedrock, and updates them every day by itself.

Next, [connect your tools](#connect-your-tools). Or look around first with
invented data; use a throwaway server for that, because the data cannot be taken
out again. In a clone of this repository, with Python 3.11 or newer:

```bash
python tools/demo/seed.py http://localhost:8787    # asks for the token
```

**To keep it running** and reach it from all your computers, use the
[Compose file](deploy/standalone/docker-compose.yml) with the
[server guide](docs/deployment/docker.md): a home server, a mini PC, a Raspberry
Pi, a NAS or a VPS will do. The guide covers backups, HTTPS and upgrades.

## Connect your tools

Usage can come from any provider. Pick the way that fits, or combine them.

| You use | Connect it with | What you get |
|---|---|---|
| **Claude Code** | The [collector](docs/deployment/collector.md), a small background service | Tokens, projects, sessions and sub-agents from its local transcripts |
| **A Claude, Codex or Z.ai plan** | The same collector ([switch on](docs/deployment/collector.md#settings) Codex and Z.ai) | Gauges that show how full the plan's limits are |
| **Tools and SDKs of any provider** | A gateway such as [aiProviderProxy](https://github.com/heffter/aiProviderProxy) | Every request, with latency, retries and fallbacks |
| **An app that speaks OpenTelemetry** | The [OTLP receiver](docs/integrations/opentelemetry.md) | Its GenAI spans as usage |
| **Your own code** | The [HTTP API](docs/api/ingest-v2.md), or the [TypeScript and Python clients](packages/clients/README.md) | Whatever you send |

Claude Code is the only tool whose local logs the collector can read today. A
source for another tool is [a small class](docs/sources.md); contributions are
welcome.

### Install the collector

Create a token of the kind **Collector** in the dashboard under **Settings > API
tokens**. Then run this as the user who uses the tool. On the computer of the
quick start `YOUR-SERVER` is `localhost`; other computers cannot reach that
server, so set it up with the [Compose file](deploy/standalone/docker-compose.yml)
for them.

```bash
# Linux and macOS
git clone https://github.com/heffter/tokemetry.git && cd tokemetry
deploy/collector/install.sh --server-url http://YOUR-SERVER:8787
```

```powershell
# Windows PowerShell; no administrator rights needed
git clone https://github.com/heffter/tokemetry.git; cd tokemetry
powershell -ExecutionPolicy Bypass -File deploy\collector\install.ps1 -ServerUrl http://YOUR-SERVER:8787
```

It asks for the token, checks the connection and installs a service. While the
server is out of reach it keeps the usage and sends it later. If the tool runs on
a flat subscription, the server notices and shows what the usage is worth instead
of counting it as money spent.

## What you can see

<table>
<tr>
<td width="50%"><a href="assets/screenshots/costs.png"><img src="assets/screenshots/costs.png" alt="Costs page: API spend and subscription value as two separate figures, a daily chart of both, and a table of costs for six providers"></a></td>
<td width="50%"><a href="assets/screenshots/limits.png"><img src="assets/screenshots/limits.png" alt="Limits page: how much of the Anthropic, OpenAI and Z.ai limits is used, and when each one resets"></a></td>
</tr>
<tr>
<td align="center"><b>Costs</b>, API spend and subscription value apart</td>
<td align="center"><b>Limits</b> of all your plans</td>
</tr>
<tr>
<td width="50%"><a href="assets/screenshots/breakdowns.png"><img src="assets/screenshots/breakdowns.png" alt="Breakdowns page: cache figures, and bar charts of 30 days of tokens by model and by computer"></a></td>
<td width="50%"><a href="assets/screenshots/requests.png"><img src="assets/screenshots/requests.png" alt="Requests page: response times, failure rate by provider, and a list of requests with tokens and cost; one is open and shows a failed call to one model followed by a successful one to another"></a></td>
</tr>
<tr>
<td align="center"><b>Breakdowns</b> by model, computer and project</td>
<td align="center"><b>Requests</b> with every attempt and fallback</td>
</tr>
</table>

- **Limits.** How full each window is, when it resets, and whether you will run
  out before that.
- **Costs that mean something.** Money spent on APIs and the value of a
  subscription are never mixed. Usage without a known price is marked as
  unpriced, not shown as free.
- **Every angle.** By day, provider, model, computer, project, session and
  request, down to sub-agents.
- **Prices that keep themselves current.** Checked every day against a public
  list. Past usage keeps the price of its day, and a price you enter yourself is
  never replaced.
- **Alerts** for limits, missing prices, failures, slow answers or a computer
  that stopped reporting, through ntfy, Telegram or e-mail.
- **Open data.** What the dashboard shows is available through a REST API, much
  of it as CSV, and with Postgres in Grafana.

## Examples

**Record a call from your own script**, whatever the provider:

```bash
curl http://localhost:8787/api/v2/ingest/events \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" -d '{
  "schema_version": 2,
  "events": [{
    "schema_version": 2,
    "event_id": "my-script-0001",
    "event_kind": "attempt",
    "finality": "final",
    "sequence": 0,
    "provider": "openai",
    "native_model": "gpt-5",
    "ts_started": "2026-12-29T10:00:00Z",
    "input_tokens": 1200,
    "output_tokens": 350,
    "success": true,
    "project": "my-script",
    "source": {"type": "sdk", "name": "my-script", "version": "1.0"}
  }]
}'
```

**Ask what each project used in December.** A new record shows up here after about
half a minute:

```bash
curl "http://localhost:8787/api/v1/usage?group_by=project&from=2026-12-01&to=2026-12-31" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Get a warning on your phone** before you reach a limit: open **Alerts**, enter
an [ntfy](https://ntfy.sh) topic, press **Save** and then **Test**.

More in [Connect your tools](docs/sources.md) and the
[query reference](docs/api/query-v2.md).

## How it works

```mermaid
flowchart LR
  subgraph yours["Your computers and apps"]
    A["Collector<br/>local transcripts, plan limits"]
    B["Gateway"]
    C["OpenTelemetry"]
    D["Your code"]
  end
  subgraph server["tokemetry, one container"]
    S["Receive<br/>check, count once"] --> P["Price<br/>API spend or plan value"]
    P --> DB[("SQLite<br/>or Postgres")]
  end
  A & B & C & D -->|token counts, no prompts| S
  DB --> U["Dashboard"]
  DB --> R["REST API, CSV, live stream"]
  DB --> N["Alerts"]
```

## Privacy and security

- **No prompts, no answers.** Stored are token counts, model, times, session id,
  project path, git branch, client version, computer name, limits and similar
  technical data ([full list](docs/architecture/stored-fields.md)). Extra fields
  whose names look like content are refused or dropped.
- **Provider sign-ins stay on your computer.** The collector uses them only to
  ask the provider for your limits; the server gets the result, not the sign-in.
- **No telemetry.** The server makes two kinds of connections: once a day it
  downloads the public price list, sending nothing about you, and it talks to the
  alert channels you set up. The first can be switched off.
- **Small rights.** Every client has its own token, by default one that can only
  upload. The container runs without root, and with the Compose file on a
  read-only file system.
- **Checked dependencies.** Known holes are looked up in the
  [OSV](https://osv.dev) database on every change and every week.

The server speaks plain HTTP. Do not open it to the internet without HTTPS in
front; the [server guide](docs/deployment/docker.md) shows how.

## Is it for you?

**Yes,** if you use AI on more than one computer or with more than one provider,
or want a history that lasts longer than the tools' own logs.

**Maybe not,** if you only want a quick look at one computer: a command-line tool
such as [ccusage](https://github.com/ccusage/ccusage) needs no server. And
tokemetry measures usage; it does not block or limit it.

This is version 0.2.0 of a young project. The collector has been tested on Linux
and Windows; on macOS only its installer script was tested, with stand-ins.
[Tell us](https://github.com/heffter/tokemetry/issues) how it goes.

## Documentation

| | |
|---|---|
| **Run it** | [Server with Docker](docs/deployment/docker.md) · [Postgres, or without Docker](docs/deployment/server.md) · [On a Synology NAS](docs/deployment/synology.md) |
| **Connect** | [All ways in](docs/sources.md) · [Collector](docs/deployment/collector.md) · [OpenTelemetry](docs/integrations/opentelemetry.md) · [Gateway contract](docs/integrations/ai-provider-proxy.md) |
| **Use** | [Alerts](docs/alerting.md) · [Query API](docs/api/query-v2.md) · [Tokens for other apps](docs/deployment/api-clients.md) · [Grafana](docs/deployment/grafana.md) |
| **Understand** | [Event model](docs/architecture/usage-event-v2.md) · [Pricing](docs/architecture/pricing-v2.md) · [Retention](docs/architecture/retention.md) · [Everything else](docs/README.md) |

## Contributing

Bug reports, ideas and pull requests are welcome. Good places to start: a
collector source for another tool, a missing price, or a sentence in the
documentation that did not help you.

```bash
uv sync                    # Python 3.12+, managed with uv
uv run pytest              # tests
uv run ruff check .        # lint
uv run mypy .              # strict types

cd apps/dashboard          # Vue 3, TypeScript, ECharts
npm ci --ignore-scripts
npm run dev
```

| Path | What it is |
|---|---|
| `apps/server` | The server: receives, prices, answers, alerts (FastAPI) |
| `apps/collector` | The background service on your computers |
| `apps/dashboard` | The web dashboard |
| `packages/core` | Shared models, providers and prices |
| `packages/clients` | TypeScript and Python clients |
| `deploy` | Image, Compose files, installers |

## License

[MIT](LICENSE)
