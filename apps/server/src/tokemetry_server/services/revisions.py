"""Event revision engine: finality, sequence, conflicts, corrections.

Implements the PRD Section 12.4 state machine for one ``(provider, event_id)``
against the active row in ``usage_events_v2``. Every incoming v2 event resolves
to exactly one outcome:

- ``accepted``  -- a brand-new event id was inserted.
- ``updated``   -- a newer state superseded the prior one (a higher-sequence
  snapshot, or a final over a snapshot); the prior state is archived to
  ``usage_event_revisions`` with reason ``superseded`` (FR-IDEMP-002/003/004).
- ``duplicate`` -- a no-op: a byte-identical replay (FR-IDEMP-007), or a stale
  or out-of-order event (a later snapshot after a final, FR-EVENT-008, or an
  older snapshot) that is correctly ignored.
- ``rejected``  -- a genuine conflict that is refused and surfaced as a
  ``sequence_conflict`` data-quality event: two states at the same sequence with
  differing payloads (FR-IDEMP-008), or a final over a final without the
  correction flag (FR-IDEMP-005).
- ``corrected`` -- an authorized final-over-final correction (D-002,
  FR-EVENT-026): the prior final is archived with reason ``correction``, actor,
  timestamp, and reason text (FR-IDEMP-006).

The state machine lives in the pure :func:`resolve`; :class:`RevisionEngine`
reads the active row, calls it, and applies the decision within the caller's
transaction. ``ConflictMode.KEEP_MAX`` reproduces the legacy v1 keep-maximum
behavior exactly (FR-IDEMP-012) so v1 traffic mapped into the v2 ledger stays
wire-compatible; the mode is explicit and tested rather than accidental.

The ``admin:corrections`` scope required for a correction is enforced upstream
at the API boundary (task 62.6); :func:`resolve` receives an already-validated
``correction`` flag.

The state machine governs one source's report stream. When a *different*
source reports an event id that already has a row -- an LLM gateway and the
transcript collector both keyed by the provider request id -- the engine merges
the two reports into the one row instead (OQ-001, :mod:`.source_merge`): one
primary report keeps the token numbers, dimensions are coalesced with
source-authority precedence on conflicts, and ``source_ids`` records every
contributor. A merged row's own source keeps the state machine against the
row's primary state, so its replays stay duplicates and a genuinely different
final from it is still a conflict.
"""

from __future__ import annotations

import enum
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import batched
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from tokemetry_core.models import UsageEvent
from tokemetry_core.usage_v2 import UsageEventV2

from tokemetry_server.db import models
from tokemetry_server.services.data_quality import DataQualityService
from tokemetry_server.services.source_merge import (
    Report,
    contributing_sources,
    incoming_is_primary,
    merge_rows,
)

#: Ids per query; every one is a parameter, and databases limit those.
_PRELOAD_CHUNK = 500


class Outcome(enum.StrEnum):
    """The terminal classification of one processed event (FR-IDEMP-011)."""

    ACCEPTED = "accepted"
    UPDATED = "updated"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"
    CORRECTED = "corrected"


class ConflictMode(enum.StrEnum):
    """How same-key conflicts are resolved.

    REVISION: the full v2 finality/sequence state machine.
    KEEP_MAX: legacy v1 compatibility -- keep the row with the most output
        tokens (FR-IDEMP-012), archiving nothing.
    """

    REVISION = "revision"
    KEEP_MAX = "keep_max"


class RevisionReason(enum.StrEnum):
    """Why a prior state was archived to ``usage_event_revisions``."""

    SUPERSEDED = "superseded"
    CONFLICT = "conflict"
    CORRECTION = "correction"
    #: Another source's report became the row's primary (OQ-001 merge).
    MERGE = "merge"


@dataclass(frozen=True)
class EventState:
    """The fields of one event state the resolver needs to decide."""

    finality: str
    sequence: int
    output_tokens: int
    fingerprint: str


@dataclass(frozen=True)
class RevisionDecision:
    """What to do with an incoming event.

    ``write`` means persist the incoming event as the new active state.
    ``archive_reason`` (when set) means archive the *previous* active state with
    that reason before writing. ``conflict`` means record a data-quality
    ``sequence_conflict`` event.
    """

    outcome: Outcome
    write: bool
    archive_reason: RevisionReason | None = None
    conflict: bool = False


