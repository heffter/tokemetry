# OpenTelemetry interoperability

If your app already sends OpenTelemetry traces of its AI calls, Tokemetry can
receive them, for any provider. A complete example to copy is in
[Connect your tools](../sources.md#3-opentelemetry). This page has the details.

tokemetry speaks OpenTelemetry two ways: every v2 attempt can carry
W3C **trace-context** ids so it lines up with your traces, and an optional
**OTLP receiver** turns instrumented GenAI spans into v2 attempt events. Both
are metadata-only -- prompt/response content is never stored.

## Trace-context on every event

`trace_id`, `span_id`, and `parent_span_id` are first-class fields on
`usage_events_v2`. Send them on any v2 event and:

- attempts sharing a `trace_id` form a **trace group** -- filter with
  `GET /api/v2/attempts?trace_id=<id>&from=2026-12-01&to=2026-12-31`;
- `parent_span_id` links a subagent attempt to its parent attempt's `span_id`,
  reconstructing agent hierarchies.

Ids are validated as W3C trace-context leniently: a non-conforming id is stored
as-is and raises a `trace_context_malformed` data-quality note, so nothing is
dropped.

## OTLP receiver (opt-in)

Off by default. Enable it with:

```
TOKEMETRY_OTEL_RECEIVER_ENABLED=true
```

Point an OTLP/HTTP (JSON) trace exporter at:

```
POST /api/v2/otel/v1/traces
Authorization: Bearer <token with the ingest:events scope>
Content-Type: application/json
```

The receiver decodes the OTLP `ExportTraceServiceRequest`, converts each GenAI
span to a v2 attempt event, and ingests it through the normal pipeline (privacy
validation, source resolution, idempotency). Spans that name no AI provider are
ignored. The response is the OTLP success shape.

### What your exporter must send

- **JSON, not protobuf.** Many exporters use protobuf by default. If yours cannot
  send JSON, put an OpenTelemetry Collector in between that can. Compression with
  gzip is fine. A request may have 4 MB, and 5 MB once it is unpacked
  (`TOKEMETRY_MAX_REQUEST_BYTES`, `TOKEMETRY_INGEST_MAX_BYTES`).
- **The provider**, as `gen_ai.provider.name` or under its older name
  `gen_ai.system`. The names of the conventions become the names Tokemetry has
  prices for: `gcp.gemini` is stored as `google`, `x_ai` as `xai`,
  `aws.bedrock` as `bedrock`. Google Vertex AI (`vertex`) and Azure (`azure`) are
  providers of their own, because they bill you themselves. Any other name
  is stored as it is.
- **A span for each model call.** Spans of agents, workflows and tools
  (`gen_ai.operation.name` is `invoke_agent`, `execute_tool` and so on) are
  ignored, because an agent span repeats the tokens of the calls below it. If your
  framework only reports the agent, its usage is not counted.

A call counts as failed when the status of the span is an error or when it has an
`error.type`.

The conventions count cached tokens as part of `gen_ai.usage.input_tokens`, and
reasoning tokens as part of `gen_ai.usage.output_tokens`. Tokemetry separates
them, so that each token is priced once.

A span carries no computer name, so the
[subscription setting](../sources.md#subscription-or-pay-per-use) for a computer
does not reach it. Set the billing of the source `otel` on the Sources page
instead.

### What is mapped

The span-to-event mapping is pinned to a specific semantic-convention version
and documented in full in
[otel-mapping.md](../architecture/otel-mapping.md): the provider name to provider,
request/response model, token tiers, `error.type` and span status to
success/outcome, span times to `ts_started`/`ts_completed` with derived latency,
and trace-context ids. Every mapped event records the pinned version under
`extra.otel.semconv_version`, and unmapped attributes are retained under
`extra.otel` within the standard metadata bounds.

### Privacy

Content attributes (prompts, answers, system instructions, tool calls and their
results; the [full list](../architecture/otel-mapping.md#content-attributes-stripped))
are stripped unconditionally before an event is built. Any other
content-looking attribute that reaches `extra.otel` makes the server refuse
that span.

A span that is refused, for this reason or because its values make no sense, does
not cost the others in the same export: they are stored, and the answer names the
number of refused ones in `partialSuccess.rejectedSpans`.

## Not (yet) an OTel exporter

Exporting tokemetry data *to* an external OpenTelemetry backend is deliberately
deferred. The current scope is interoperability on the ingest
side: consuming GenAI spans and aligning on trace-context.
