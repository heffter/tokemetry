# Event model v2: ledger, revisions, and logical requests

This is the map of the provider-neutral usage-event storage introduced by Epic
TOK-3. The wire model, privacy rules, ingest pipeline, and the v1 compatibility
view are detailed in [usage-event-v2.md](usage-event-v2.md) and
[database.md](database.md); this document ties the three storage tables together.

## The ledger: `usage_events_v2`

`usage_events_v2` holds the **active** (current) state of every event, keyed by
`(provider, event_id)`. Each row is one attempt of one request, flattened from
the v2 wire model: finality/sequence, separate requested/routed/native models,
six token counters plus reasoning, success/outcome, latency metrics, provenance,
a `source_id` (Task 63), the `routing`/`dimensions`/`extra`/`tool_histogram`
JSON, trace ids, and a transitional `cost_usd` column (removed when the cost
engine lands in Task 64). Only `event_kind = "attempt"` rows carry billable
usage (FR-EVENT-004); `logical_request`, `import`, and `adjustment` rows are
metadata.

The physical v1 `usage_events` table is now a read-only view over this ledger's
attempt rows, so v1 clients and Grafana see the exact v1 column shape while the
data lives in v2 (D-001). New `usage_events_v2` rows come only through the
revision engine.

## Revisions: `usage_event_revisions`

Because streamed responses arrive as snapshots and finality is settled later,
each `(provider, event_id)` can be revised. The **revision engine**
(`services/revisions.py`) resolves every incoming event against the active row:

- A brand-new id is **accepted**.
- A higher-sequence snapshot, or a final over a snapshot, **supersedes** the
  prior state (archived with reason `superseded`) -- outcome `updated`.
- A byte-identical replay, or a stale/out-of-order event, is a `duplicate` no-op.
- A same-sequence differing payload, or a final over a final without an
  authorized correction, is **rejected** and recorded as a `sequence_conflict`
  data-quality event.
- An authorized `correction` archives the prior final (reason `correction`, with
  actor and reason text) and writes the new one -- outcome `corrected`.

Every superseded or corrected state is written to `usage_event_revisions`
(sequence, finality, a `payload` snapshot, reason, actor, timestamp), giving each
event id a full, auditable history (FR-IDEMP-006). The `ConflictMode.KEEP_MAX`
mode reproduces the legacy v1 keep-maximum-output behavior exactly
(FR-IDEMP-012), so v1 ingest maps into the same ledger without changing v1 wire
behavior.

## Cross-source merge (OQ-001)

The revision state machine governs **one source's** report stream. Two
independent sources can also report the **same** upstream request under the same
`(provider, event_id)`: an LLM gateway such as aiProviderProxy (v2 ingest) and the
Claude Code transcript collector (v1 ingest) both use the Anthropic request id.
The ledger keeps exactly one row for that id -- usage is never double counted --
and the revision engine merges the reports into it (`services/source_merge.py`)
by the policy agreed with the aiProviderProxy side (its
`docs/architecture/tokemetry-dedup.md`):

1. **One primary report** supplies every token counter and the usage/outcome
   columns (finality, sequence, success/outcome, tool counts, `cost_usd`,
   `observed_cost`, provenance, billable units, `source_id`). Numbers are never
   summed or mixed across reports. The primary is chosen by keep-max: a `final`
   beats a `snapshot`, then the larger `output_tokens` wins. Sequences are
   per-source and are not compared across sources. On a tie the
   **collector-type** report is primary whichever arrives first, so the row keeps
   the transcript's session grouping and transitional cost; between two sources
   of the same type the incumbent stays.
2. **Dimensions are coalesced**: a dimension null on the primary is filled from
   the other report, whichever source arrived first.
3. **Genuine conflicts** (both non-null and different) go to the source that
   observes the fact directly:
   - gateway-type sources win the upstream/routing dimensions: `routed_model`,
     `native_model`, `service_tier`, `logical_request_id`, `attempt_id`,
     `provider_request_id`, `provider_response_id`, `routing`, `latency_ms`,
     `time_to_first_token_ms`, `ts_first_token`, `streaming`, `http_status`,
     `stop_reason`;
   - collector-type sources win the user-facing dimensions: `project`,
     `session_id`, `requested_model`, `agent_id`, `machine`;
   - for the neutral dimensions (`ts_completed`, `environment`, trace ids), and
     whenever neither or both sides carry the preferred source type, the
     primary's value stays. The `dimensions` and `extra` maps are merged key by
     key (the primary's value wins per key), so a transcript's `extra._v1` and a
     gateway's `extra.gateway` coexist.
4. **Provenance**: `usage_events_v2.source_ids` lists every contributing source
   (migration `0028`); `source_id` stays the primary's source.
   `GET /api/v2/attempts` and the request drilldown expose the names as
   `sources`. A row written before `0028` has `source_ids` NULL, meaning
   `source_id` alone.

The merge is order-independent and idempotent: replaying either source's report
against the merged row is a `duplicate`, not a final-over-final conflict. The
row's primary source still runs the state machine against the primary state, so
a genuinely different final from it is still a `sequence_conflict` and an
authorized correction still applies. A report from a non-primary source that
changes the row counts as `updated`; when it becomes the new primary, the prior
row is archived to `usage_event_revisions` with reason `merge`. Because the merge
can keep the gateway's `logical_request_id` on a row, ingest (v1 and v2)
recomputes every logical request a write moved a row into or out of, and a
logical request left with no rows is removed.

Limits: the ledger stores the merged row, not each source's separate report. A
later report from a source that already contributed but does not become primary
only fills gaps -- a conflicting new value from it loses to the row's current
value -- and a value a source later drops is kept from its earlier report.

## Logical requests: `logical_requests`

A logical request groups the attempts of one upstream request -- retries and
provider fallbacks -- so the dashboard shows the whole cascade without
double-counting usage (D-003). `logical_requests` is keyed by
`(provider, logical_request_id)` and holds no usage of its own; it is
**recomputed** from the ledger (`services/logical_requests.py`) whenever an
attempt for it is ingested:

- `attempt_count` -- the number of attempt rows.
- `fallback_count` -- attempts whose `routing.fallback_from` is set.
- `winning_attempt_id` -- the successful final attempt (last completed on ties).
- `ts_first`/`ts_last`, requested model, and routing policy/reason.

Recomputing (rather than incrementing) keeps the summary correct under
out-of-order arrival, snapshot/final supersedes, replays, and corrections. A
`logical_request` summary event updates metadata only and never adds billable
usage (FR-EVENT-004, FR-TRACE-007).

## How the tables relate

```
                 ingest (v1 keep-max  or  v2 revision engine)
                                  |
                                  v
   usage_event_revisions  <--  usage_events_v2  -->  logical_requests
   (archived prior states)     (active attempt         (recomputed grouping,
                                & summary rows)          winning attempt)
                                  |
                                  v
                   usage_events  (read-only v1 view: attempts only)
```