def resolve(
    incoming: EventState,
    existing: EventState | None,
    mode: ConflictMode = ConflictMode.REVISION,
    correction: bool = False,
) -> RevisionDecision:
    """Decide the outcome for ``incoming`` given the ``existing`` active state.

    Pure: no I/O, so the full ``(existing state x incoming)`` matrix is unit
    tested directly. ``correction`` must already be authorized by the caller.
    """
    if existing is None:
        return RevisionDecision(Outcome.ACCEPTED, write=True)

    if mode is ConflictMode.KEEP_MAX:
        return _resolve_keep_max(incoming, existing)

    # Identical replay in any state is a no-op (FR-IDEMP-007).
    if incoming.fingerprint == existing.fingerprint:
        return RevisionDecision(Outcome.DUPLICATE, write=False)

    if existing.finality == "final":
        return _resolve_over_final(incoming, correction=correction)

    return _resolve_over_snapshot(incoming, existing)


def _resolve_keep_max(incoming: EventState, existing: EventState) -> RevisionDecision:
    """Legacy keep-maximum-output resolution (FR-IDEMP-012)."""
    if incoming.fingerprint == existing.fingerprint:
        return RevisionDecision(Outcome.DUPLICATE, write=False)
    if incoming.output_tokens >= existing.output_tokens:
        return RevisionDecision(Outcome.UPDATED, write=True)
    return RevisionDecision(Outcome.DUPLICATE, write=False)


def _resolve_over_final(incoming: EventState, *, correction: bool) -> RevisionDecision:
    """Resolve an event arriving against an existing *final* state."""
    if incoming.finality == "final":
        if correction:
            return RevisionDecision(
                Outcome.CORRECTED, write=True, archive_reason=RevisionReason.CORRECTION
            )
        # Two disagreeing finals without an authorized correction (FR-IDEMP-005).
        return RevisionDecision(Outcome.REJECTED, write=False, conflict=True)
    # A later snapshot never supersedes a final (FR-EVENT-008): ignore it.
    return RevisionDecision(Outcome.DUPLICATE, write=False)


def _resolve_over_snapshot(
    incoming: EventState, existing: EventState
) -> RevisionDecision:
    """Resolve an event arriving against an existing *snapshot* state."""
    if incoming.finality == "final":
        # Final supersedes any snapshot (FR-IDEMP-004).
        return RevisionDecision(
            Outcome.UPDATED, write=True, archive_reason=RevisionReason.SUPERSEDED
        )
    if incoming.sequence > existing.sequence:
        # Higher-sequence snapshot supersedes a lower one (FR-IDEMP-003).
        return RevisionDecision(
            Outcome.UPDATED, write=True, archive_reason=RevisionReason.SUPERSEDED
        )
    if incoming.sequence == existing.sequence:
        # Same sequence, different payload -> conflict (FR-IDEMP-008).
        return RevisionDecision(Outcome.REJECTED, write=False, conflict=True)
    # An older snapshot arriving late: ignore it.
    return RevisionDecision(Outcome.DUPLICATE, write=False)


def _to_utc(value: datetime | None) -> datetime | None:
    """Normalize a timestamp to UTC so stored rows and fingerprints align."""
    if value is None:
        return None
    return value.astimezone(UTC)


