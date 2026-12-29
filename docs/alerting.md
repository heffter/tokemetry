# Alerting

The server evaluates alert rules on a timer (`TOKEMETRY_ALERTS_INTERVAL_SECONDS`,
default 60) and on demand via the API. Each firing is recorded in
`alert_events` and dispatched to the rule's channels.

## Rule kinds

| Kind | Fires when | Threshold |
|---|---|---|
| `limit_pct` | the use of a limit window reaches the threshold | percent (default 80); `window_kind` selects the window, `*` means every window of every provider |
| `predicted_exhaustion` | a limit window of any provider will run out before it resets, at the current pace | — |
| `burn_rate` | token burn rate exceeds the threshold | tokens/min (default 5000) |
| `collector_stale` | a machine has not reported within the threshold: no events and no heartbeat (limit snapshot) from any of its unrevoked sources; machines whose sources are all revoked are retired and skipped | minutes (default 30) |
| `stale_source` | a reporting source has not ingested within the threshold | minutes (default: the source type's staleness threshold, e.g. 30 for collectors, 10 for gateways; critical at 4x) |
| `unpriced_events` | active costs in the last day are unpriced or partially priced | event count (warn default 1, crit 100) |
| `unknown_model` | events in the last day used a model the registry does not know | event count (warn default 1, crit 25) |
| `failure_rate` | the failed-attempt share in the window crosses the threshold | percent (warn default 10, crit 25) |
| `latency_p95` | the p95 of `latency_ms` in the window crosses the threshold | milliseconds (warn default 10000, crit 30000) |
| `fallback_rate` | the share of logical requests that fell back crosses the threshold | percent (warn default 10, crit 25) |
| `schema_drift` | a source reports an unsupported schema version, or accumulates validation rejections | rejection count (warn default 5, crit 20); a version mismatch is always critical |

## Rules on a new server

A new server starts with three rules, which send to ntfy once you set it up:

- **Any limit**: every limit window the server has readings of, whichever provider
  reports it. Warning at 80%, critical at 95%.
- **Predicted exhaustion**: a limit that will run out before it resets.
- **Collector offline**: a computer has not reported for 30 minutes.

There is nothing to set up per provider. A server that already has rules keeps
them as they are; to get the same there, add a "Limit %" rule for "Every limit of
every provider" and delete the rules for single windows.

How the two limit rules work:

- Each window is announced once per cooldown, also when several computers report
  it, and has its own recovery notice.
- Windows shorter than an hour (requests or tokens per minute) are left out, and
  so is a reading whose window has already reset.
- A window with an enabled `limit_pct` rule of its own is left to that rule. So
  you can give one limit other thresholds without being told twice.
- "Predicted exhaustion" warns before a limit reaches its warning threshold. Above
  that, the limit rule sends one message that also says when the limit runs out,
  and the forecast rule stays silent for that window. If the two rules use other
  channels or quiet hours, each sends its own.
- A forecast needs at least 4 readings over 15 minutes. `window_kind` and the
  provider filter narrow `predicted_exhaustion` down; without them it watches all.

Severity is derived (for example `limit_pct` is `warning`, or `critical` at
95%+). Rules are stored in `alert_rules`; their logic is selected by `kind`.

`unpriced_events` and `unknown_model` are the accounting-gap alerts and are
distinct: a **known** model that merely lacks a rate card is *unpriced* (its
computed cost is `unpriced`/`partial`), while a model the registry does not
recognize (lifecycle `unknown`, or never registered) is *unknown*. Both honor
dimension filters, name the top offending `(provider, model)` pairs in their
content-free context, and report the open data-quality record count for the gap
they summarize.

`failure_rate`, `latency_p95`, and `fallback_rate` are the sliding-window
reliability kinds. They read final attempt events (`fallback_rate` reads
logical requests, so a multi-attempt fallback counts once) over the last
`config.window_minutes` (default 60) and stay silent below
`config.min_samples` (default 20) so a tiny window cannot fire on noise. Their
context records the measured value, the sample size, and the scope.
`failure_rate` and `latency_p95` honor all dimension filters; `fallback_rate`
honors provider and model only (a logical request carries no
source/project/environment).

`stale_source` and `schema_drift` fire **one alert per source**, each tracked
independently: a source re-fires only after its own cooldown and sends its own
recovery notice when it recovers, so several affected sources never suppress one
another. Revoked sources never fire. The rule's `source` dimension filter (a
list of source names under `config.filters.source`) scopes which sources each
watches.

