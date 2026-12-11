"""Cross-source merge of reports sharing one ``(provider, event_id)`` (OQ-001).

Two independent sources can report the same upstream request under the same
``event_id`` -- for example an LLM gateway (aiProviderProxy, v2 ingest) and the
Claude Code transcript collector (v1 ingest) both use the Anthropic request id.
The ledger keeps exactly one row for that id; this module decides what the row
holds when a second source's report meets it. The policy (OQ-001, agreed with
the aiProviderProxy side in its ``docs/architecture/tokemetry-dedup.md``):

1. **One primary report** supplies every token counter and usage/outcome
   column -- never summed, never mixed. :func:`incoming_is_primary` picks it:
   a ``final`` beats a ``snapshot``, then the larger ``output_tokens`` wins
   (the keep-max rule). Sequences are per-source, so they are not compared
   across sources. On a tie the collector-type report is preferred, so the
   choice does not depend on arrival order and the transcript keeps the row's
   session grouping and transitional cost; otherwise the incumbent stays.
2. **Coalesce** dimension columns: a dimension null on the primary is filled
   from the other report.
3. **Genuine conflicts** (both non-null, different) go to the source that
   observes the fact directly: gateway-type sources for upstream/routing
   dimensions (:data:`UPSTREAM_COLUMNS`), collector-type sources for
   user-facing dimensions (:data:`USER_FACING_COLUMNS`). When neither or both
   sides carry the preferred source type, the primary's value stays.
4. The revision engine records every contributing source on the row
   (``usage_events_v2.source_ids``) so provenance stays auditable.

Everything here is pure (no I/O) so the policy is unit tested directly; the
revision engine (:mod:`tokemetry_server.services.revisions`) applies it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

#: The source type authoritative for upstream/routing facts.
GATEWAY_TYPE = "gateway"
#: The source type authoritative for user-facing facts.
COLLECTOR_TYPE = "collector"

#: Dimensions the gateway observes directly: what was routed where, and how the
#: upstream call behaved. Conflicts prefer a gateway-type source.
UPSTREAM_COLUMNS: frozenset[str] = frozenset(
    {
        "routed_model",
        "native_model",
        "service_tier",
        "logical_request_id",
        "attempt_id",
        "provider_request_id",
        "provider_response_id",
        "routing",
        "latency_ms",
        "time_to_first_token_ms",
        "ts_first_token",
        "streaming",
        "http_status",
        "stop_reason",
    }
)

#: Dimensions the user-side transcript observes directly: who asked, from where,
#: for what. Conflicts prefer a collector-type source.
USER_FACING_COLUMNS: frozenset[str] = frozenset(
    {"project", "session_id", "requested_model", "agent_id", "machine"}
)

#: Dimensions with no authoritative side: coalesced, and the primary's value
#: stays on a conflict.
NEUTRAL_COLUMNS: frozenset[str] = frozenset(
    {"ts_completed", "environment", "trace_id", "span_id", "parent_span_id"}
)

#: JSON map columns merged key by key (the primary's value wins per key), so a
#: transcript's ``extra['_v1']`` and a gateway's ``extra['gateway']`` coexist.
MAP_COLUMNS: frozenset[str] = frozenset({"dimensions", "extra"})

_PREFERRED_TYPE: dict[str, str] = {
    **dict.fromkeys(UPSTREAM_COLUMNS, GATEWAY_TYPE),
    **dict.fromkeys(USER_FACING_COLUMNS, COLLECTOR_TYPE),
}

_FINALITY_RANK = {"final": 1}


@dataclass(frozen=True)
class Report:
    """One side of a merge: a ledger-shaped row and who reported it.

    ``source_types`` holds the types of every source that contributed to
    ``row`` (several for an already-merged ledger row) and drives conflict
    precedence. ``primary_type`` is the type of the source whose token numbers
    the row carries and breaks primary-selection ties.
    """

    row: Mapping[str, Any]
    source_types: frozenset[str]
    primary_type: str | None


def contributing_sources(source_ids: list[int] | None, source_id: int | None) -> list[int]:
    """The ids of every source that reported a ledger row, in contribution order.

    ``source_ids`` is NULL on rows written before migration 0028; such a row was
    reported by its ``source_id`` alone (or by no registered source at all).
    """
    if source_ids:
        return [int(value) for value in source_ids]
    return [source_id] if source_id is not None else []


def incoming_is_primary(incoming: Report, existing: Report) -> bool:
    """Whether ``incoming`` should replace ``existing`` as the primary report."""
    incoming_key = _primary_key(incoming)
    existing_key = _primary_key(existing)
    if incoming_key != existing_key:
        return incoming_key > existing_key
    incoming_collector = incoming.primary_type == COLLECTOR_TYPE
    existing_collector = existing.primary_type == COLLECTOR_TYPE
    # Tie: prefer the transcript's report; between equals keep the incumbent.
    return incoming_collector and not existing_collector


def _primary_key(report: Report) -> tuple[int, int]:
    """Keep-max ordering: finality first, then output tokens."""
    return (
        _FINALITY_RANK.get(str(report.row.get("finality")), 0),
        int(report.row.get("output_tokens") or 0),
    )


def merge_rows(primary: Report, other: Report) -> dict[str, Any]:
    """Merge ``other`` into ``primary`` under the OQ-001 policy.

    Columns that are not dimensions (token counters, finality, sequence,
    success/outcome, cost, provenance, ``source_id``, ...) are copied from the
    primary unchanged. The result is idempotent: merging a contributor's same
    report into the merged row again yields the same row.
    """
    merged = dict(primary.row)
    for column, preferred in _dimension_columns(primary.row):
        merged[column] = _merge_value(
            primary.row.get(column),
            other.row.get(column),
            preferred,
            primary.source_types,
            other.source_types,
        )
    for column in MAP_COLUMNS:
        if column in primary.row or column in other.row:
            merged[column] = {
                **dict(other.row.get(column) or {}),
                **dict(primary.row.get(column) or {}),
            }
    return merged


def _dimension_columns(row: Mapping[str, Any]) -> list[tuple[str, str | None]]:
    """The coalescable columns present in ``row`` with their preferred type."""
    names = UPSTREAM_COLUMNS | USER_FACING_COLUMNS | NEUTRAL_COLUMNS
    return [(name, _PREFERRED_TYPE.get(name)) for name in sorted(names) if name in row]


def _merge_value(
    primary_value: Any,
    other_value: Any,
    preferred: str | None,
    primary_types: frozenset[str],
    other_types: frozenset[str],
) -> Any:
    """Coalesce one dimension; on a genuine conflict apply source authority."""
    if primary_value is None:
        return other_value
    if other_value is None or _same(primary_value, other_value):
        return primary_value
    if preferred is not None and preferred in other_types and preferred not in primary_types:
        return other_value
    return primary_value


def _same(left: Any, right: Any) -> bool:
    """Equality that treats a naive datetime as UTC (SQLite reads back naive)."""
    if isinstance(left, datetime) and isinstance(right, datetime):
        return _as_utc(left) == _as_utc(right)
    return bool(left == right)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