def usage_event_v2_row(
    event: UsageEventV2, source_id: int | None = None, cost: Decimal | None = None
) -> dict[str, Any]:
    """Project a v2 wire event onto a ``usage_events_v2`` row dict.

    Shared by the revision engine, the v2 ingest service (task 62.5), and the
    v1-to-v2 mapper (task 62.9) so every path writes an identical row shape.
    ``source_id`` stays ``None`` until Task 63 resolves source identity. ``cost``
    fills the transitional ``cost_usd`` column (task 62.9): the v1 ingest path
    passes its keep-max cost; native v2 ingest leaves it ``None`` (priced later
    by the cost engine, Task 64).
    """
    return {
        "provider": event.provider,
        "event_id": event.event_id,
        "schema_version": event.schema_version,
        "event_kind": str(event.event_kind),
        "finality": str(event.finality),
        "sequence": event.sequence,
        "logical_request_id": event.logical_request_id,
        "attempt_id": event.attempt_id,
        "provider_request_id": event.provider_request_id,
        "provider_response_id": event.provider_response_id,
        "requested_model": event.requested_model,
        "routed_model": event.routed_model,
        "native_model": event.native_model,
        "ts_started": _to_utc(event.ts_started),
        "ts_first_token": _to_utc(event.ts_first_token),
        "ts_completed": _to_utc(event.ts_completed),
        "machine": event.machine,
        "project": event.project,
        "session_id": event.session_id,
        "agent_id": event.agent_id,
        "environment": event.environment,
        "input_tokens": event.input_tokens,
        "output_tokens": event.output_tokens,
        "cache_read_tokens": event.cache_read_tokens,
        "cache_write_short_tokens": event.cache_write_short_tokens,
        "cache_write_long_tokens": event.cache_write_long_tokens,
        "reasoning_tokens": event.reasoning_tokens,
        "success": event.success,
        "outcome": event.outcome,
        "http_status": event.http_status,
        "stop_reason": event.stop_reason,
        "service_tier": event.service_tier,
        "streaming": event.streaming,
        "latency_ms": event.latency_ms,
        "time_to_first_token_ms": event.time_to_first_token_ms,
        "tool_call_count": event.tool_call_count,
        "tool_histogram": event.tool_histogram,
        "provenance": str(event.provenance),
        "cost_usd": cost,
        "observed_cost": event.observed_cost,
        "source_id": source_id,
        "routing": event.routing.model_dump(mode="json") if event.routing else None,
        "dimensions": dict(event.dimensions),
        "extra": dict(event.extra),
        "trace_id": event.trace_id,
        "span_id": event.span_id,
        "parent_span_id": event.parent_span_id,
    }


def _fingerprint_default(value: Any) -> str:
    """JSON fallback: datetimes as UTC ISO strings, decimals normalized, else ``str``.

    Decimals are normalized because a money column reads back padded to its
    scale (``0.0012`` -> ``0.0012000000``); the same amount must fingerprint the
    same either way.
    """
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return str(value)


def row_fingerprint(row: dict[str, Any]) -> str:
    """A canonical, engine-independent identity string for a ledger row.

    Two rows fingerprint equal iff they represent the same stored state.
    Timestamps are normalized to UTC ISO so a tz-aware incoming row and the
    naive row SQLite reads back compare equal; keys are sorted so ordering
    never matters.
    """
    return json.dumps(row, sort_keys=True, default=_fingerprint_default)


#: Ledger columns describing the merge rather than the reported state. They are
#: left out of the reported row so a replay of one source's report still
#: fingerprints equal to the row it produced.
_MERGE_METADATA = frozenset({"source_ids"})


#: What the cost and the billing mode of an event are computed from.
_PRICED_COLUMNS = (
    "native_model",
    "service_tier",
    "machine",
    "source_id",
    "ts_started",
    "event_kind",
    "finality",
    "observed_cost",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_short_tokens",
    "cache_write_long_tokens",
    "reasoning_tokens",
)


def _row_from_orm(obj: models.UsageEventV2) -> dict[str, Any]:
    """Read every mapped column of an active row into a plain dict."""
    return {
        column.name: getattr(obj, column.name)
        for column in models.UsageEventV2.__table__.columns
    }


def _reported_row(obj: models.UsageEventV2) -> dict[str, Any]:
    """The active row's reported state: every column except merge metadata."""
    return {
        key: value for key, value in _row_from_orm(obj).items() if key not in _MERGE_METADATA
    }


def _jsonable_row(row: dict[str, Any]) -> dict[str, Any]:
    """Render a row dict JSON-safe for the revision payload (datetimes, decimals)."""
    return {
        key: _fingerprint_default(value) if isinstance(value, datetime | Decimal) else value
        for key, value in row.items()
    }


def _utc_day(value: datetime) -> date:
    """The UTC calendar day of a stored timestamp (SQLite drops the zone)."""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).date()