- `stale_source` staleness measures the time since a source's last successful
  ingest (or its first sighting, if it has never ingested successfully).
- `schema_drift` reads a source's last reported `schema_version` and its rolling
  validation-rejection count (source health, Task 63.2): a version outside the
  server-supported set is critical drift, and a rejection count over the
  threshold warns. It recovers when the source is back on a supported version
  with no recent rejections.

## Dimension filters

Every rule may scope its evaluation with `config.filters`, a set of allow-lists
by dimension (`provider`, `model`, `source`, `project`, `environment`). An
absent or empty list leaves that dimension unscoped, so a rule with no filters
behaves exactly as before. A rule's alert context records only the dimension
*names* it scoped on (`scoped_dimensions`), never the values, so it stays
content-free.

Not every kind can honor every dimension: ledger-scanning kinds (`burn_rate`,
`unpriced_events`, `unknown_model`, `failure_rate`, `latency_p95`) honor all
five; `fallback_rate` honors `provider` and `model` only; `limit_pct` and
`predicted_exhaustion` honor `provider` only; `stale_source` and `schema_drift` honor `source` only;
`collector_stale` is global.

The sliding-window reliability kinds also take `config.window_minutes` (default
60) and `config.min_samples` (default 20).

## Example rules (three-provider deployment)

For a deployment reporting Anthropic, OpenAI, and Z.ai usage:

```json
{
  "name": "OpenAI failure rate",
  "kind": "failure_rate",
  "warn_threshold": 10, "crit_threshold": 25,
  "channels": ["ntfy"],
  "config": { "filters": { "provider": ["openai"] }, "window_minutes": 30 }
}
```

```json
{
  "name": "Z.ai gateway stale",
  "kind": "stale_source",
  "channels": ["telegram"],
  "config": { "filters": { "source": ["zai-proxy"] } }
}
```

```json
{
  "name": "Any unknown model",
  "kind": "unknown_model",
  "warn_threshold": 1,
  "channels": ["smtp"],
  "config": {}
}
```

## Suppression

- **Cooldown** (`cooldown_seconds`): a rule will not fire again until the
  cooldown since its last event has elapsed.
- **Quiet hours** (`quiet_hours = {"start_hour": 22, "end_hour": 7}`, in the time zone
  of `TOKEMETRY_TIMEZONE`, by default UTC):
  the rule is skipped while the current hour is inside the window (wrapping
  past midnight is handled).

## Channels

A rule targets channels by name (`["ntfy", "telegram", "smtp"]`). Connection
secrets live in server settings, never in the rule row:

- **ntfy** — `TOKEMETRY_NTFY_URL` (default `https://ntfy.sh`),
  `TOKEMETRY_NTFY_TOPIC`.
- **Telegram** — `TOKEMETRY_TELEGRAM_BOT_TOKEN`,
  `TOKEMETRY_TELEGRAM_CHAT_ID`.
- **SMTP** — `TOKEMETRY_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_FROM`,
  `_TO`, `_USE_TLS`.

A channel only delivers when its required settings are present; a rule that
fires with no deliverable channel is still recorded (`delivered = false`).

## API

- `GET/POST /api/v1/alerts`, `PUT/DELETE /api/v1/alerts/{id}` — manage rules.
- `GET /api/v1/alerts/events` — recent history.
- `POST /api/v1/alerts/evaluate` — run the engine now and return what fired.

The dashboard's Alerts view wraps these: create common rules, delete, view
history, and trigger an evaluation.
