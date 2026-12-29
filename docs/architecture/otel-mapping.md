# OpenTelemetry GenAI mapping

The normative mapping from OpenTelemetry generative-AI span attributes to v2
attempt-event fields, used by the feature-flagged OTLP bridge (Epic TOK-11,
decision D-013).

## Pinned version

- **Semantic conventions:** `1.41.0` (constant `SEMCONV_VERSION` in
  `otel/semconv.py`). Verify against the opentelemetry.io semconv release notes
  when bumping. The GenAI conventions were still marked *development* upstream at
  this pin, so the bridge treats unknown attributes leniently.
- The names of `1.30.0` keep working. The GenAI conventions have since moved to
  their [own repository](https://github.com/open-telemetry/semantic-conventions-genai);
  the names that its `v0.1.0` changed are accepted as well.
- The pinned version is stamped on every mapped event as
  `extra.otel.semconv_version` (FR-OTEL-006), so a stored event always records
  which convention produced it.

## Attribute mapping

| Semconv attribute | v2 field | Notes |
|---|---|---|
| `gen_ai.provider.name` | `provider` | See [provider names](#provider-names) |
| `gen_ai.system` | `provider` | The name before `1.37.0`; used when the new one is absent |
| `gen_ai.request.model` | `requested_model` | |
| `gen_ai.response.model` | `native_model` | Falls back to the request model if absent |
| `gen_ai.response.id` | `provider_response_id` | |
| `gen_ai.operation.name` | (context) | e.g. `chat`, `text_completion`; recorded in `extra.otel` |
| `gen_ai.usage.input_tokens` | `input_tokens` | |
| `gen_ai.usage.output_tokens` | `output_tokens` | |
| `gen_ai.usage.cache_read.input_tokens` | `cache_read_tokens` | Taken out of `input_tokens`, see below |
| `gen_ai.usage.cache_creation.input_tokens`, `gen_ai.usage.cache_write.input_tokens` | `cache_write_short_tokens` | Taken out of `input_tokens` |
| `gen_ai.usage.reasoning.output_tokens` | `reasoning_tokens` | Taken out of `output_tokens` |
| `gen_ai.usage.cache_read_tokens` | `cache_read_tokens` | Not in the conventions; `input_tokens` stays as sent |
| `gen_ai.usage.reasoning_tokens` | `reasoning_tokens` | Not in the conventions; `output_tokens` stays as sent |
| `error.type` + span status | `outcome`, `success` | Status `2` (`STATUS_CODE_ERROR`) or a present `error.type` -> `success=false`, `outcome=error` |
| span start time | `ts_started` | |
| span end time | `ts_completed` | |
| (span end - start) | `latency_ms` | Derived server-side latency |
| trace/span ids | `trace_id`, `span_id`, `parent_span_id` | W3C trace-context (Task 71.1) |

Any span attribute not in the table is retained under `extra.otel.<key>`, within
the standard metadata size/depth bounds, so nothing useful is lost while the
schema stays stable (FR-OTEL-002). The exception are keys that look like content
to the privacy check, such as `http.response.status_code`. In the namespaces that
instrumentations fill by themselves (`gen_ai.`, `http.`, `url.`, `code.`, `rpc.`,
`openai.`, `aws.`, `azure.`) they are left out; a span with any other such key
is refused, and counted in `partialSuccess.rejectedSpans`.

**Cached and reasoning tokens.** The conventions count them in the total as well.
The ledger prices every counter separately, so a token may be in only one, and
the total is reduced by them. When they are more than the total, the sender did
not include them, and the total stays.

## Provider names

A name that is not listed is used as it is, in lower case. What the span said is
kept in `extra.otel.system`.

| In the span | Provider |
|---|---|
| `gcp.gemini`, `gcp.gen_ai`, `gemini` | `google` |
| `gcp.vertex_ai`, `vertex_ai` | `vertex` |
| `azure.ai.openai`, `azure.ai.inference`, `az.ai.openai`, `az.ai.inference` | `azure` |
| `aws.bedrock` | `bedrock` |
| `x_ai` | `xai` |
| `mistral_ai` | `mistral` |
| `together_ai` | `together` |

## Ignored spans

A span is ignored when it names no provider, or when `gen_ai.operation.name` says
that it is no model call: `invoke_agent`, `invoke_runner`, `invoke_workflow`,
`create_agent`, `plan`, `execute_tool`, `retrieval`, `fetch_response`,
`create_memory`, `update_memory`, `upsert_memory`, `delete_memory`,
`search_memory`, `create_memory_store`, `delete_memory_store`. An agent span
repeats the tokens of the model calls below it; taking both would count them
twice. An agent that reports no spans for its model calls is therefore not
counted.

## Content attributes (stripped)

Never mapped and never stored (FR-OTEL-007), stripped before any event is built:

- `gen_ai.prompt`, `gen_ai.completion`
- `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`
- `gen_ai.tool.definitions`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`
- `gen_ai.retrieval.query.text`, `gen_ai.retrieval.documents`,
  `gen_ai.memory.query.text`, `gen_ai.memory.records`,
  `gen_ai.evaluation.explanation`
- the same with `_ref` at the end, which point to stored content
- any attribute prefixed `gen_ai.prompt.` or `gen_ai.completion.`, and GenAI
  event bodies (prompt/completion log records)

## v2 concepts a span does not carry

Spans model one call, so span-derived events default:

- `event_kind = attempt`, `finality = final`, `sequence = 1` (one final attempt
  per span; no revision chain).
- `billing_mode` defaults to `api_billed` (the cost split, D-007, is applied
  downstream from the resolved source, not from the span).
- `provenance = imported`, `source.type = sdk` (the OTLP bridge is an SDK-class
  source), consistent for every span-derived event.
- `logical_request_id` is unset unless the instrumentation provides one; trace
  grouping (Task 71.1) links related spans instead.

## Testing

Each row of the attribute-mapping table becomes a one-to-one converter test case
in Task 71.4; the content-attribute list drives the stripping tests. A doc/code
consistency test asserts `SEMCONV_VERSION` and the mapping constants stay in sync
with this document.