class RevisionEngine:
    """Applies :func:`resolve` to the ``usage_events_v2`` ledger."""

    def __init__(
        self, session: AsyncSession, data_quality: DataQualityService | None = None
    ) -> None:
        """Create the engine.

        Args:
            session: Active async session; the caller owns the transaction.
            data_quality: Optional sink for ``sequence_conflict`` records; when
                absent, conflicts are still rejected but not recorded.
        """
        self._session = session
        self._dq = data_quality
        self._touched: set[tuple[str, str]] = set()
        self._changed_days: set[date] = set()
        #: Rows read ahead or written here; None for one that does not exist.
        self._known: dict[tuple[str, str], models.UsageEventV2 | None] = {}

    async def preload(self, events: Iterable[UsageEventV2 | UsageEvent]) -> None:
        """Read the rows of a batch at once, for the :meth:`apply` calls after it.

        One query per event made up most of the time of an upload (Task 84). The
        caller holds :func:`.ledger_lock.lock_ledger`: what is read here must
        still be true when the last event of the batch is applied.
        """
        ids: dict[str, set[str]] = {}
        for event in events:
            if (event.provider, event.event_id) not in self._known:
                ids.setdefault(event.provider, set()).add(event.event_id)
        table = models.UsageEventV2
        for provider, wanted in ids.items():
            for chunk in batched(sorted(wanted), _PRELOAD_CHUNK):
                found = await self._session.scalars(
                    select(table).where(table.provider == provider, table.event_id.in_(chunk))
                )
                self._known.update(dict.fromkeys((provider, event_id) for event_id in chunk))
                self._known.update({(row.provider, row.event_id): row for row in found})

    @property
    def touched_logical_requests(self) -> frozenset[tuple[str, str]]:
        """Every ``(provider, logical_request_id)`` a write moved a row into or out of.

        Callers recompute these logical requests after the batch: a merge or a
        revision can change the row's ``logical_request_id``, and both the old
        and the new grouping must reflect it.
        """
        return frozenset(self._touched)

    @property
    def changed_days(self) -> frozenset[date]:
        """UTC days whose existing rows a write changed, both before and after it.

        Their rollups are stale even when the event is already priced, so no
        cost sweep would come by. New rows are not included.
        """
        return frozenset(self._changed_days)

    async def apply(
        self,
        event: UsageEventV2,
        *,
        mode: ConflictMode = ConflictMode.REVISION,
        correction: bool = False,
        actor: str | None = None,
        reason_text: str | None = None,
        source_id: int | None = None,
        cost: Decimal | None = None,
    ) -> Outcome:
        """Resolve and persist one event; return its outcome.

        Reads the active row, decides via :func:`resolve`, archives the prior
        state when superseding or correcting, writes the new active state, and
        records a ``sequence_conflict`` data-quality event on a conflict. Once
        a row has a contributing source other than ``source_id``, the report is
        merged into it instead (:meth:`_apply_merge`, OQ-001).
        """
        row = usage_event_v2_row(event, source_id=source_id, cost=cost)
        key = (event.provider, event.event_id)
        if key in self._known:
            existing_obj = self._known[key]
        else:
            existing_obj = await self._session.get(models.UsageEventV2, key)

        if existing_obj is not None and source_id is not None:
            contributors = contributing_sources(existing_obj.source_ids, existing_obj.source_id)
            if contributors and contributors != [source_id]:
                return await self._apply_merge(
                    event,
                    row,
                    existing_obj,
                    contributors,
                    mode=mode,
                    correction=correction,
                    actor=actor,
                    reason_text=reason_text,
                    source_id=source_id,
                )

        existing_state: EventState | None = None
        if existing_obj is not None:
            existing_row = _reported_row(existing_obj)
            existing_state = EventState(
                finality=existing_obj.finality,
                sequence=existing_obj.sequence,
                output_tokens=existing_obj.output_tokens,
                fingerprint=row_fingerprint(existing_row),
            )

        incoming_state = EventState(
            finality=str(event.finality),
            sequence=event.sequence,
            output_tokens=event.output_tokens,
            fingerprint=row_fingerprint(row),
        )

        decision = resolve(incoming_state, existing_state, mode, correction)

        if decision.archive_reason is not None and existing_obj is not None:
            self._archive(existing_obj, decision.archive_reason, actor, reason_text)

        if decision.write:
            if source_id is not None:
                row["source_ids"] = [source_id]
            if existing_obj is None:
                self._known[key] = created = models.UsageEventV2(**row)
                self._session.add(created)
            else:
                self._touch(event.provider, existing_obj.logical_request_id)
                self._changed_days.add(_utc_day(existing_obj.ts_started))
                before = _row_from_orm(existing_obj)
                for column, value in row.items():
                    setattr(existing_obj, column, value)
                await self._drop_outdated_cost(
                    before, existing_obj, event.billable_units is not None
                )
                self._changed_days.add(_utc_day(existing_obj.ts_started))
            self._touch(event.provider, event.logical_request_id)
            # Replace the event's non-token billable units atomically. Skip the
            # delete for a fresh event with no units (the common case).
            if event.billable_units is not None or existing_obj is not None:
                await self._replace_billable_units(event)

        if decision.conflict:
            await self._record_conflict(event, incoming_state, existing_state)

        return decision.outcome

    async def _apply_merge(
        self,
        event: UsageEventV2,
        row: dict[str, Any],
        existing_obj: models.UsageEventV2,
        contributors: list[int],
        *,
        mode: ConflictMode,
        correction: bool,
        actor: str | None,
        reason_text: str | None,
        source_id: int,
    ) -> Outcome:
        """Merge a report into a row another source already reported (OQ-001).

        The row's primary source keeps the revision state machine against the
        primary state; any other source competes for primary by the keep-max
        rule of :func:`incoming_is_primary`. Either way the dimensions of both
        sides are merged by :func:`merge_rows`, and an unchanged result is a
        ``duplicate`` so replays stay idempotent.
        """
        types = await self._source_types([*contributors, source_id])
        incoming_type = str(event.source.type)
        existing_row = _reported_row(existing_obj)
        existing = Report(
            row=existing_row,
            source_types=frozenset(types[c] for c in contributors if c in types),
            primary_type=types.get(existing_obj.source_id) if existing_obj.source_id else None,
        )
        incoming = Report(
            row=row, source_types=frozenset({incoming_type}), primary_type=incoming_type
        )
        sources = contributors if source_id in contributors else [*contributors, source_id]
        before = row_fingerprint({**existing_row, "source_ids": contributors})

        archive_reason: RevisionReason | None
        outcome = Outcome.UPDATED
        if source_id == existing_obj.source_id:
            merged = merge_rows(incoming, existing)
            if row_fingerprint({**merged, "source_ids": sources}) == before:
                return Outcome.DUPLICATE
            incoming_state = EventState(
                finality=str(event.finality),
                sequence=event.sequence,
                output_tokens=event.output_tokens,
                fingerprint=row_fingerprint(row),
            )
            existing_state = EventState(
                finality=existing_obj.finality,
                sequence=existing_obj.sequence,
                output_tokens=existing_obj.output_tokens,
                fingerprint=row_fingerprint(existing_row),
            )
            decision = resolve(incoming_state, existing_state, mode, correction)
            if not decision.write:
                if decision.conflict:
                    await self._record_conflict(event, incoming_state, existing_state)
                return decision.outcome
            primary_changed = True
            archive_reason = decision.archive_reason
            outcome = decision.outcome
        elif incoming_is_primary(incoming, existing):
            merged = merge_rows(incoming, existing)
            primary_changed = True
            archive_reason = RevisionReason.MERGE
        else:
            merged = merge_rows(existing, incoming)
            primary_changed = False
            archive_reason = None
            if row_fingerprint({**merged, "source_ids": sources}) == before:
                return Outcome.DUPLICATE

        if archive_reason is not None:
            self._archive(existing_obj, archive_reason, actor, reason_text)
        self._touch(event.provider, existing_obj.logical_request_id)
        self._changed_days.add(_utc_day(existing_obj.ts_started))
        stored = _row_from_orm(existing_obj)
        for column, value in merged.items():
            setattr(existing_obj, column, value)
        await self._drop_outdated_cost(
            stored, existing_obj, primary_changed and event.billable_units is not None
        )
        self._changed_days.add(_utc_day(existing_obj.ts_started))
        existing_obj.source_ids = sources
        self._touch(event.provider, existing_obj.logical_request_id)
        if primary_changed:
            # Billable units belong to the primary report, like the counters.
            await self._replace_billable_units(event)
        return outcome

    async def _source_types(self, source_ids: list[int]) -> dict[int, str]:
        """Map source ids to their registered type (``gateway``, ``collector``...)."""
        result = await self._session.execute(
            select(models.Source.id, models.Source.type).where(
                models.Source.id.in_(set(source_ids))
            )
        )
        return {int(source_id): str(kind) for source_id, kind in result.all()}

    async def _drop_outdated_cost(
        self, before: dict[str, Any], after: models.UsageEventV2, units_changed: bool
    ) -> None:
        """Let the cost worker price a changed event again.

        It looks only for events without an active cost, so one that was priced
        before its final count arrived, or before the machine with the
        subscription reported it, would keep that cost. The rows of earlier
        pricing versions go too: reverting to one would bring the cost of a
        state back that no longer exists. That state itself is archived in
        ``usage_event_revisions``.
        """
        now = _row_from_orm(after)
        if not units_changed and all(
            _fingerprint_default(before[key]) == _fingerprint_default(now[key])
            for key in _PRICED_COLUMNS
        ):
            return
        await self._session.execute(
            delete(models.ComputedCost).where(
                models.ComputedCost.provider == after.provider,
                models.ComputedCost.event_id == after.event_id,
            )
        )

    def _touch(self, provider: str, logical_request_id: str | None) -> None:
        """Remember a logical request whose attempts a write may have changed."""
        if logical_request_id is not None:
            self._touched.add((provider, logical_request_id))

    async def _record_conflict(
        self,
        event: UsageEventV2,
        incoming_state: EventState,
        existing_state: EventState | None,
    ) -> None:
        """Record a ``sequence_conflict`` data-quality event when a sink is set."""
        if self._dq is None:
            return
        await self._dq.record_safe(
            "sequence_conflict",
            f"{event.provider}/{event.event_id}",
            event.ts_started,
            detail={
                "incoming_finality": incoming_state.finality,
                "incoming_sequence": incoming_state.sequence,
                "existing_finality": existing_state.finality if existing_state else None,
                "existing_sequence": existing_state.sequence if existing_state else None,
            },
        )

    async def _replace_billable_units(self, event: UsageEventV2) -> None:
        """Delete an event's stored billable units and insert its current ones."""
        await self._session.execute(
            delete(models.BillableUnit).where(
                models.BillableUnit.provider == event.provider,
                models.BillableUnit.event_id == event.event_id,
            )
        )
        if event.billable_units:
            self._session.add_all(
                models.BillableUnit(
                    provider=event.provider,
                    event_id=event.event_id,
                    unit_type=unit_type,
                    quantity=Decimal(str(quantity)),
                )
                for unit_type, quantity in event.billable_units.items()
            )

    def _archive(
        self,
        existing_obj: models.UsageEventV2,
        reason: RevisionReason,
        actor: str | None,
        reason_text: str | None,
    ) -> None:
        """Write the prior active state to ``usage_event_revisions``.

        The payload envelopes the superseded row under ``previous`` and carries
        the human ``reason_text`` (only meaningful for corrections), so the full
        audit trail of an event id -- who, when, why, and the previous values --
        is reconstructable (FR-IDEMP-006).
        """
        note = reason_text if reason is RevisionReason.CORRECTION else None
        self._session.add(
            models.UsageEventRevision(
                provider=existing_obj.provider,
                event_id=existing_obj.event_id,
                sequence=existing_obj.sequence,
                finality=existing_obj.finality,
                payload={
                    "previous": _jsonable_row(_row_from_orm(existing_obj)),
                    "reason_text": note,
                },
                reason=str(reason),
                actor=actor,
                ts=datetime.now(UTC),
            )
        )
